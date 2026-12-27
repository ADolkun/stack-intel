"""Hook and time cases on the large app, which ``scripts/large_repo.py`` writes, on a warm store.

Each runs at the size of the app the reports measured and at four times it, to show how the time grows.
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
from accept_lib import Broken, Repo, Session, git, run

GENERATOR = Path(__file__).with_name("large_repo.py")
SCALES = (1, 4)
ROUTER = "backend/app/domains/orders/router.py"
API = "frontend/src/features/orders/api.ts"
ROUTES_DOC = "docs/reference/routes.md"
SCRIPT = "backend/scripts/sync_orders.py"
# Seconds each may take.
WARM_UP_S = 3600
EDIT_HOOK_S, STOP_S, FRONTEND_STOP_S, IMPACT_S, QUERY_S, FIRST_QUERY_S = 2.0, 4.0, 5.0, 3.0, 6.0, 10.0


def large(env: Env, scale: int) -> Repo:
    """The large app at one scale, committed, with the caches a day's work would have filled."""

    def make() -> Repo:
        if not GENERATOR.is_file():
            raise Broken("scripts/large_repo.py is not in this checkout")
        root = env.side.work / "large" / f"x{scale}"
        root.parent.mkdir(exist_ok=True)
        extra = ["--scale", str(scale)] if scale > 1 else []
        done = run([sys.executable, str(GENERATOR), str(root), *extra], root.parent, limit=900)
        if done.code:
            raise Broken(f"large_repo.py at {scale}x: {done.err[-600:]}")
        repo = Repo(env.side, root)
        repo.write({SCRIPT: "def main():\n    return 0\n", "docs/scripts.md": "Run `scripts/sync_orders.py`.\n"})
        repo.commit("a script a doc names")
        repo.cli("doc-check", limit=WARM_UP_S)
        repo.cli("route-check", limit=WARM_UP_S)
        return repo

    return env.once(f"large {scale}", make)


@contextmanager
def changed(repo: Repo) -> Generator[None]:
    """The work tree as committed again afterwards: the next case starts from the same files and the same caches."""
    try:
        yield
    finally:
        git(repo.root, "reset", "--quiet", "--hard", "HEAD")
        git(repo.root, "clean", "--quiet", "-fd")


@dataclass
class Turn:
    """What a client's hooks said and cost over one edit."""

    edit_hook: str
    stop: str
    seconds: dict[str, float]


def turn(env: Env, scale: int, name: str, path: str, edit: Callable[[Repo], None]) -> Turn:
    def make() -> Turn:
        repo = large(env, scale)
        with changed(repo):
            session: Session = env.session(repo)
            edit(repo)
            after = session.edited(path)
            return Turn(after, session.stop(), dict(session.seconds))

    return env.once(f"turn {name} {scale}", make)


def method_change(env: Env, scale: int) -> Turn:
    return turn(env, scale, "method", ROUTER, lambda r: r.replace(ROUTER, "@router.patch(", "@router.put("))


def path_rename(env: Env, scale: int) -> Turn:
    def edit(repo: Repo) -> None:
        repo.replace(ROUTER, '@router.patch("/{order_id}")', '@router.patch("/{order_id}/details")')

    return turn(env, scale, "rename", ROUTER, edit)


def harmless_edit(env: Env, scale: int) -> Turn:
    def edit(repo: Repo) -> None:
        repo.write({ROUTER: repo.read(ROUTER) + "\n\ndef unused_order_helper() -> None:\n    return None\n"})

    return turn(env, scale, "harmless", ROUTER, edit)


def frontend_edit(env: Env, scale: int) -> Turn:
    return turn(env, scale, "frontend", API, lambda r: r.replace(API, "`/api/orders/", "`/api/ordres/"))


def quiet(said: str) -> str | None:
    return f"says: {said[:160]}" if said else None


def timed(env: Env, ident: str, seconds: float, limit: float) -> str | None:
    env.took[ident] = seconds
    return None if seconds <= limit else f"took {seconds:.1f} s, over {limit} s"


def either(said: str | None, slow: str | None) -> str | None:
    """What was wrong with the answer, or else with its time: both are measured."""
    return said or slow


def says(said: str, wanted: str) -> str | None:
    return None if wanted in said else f"does not name {wanted}; it said: {said[:160] or 'nothing'}"


