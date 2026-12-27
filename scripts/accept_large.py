"""Hook and time cases on the large app, which ``scripts/large_repo.py`` writes, on a warm store.

The app has the size of the one the reports measured.
"""

from __future__ import annotations

import os
import sys
import time
from collections.abc import Callable, Generator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

from accept_case import Env, case
from accept_lib import Broken, Done, Killed, Repo, Session, context, git, run

GENERATOR = Path(__file__).with_name("large_repo.py")
ROUTER = "backend/app/domains/orders/router.py"
API = "frontend/src/features/orders/api.ts"
ORDER = "/api/orders/{order_id}"
ROUTES_DOC = "docs/reference/routes.md"
SCRIPTS_DOC = "docs/scripts.md"
SCRIPT = "backend/scripts/sync_orders.py"
# Seconds each may take.
WARM_UP_S = 3600
EDIT_HOOK_S, STOP_S, FRONTEND_STOP_S, IMPACT_S, QUERY_S, FIRST_QUERY_S = 2.0, 4.0, 5.0, 3.0, 6.0, 10.0
# The longest wait for the load to fall, and for a hook's detached reader to end.
SETTLE_S, READER_S = 600, 120
CORES = os.cpu_count() or 1
# What a command says where it did not read what it was asked about, and a hook where it has no answer.
UNANALYSED = (
    "analysis_unavailable",
    "history_unavailable",
    "base_routes_unavailable",
    "unresolved_app",
    "frontend_unavailable",
    "frontend was not analyzed",
)
NO_ANSWER = ("killed after", "did not finish", "were not checked", "no record of this session")


def router(domain: str) -> str:
    return f"backend/app/domains/{domain}/router.py"


def patch_to_put(repo: Repo, path: str) -> None:
    repo.replace(path, "@router.patch(", "@router.put(")


def analysed(done: Done) -> Done:
    said = done.out + done.err
    if any(mark in said for mark in UNANALYSED):
        raise Broken(f"the command could not analyse: {(done.err or done.out)[:600]}")
    return done


def readers_ended(repo: Repo) -> bool:
    """A hook leaves a reader of the frontend behind, which would take the next case's processor."""
    reader = f"-m stack_intel.read_ahead {os.path.realpath(repo.root)} "
    until = time.monotonic() + READER_S
    while reader in run(["ps", "-axww", "-o", "command="], repo.root).out:
        if time.monotonic() > until:
            return False
        time.sleep(0.5)
    return True


@contextmanager
def changed(repo: Repo) -> Generator[None]:
    """The work tree as committed again afterwards: the next case starts from the same files and the same caches."""
    try:
        yield
    finally:
        ended = readers_ended(repo)
        git(repo.root, "reset", "--quiet", "--hard", "HEAD")
        git(repo.root, "clean", "--quiet", "-fd")
        if not ended:
            raise Broken(f"a reader of the work tree still ran after {READER_S} s")


def settled() -> float:
    """The 1-minute load, taken once it is no more than the cores or the wait for that is over."""
    until = time.monotonic() + SETTLE_S
    while (load := os.getloadavg()[0]) > CORES and time.monotonic() < until:
        time.sleep(5)
    return load


def warm(repo: Repo) -> None:
    """Fill the store as a day's work would: both sides of the work tree, and the routes at its commit."""
    checked = analysed(repo.cli("doc-check", limit=WARM_UP_S))
    if "route not found" not in checked.out or SCRIPTS_DOC in checked.out:
        raise Broken(f"doc-check on the clean tree said: {checked.out[:600]}")
    matched = analysed(repo.cli("route-match", "--path", ORDER, limit=WARM_UP_S))
    if API not in matched.out:
        raise Broken(f"route-match on the clean tree said: {matched.out[:600]}")
    # A change to a route reads the routes at the commit; no case edits this router, so no edit is read ahead.
    with changed(repo):
        patch_to_put(repo, router("invoices"))
        impact = analysed(repo.cli("doc-impact", limit=WARM_UP_S))
    if ROUTES_DOC not in impact.out:
        raise Broken(f"doc-impact on a changed method said: {impact.out[:600]}")


def large(env: Env) -> Repo:
    """The large app, committed, with the caches a day's work would have filled."""

    def make() -> Repo:
        if not GENERATOR.is_file():
            raise Broken("scripts/large_repo.py is not in this checkout")
        root = env.side.work / "large" / "app"
        root.parent.mkdir(exist_ok=True)
        done = run([sys.executable, str(GENERATOR), str(root)], root.parent, limit=900)
        if done.code:
            raise Broken(f"large_repo.py: {done.err[-600:]}")
        repo = Repo(env.side, root)
        repo.write({SCRIPT: "def main():\n    return 0\n", SCRIPTS_DOC: "Run `scripts/sync_orders.py`.\n"})
        repo.commit("a script a doc names")
        warm(repo)
        return repo

    return env.once("large", make)


