"""Cases on the route answers: callers that are none, callers that are missed, and evidence that names nothing."""

from __future__ import annotations

from typing import Any

from accept_case import Env, case
from accept_lib import Repo

CLIENT = "web/net/client.ts"


def answer(env: Env, name: str, *args: str) -> tuple[Repo, dict[str, Any]]:
    def make() -> tuple[Repo, dict[str, Any]]:
        repo = env.repo(name)
        return repo, repo.cli(*args, "--json", "--limit", "all").json()

    return env.once(f"{name} {args}", make)


def unmatched(env: Env, name: str) -> tuple[Repo, dict[str, Any]]:
    return answer(env, name, "route-unmatched", "--side", "backend")


def listed(env: Env, name: str, method: str, path: str) -> bool:
    """Whether the route is in the list of routes nothing calls."""
    return any(r["method"] == method and r["path"] == path for r in unmatched(env, name)[1]["backend_only"])


def evidence(env: Env, method: str, path: str) -> list[str]:
    """The lines given as naming the route, instead of listing it as uncalled."""
    for row in unmatched(env, "app")[1]["backend_only_string_referenced"] or []:
        if row["method"] == method and row["path"] == path:
            return [f"{ref['file']}:{ref['line']}" for ref in row["strings"]]
    return []


@case(
    "R1",
    "The send inside a configured wrapper counts as one more call, reaching every route below its prefix",
    "the route nobody calls is listed, and the send in the wrapper is matched to none",
    "#689",
)
def wrapper_fetch(env: Env) -> str | None:
    _, matched = answer(env, "small", "route-match", "--frontend-func", "sendHive")
    rows = [m for m in matched["matches"] if m["frontend"]["client"] == "fetch"]
    if rows:
        return f"the wrapper's fetch is matched to {len(rows)} routes"
    if listed(env, "small", "GET", "/rest/v2/keeper/badge"):
        return None
    return "GET /rest/v2/keeper/badge, which nothing calls, is not listed"


@case(
    "R2",
    "One `${...}` in a template is let cover several parts of a path, so a string names routes out of its reach",
    "routes beyond every call's reach are on the uncalled list, with no string held against them",
    "#707",
)
def gap_over_segments(env: Env) -> str | None:
    wrong = []
    for method, path in (("GET", "/enrol/progress"), ("POST", "/scales/gateway/v4/progress")):
        if not listed(env, "app", method, path):
            wrong.append(f"{method} {path} named at {evidence(env, method, path) or 'no line, and not listed'}")
    called = "/enrol/mentor/keepers/{keeper_id}/progress"
    if listed(env, "app", "GET", called):
        wrong.append(f"GET {called}, which menteeProgress calls, is listed")
    return "; ".join(wrong) or None


@case(
    "R3",
    "A constant whose value is known still lets `${NAME}/tail` stand for a route in another folder",
    "the string counts for the route below the constant's value and no other",
    "#707",
)
def known_constant(env: Env) -> str | None:
    if listed(env, "app", "GET", "/harvest/nectar/flow/spreadsheet"):
        return "GET /harvest/nectar/flow/spreadsheet, which flowSheet calls, is listed"
    if listed(env, "app", "GET", "/treasury/spreadsheet"):
        return None
    line = f"{CLIENT}:{unmatched(env, 'app')[0].line(CLIENT, 'NECTAR_FLOW}/spreadsheet')}"
    if line in evidence(env, "GET", "/treasury/spreadsheet"):
        return f"/treasury/spreadsheet named by {line}, which fills the gap with /harvest/nectar/flow"
    return "GET /treasury/spreadsheet, which nothing calls, is not listed"


def export_match(env: Env, path: str) -> list[dict[str, Any]]:
    _, reply = answer(env, "app", "route-match", "--path", path)
    return reply["matches"]


@case(
    "R4",
    "A method nested one level down in the options is missed, and the POST is taken for a GET",
    "the POST route has its caller, or the method reads UNKNOWN; GET is never claimed",
    "#695",
)
def nested_method(env: Env) -> str | None:
    rows = export_match(env, "/organic-seals/batch/print")
    if any(r["frontend"]["method"] in ("POST", "UNKNOWN") for r in rows):
        return None
    reply = answer(env, "app", "route-unmatched", "--side", "frontend")[1]
    got = [f"{c['method']} {c['path']}" for c in reply["frontend_only"] if "seals" in c["path"]]
    return f"no match; read as {got or 'no call'}"


@case(
    "R5",
    "A page of documentation quoting a route takes it off the backend-only list",
    "a route that prose alone quotes stays on the uncalled list",
)
def docs_hide_routes(env: Env) -> str | None:
    if listed(env, "app", "GET", "/pulse"):
        return None
    return f"GET /pulse is not listed; named at {evidence(env, 'GET', '/pulse')}"