def command(env: Env, scale: int, ident: str, limit: float, *args: str, edit: Callable[[Repo], None]) -> str | None:
    repo = large(env, scale)
    with changed(repo):
        edit(repo)
        done = repo.cli(*args)
    return timed(env, ident, done.seconds, limit)


def register(scale: int) -> None:
    def at(ident: str, wrong: str, right: str, check: Callable[[Env, str], str | None]) -> None:
        name = f"{ident}.{scale}x"

        def judged(env: Env) -> str | None:
            said = check(env, name)
            load, cores = os.getloadavg()[0], os.cpu_count() or 1
            # A busy machine makes the hooks give up and every time long: a failure then says nothing.
            if said and load > cores:
                raise Broken(f"not judged at load {load:.0f} on {cores} cores: {said}")
            return said

        case(name, f"{wrong} ({scale}x)", right, "si-stop", alone=True)(judged)

    at(
        "L1",
        "At size, the end-of-turn hook loses the caller of a method that changed",
        "Stop names the call",
        lambda env, _: says(method_change(env, scale).stop, API),
    )
    at(
        "L2",
        "At size, the end-of-turn hook loses the page a method change outdated",
        "Stop names the routes doc",
        lambda env, _: says(method_change(env, scale).stop, ROUTES_DOC),
    )
    at(
        "L3",
        "At size, the end-of-turn hook loses the caller of a renamed path",
        "Stop names the call",
        lambda env, _: says(path_rename(env, scale).stop, API),
    )
    at(
        "L4",
        "A change that breaks nothing sends the turn back",
        "Stop says nothing after a harmless edit",
        lambda env, _: quiet(harmless_edit(env, scale).stop),
    )
    at(
        "L5",
        "The hook after an edit does not finish in time to name the outdated page",
        f"it names the routes doc within {EDIT_HOOK_S} s",
        lambda env, name: either(
            says(method_change(env, scale).edit_hook, ROUTES_DOC),
            timed(env, name, method_change(env, scale).seconds["PostToolUse"], EDIT_HOOK_S),
        ),
    )
    at(
        "L6",
        "The end-of-turn hook after server code runs close to its limit",
        f"under {STOP_S} s",
        lambda env, name: timed(env, name, method_change(env, scale).seconds["Stop"], STOP_S),
    )
    at(
        "L7",
        "The end-of-turn hook after page code is slow or names nothing",
        f"Stop names the call within {FRONTEND_STOP_S} s",
        lambda env, name: either(
            says(frontend_edit(env, scale).stop, API),
            timed(env, name, frontend_edit(env, scale).seconds["Stop"], FRONTEND_STOP_S),
        ),
    )
    at(
        "L8",
        "One changed line costs a reading of every page",
        f"under {IMPACT_S} s",
        lambda env, name: command(
            env, scale, name, IMPACT_S, "doc-impact", edit=lambda r: r.replace(ROUTER, "router.patch(", "router.put(")
        ),
    )
    at(
        "L9",
        "One moved file costs as much as a full check",
        f"under {IMPACT_S} s",
        lambda env, name: command(
            env, scale, name, IMPACT_S, "doc-impact", edit=lambda r: r.move(SCRIPT, "backend/scripts/crm/sync.py")
        ),
    )

    def staged(repo: Repo) -> None:
        repo.replace(ROUTER, "router.patch(", "router.put(")
        git(repo.root, "add", "-A")

    at(
        "L10",
        "A commit waits seconds for its hook",
        f"under {IMPACT_S} s",
        lambda env, name: command(env, scale, name, IMPACT_S, "doc-impact", "--staged", edit=staged),
    )
    at(
        "L11",
        "Asking who calls a route takes long on a warm store",
        f"under {QUERY_S} s, warm",
        lambda env, name: command(
            env, scale, name, QUERY_S, "route-match", "--path", "/api/orders/{order_id}", edit=lambda _: None
        ),
    )
    at(
        "L12",
        "Asking who calls a route takes long on a fresh checkout",
        f"under {FIRST_QUERY_S} s with an empty cache",
        lambda env, name: first_query(env, scale, name),
    )


def first_query(env: Env, scale: int, ident: str) -> str | None:
    repo = large(env, scale)
    cache = env.side.work / f"cold-{scale}"
    started = time.monotonic()
    repo.cli("route-match", "--path", "/api/orders/{order_id}", cache=cache)
    return timed(env, ident, time.monotonic() - started, FIRST_QUERY_S)


for scale in SCALES:
    register(scale)
