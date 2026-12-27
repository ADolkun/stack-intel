"""Cases on what the Stop hook says on the small app, where it has the time: the controls of the second test."""

from __future__ import annotations

from collections.abc import Callable

from accept_case import Env, case
from accept_lib import Broken, Repo, Session

MAIN = "backend/d_backend/main.py"


def stop_after(env: Env, edit: Callable[[Repo], None]) -> tuple[Repo, str, Session]:
    """What the client is told after the edit, made as a shell command makes it: no PostToolUse sees it."""
    repo = env.repo("small")
    session = env.session(repo)
    edit(repo)
    return repo, session.stop(), session


def names(said: str, *wanted: str) -> str | None:
    missing = [w for w in wanted if w not in said]
    return f"Stop does not say {missing}; it said: {said[:200] or 'nothing'}" if missing else None


@case("H1", "A renamed route leaves its caller untold", "Stop names the call and its likely new path", "#532")
def renamed_route(env: Env) -> str | None:
    said = stop_after(env, lambda r: r.replace(MAIN, "/chat/stream", "/chat/messages"))[1]
    return names(said, "/api/v1/chat/stream", "/api/v1/chat/messages")


@case("H2", "A changed method leaves its caller untold", "Stop names the call", "#532")
def changed_method(env: Env) -> str | None:
    said = stop_after(env, lambda r: r.replace(MAIN, '@api.get("/change-actions', '@api.post("/change-actions'))[1]
    return names(said, "change-actions", "POST")


@case("H3", "A moved prefix leaves its callers untold", "Stop names each call with its new path", "#532")
def moved_prefix(env: Env) -> str | None:
    said = stop_after(env, lambda r: r.replace(MAIN, 'prefix="/api/v1"', 'prefix="/api/d/v1"'))[1]
    return names(said, "/api/d/v1/chat/stream", "/api/d/v1/change-actions")


def move_folder(env: Env) -> tuple[Repo, str, Session]:
    return env.once("moved folder", lambda: stop_after(env, lambda r: r.move("docs/contracts", "contracts")))


@case("H4", "A moved folder is called deleted", "Stop names the new path", "#686 (open)")
def moved_folder(env: Env) -> str | None:
    repo, said, _ = move_folder(env)
    line = f"README.md:{repo.line('README.md', '[docs/contracts/]')}"
    if line not in said:
        return f"Stop does not name {line}: {said[:200] or 'nothing'}"
    return f"says: {said[said.index(line) :][:200]}" if "deleted" in said else None


@case("H5", "A folder line of a README's tree listing is not read", "Stop names the line of `docs/`", "#686 (open)")
def tree_line(env: Env) -> str | None:
    repo, said, _ = move_folder(env)
    line = f"README.md:{repo.line('README.md', 'docs/       shared')}"
    return None if line in said else f"Stop does not name {line}"


@case("H6", "A harmless edit is answered", "Stop says nothing", "")
def harmless(env: Env) -> str | None:
    repo, said, session = stop_after(
        env, lambda r: r.replace(MAIN, "def me():\n", 'def me():\n    """Who is asking."""\n')
    )
    # The same session then has to speak of a real break, or its silence proved nothing.
    repo.replace(MAIN, "/chat/stream", "/chat/messages")
    if "/chat/stream" not in session.stop():
        raise Broken("the hook is silent about a real break too")
    return f"says: {said[:200]}" if said else None