@dataclass
class Turn:
    """What a client's hooks said and cost over one edit, and the load they started under."""

    edit_hook: str
    stop: str
    seconds: dict[str, float]
    load: float


def started(env: Env, repo: Repo) -> Session:
    """A session whose start has finished reading, as it has by the time a user's first edit lands."""
    session = env.session(repo)
    if not readers_ended(repo):
        raise Broken(f"the session start's reader still ran after {READER_S} s")
    return session


def turn(env: Env, name: str, path: str, edit: Callable[[Repo], None]) -> Turn:
    def make() -> Turn:
        repo = large(env)
        with changed(repo):
            session = started(env, repo)
            load = settled()
            edit(repo)
            after = context(session.edited(path))
            return Turn(after, session.stop(), dict(session.seconds), load)

    return env.once(f"turn {name}", make)


def method_change(env: Env) -> Turn:
    return turn(env, "method", ROUTER, lambda r: patch_to_put(r, ROUTER))


def path_rename(env: Env) -> Turn:
    def edit(repo: Repo) -> None:
        repo.replace(ROUTER, '@router.patch("/{order_id}")', '@router.patch("/{order_id}/details")')

    return turn(env, "rename", ROUTER, edit)


def frontend_edit(env: Env) -> Turn:
    return turn(env, "frontend", API, lambda r: r.replace(API, "`/api/orders/", "`/api/ordres/"))


def heard(said: str) -> str:
    """The part of a hook's answer that tells why it lacks something: what it says of the calls, else its end."""
    calls = next((part for part in said.split("\n\n") if "frontend call" in part), "")
    if calls:
        return calls.partition("stays:\n")[2] or calls
    if any(mark in said for mark in NO_ANSWER):
        return said[:160]
    return said[-160:] or "nothing"


def says(said: str, wanted: str) -> str | None:
    return None if wanted in said else f"does not name {wanted}; it said: {heard(said)}"


def stop_says(made: Turn, wanted: str) -> str | None:
    if wanted in made.stop:
        return None
    return f"Stop, {made.seconds['Stop']:.1f} s, does not name {wanted}; it said: {heard(made.stop)}"


def answered(made: Turn) -> str | None:
    if made.stop and not any(mark in made.stop for mark in NO_ANSWER):
        return None
    return f"Stop did not answer; it said: {heard(made.stop)}"


def timed(env: Env, ident: str, seconds: float, limit: float) -> str | None:
    env.took[ident] = seconds
    return None if seconds <= limit else f"took {seconds:.1f} s, over {limit} s"


def both(slow: str | None, said: str | None) -> str | None:
    """What was wrong with the time and with the answer: the time first, which a long answer would cut off."""
    return "; ".join(filter(None, (slow, said))) or None


def harmless_edit(env: Env) -> tuple[float, str | None]:
    repo = large(env)
    with changed(repo):
        session = started(env, repo)
        load = settled()
        repo.write({ROUTER: repo.read(ROUTER) + "\n\ndef unused_order_helper() -> None:\n    return None\n"})
        if after := context(session.edited(ROUTER)):
            return load, f"says after the edit: {heard(after)}"
        session.stop()
        if session.raw.strip():
            return load, f"says: {heard(context(session.raw) or session.raw)}"
        # The same session then has to speak of a real break, or its silence proved nothing.
        patch_to_put(repo, ROUTER)
        said = session.stop()
        if API not in said and ORDER not in said:
            raise Broken(f"the hook is silent about a real break too: {heard(said)}")
    return load, None


def command(
    env: Env,
    ident: str,
    limit: float,
    wanted: str,
    *args: str,
    edit: Callable[[Repo], None] | None = None,
    cache: Path | None = None,
) -> tuple[float, str | None]:
    repo = large(env)
    with changed(repo):
        if edit:
            edit(repo)
        load = settled()
        started = time.monotonic()
        try:
            done = repo.cli(*args, cache=cache)
        except Killed as failure:
            env.took[ident] = time.monotonic() - started
            return load, f"over the limit of {limit} s: {failure}"
    slow = timed(env, ident, done.seconds, limit)
    analysed(done)
    return load, both(slow, says(done.out, wanted))


def register() -> None:
    def at(ident: str, wrong: str, right: str, check: Callable[[Env, str], tuple[float, str | None]]) -> None:
        issue = "#801" if ident in {"L5", "L6", "L7", "L8", "L10"} else ""

        def judged(env: Env) -> str | None:
            load, said = check(env, ident)
            # A busy machine makes the hooks give up and every time long: a failure then says nothing.
            if said and load > CORES:
                raise Broken(f"not judged at load {load:.1f} on {CORES} cores: {said}")
            return f"(load {load:.1f} on {CORES} cores) {said}" if said else None

        case(ident, wrong, right, issue, alone=True)(judged)

    def of_turn(
        make: Callable[[Env], Turn], judge: Callable[[Env, str, Turn], str | None]
    ) -> Callable[[Env, str], tuple[float, str | None]]:
        def check(env: Env, name: str) -> tuple[float, str | None]:
            made = make(env)
            return made.load, judge(env, name, made)

        return check

    at(
        "L1",
        "At size, the end-of-turn hook loses the caller of a method that changed",
        "Stop names the call",
        of_turn(method_change, lambda _env, _name, t: stop_says(t, API)),
    )
    at(
        "L2",
        "At size, the end-of-turn hook loses the page a method change outdated",
        "Stop names the routes doc",
        of_turn(method_change, lambda _env, _name, t: stop_says(t, ROUTES_DOC)),
    )
    at(
        "L3",
        "At size, the end-of-turn hook loses the caller of a renamed path",
        "Stop names the call",
        of_turn(path_rename, lambda _env, _name, t: stop_says(t, API)),
    )
    at(
        "L4",
        "A change that breaks nothing sends the turn back",
        "no word after a harmless edit, in a session that then hears of a real break",
        lambda env, _: harmless_edit(env),
    )
    at(
        "L5",
        "The hook after an edit does not finish in time to name the outdated page",
        f"it names the routes doc within {EDIT_HOOK_S} s",
        of_turn(
            method_change,
            lambda env, name, t: both(
                timed(env, name, t.seconds["PostToolUse"], EDIT_HOOK_S), says(t.edit_hook, ROUTES_DOC)
            ),
        ),
    )
    at(
        "L6",
        "The end-of-turn hook after server code runs close to its limit",
        f"it answers under {STOP_S} s",
        of_turn(method_change, lambda env, name, t: both(timed(env, name, t.seconds["Stop"], STOP_S), answered(t))),
    )
    at(
        "L7",
        "The end-of-turn hook after page code is slow or names nothing",
        f"Stop names the call within {FRONTEND_STOP_S} s",
        of_turn(
            frontend_edit,
            lambda env, name, t: both(timed(env, name, t.seconds["Stop"], FRONTEND_STOP_S), stop_says(t, API)),
        ),
    )
    # Each timed edit is its own: the store is keyed by content, so a repeated one would be read already.
    at(
        "L8",
        "One changed line costs a reading of every page",
        f"it names the routes doc under {IMPACT_S} s",
        lambda env, name: command(
            env,
            name,
            IMPACT_S,
            ROUTES_DOC,
            "doc-impact",
            edit=lambda r: patch_to_put(r, router("shipments")),
        ),
    )
    at(
        "L9",
        "One moved file costs as much as a full check",
        f"it names the doc of the file under {IMPACT_S} s",
        lambda env, name: command(
            env,
            name,
            IMPACT_S,
            SCRIPTS_DOC,
            "doc-impact",
            edit=lambda r: r.move(SCRIPT, "backend/scripts/crm/sync.py"),
        ),
    )

    def staged(repo: Repo) -> None:
        patch_to_put(repo, router("payments"))
        git(repo.root, "add", "-A")

    at(
        "L10",
        "A commit waits seconds for its hook",
        f"it names the routes doc under {IMPACT_S} s",
        # What the pre-commit hook `init` writes runs.
        lambda env, name: command(
            env, name, IMPACT_S, ROUTES_DOC, "doc-impact", "--staged", "--fail-on-broken", edit=staged
        ),
    )
    at(
        "L11",
        "Asking who calls a route takes long on a warm store",
        f"it names the call under {QUERY_S} s, warm",
        lambda env, name: command(env, name, QUERY_S, API, "route-match", "--path", ORDER),
    )
    at(
        "L12",
        "Asking who calls a route takes long on a fresh checkout",
        f"it names the call under {FIRST_QUERY_S} s with an empty cache",
        lambda env, name: command(
            env,
            name,
            FIRST_QUERY_S,
            API,
            "route-match",
            "--path",
            ORDER,
            cache=env.side.work / "cold",
        ),
    )


register()
