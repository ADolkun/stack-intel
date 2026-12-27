"""Cases on the route answers: callers that are none, callers that are missed, and evidence that names nothing."""

from __future__ import annotations

from typing import Any

from accept_case import Env, case
from accept_lib import Repo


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
    "A client's own fetch(url) is read as a call that matches every /api route, so uncalled routes are never listed",
    "the uncalled route is listed, and the wrapper's own fetch matches nothing",
    "#320 (needs a base_path)",
)
def wrapper_fetch(env: Env) -> str | None:
    _, matched = answer(env, "small", "route-match", "--frontend-func", "apiFetch")
    rows = [m for m in matched["matches"] if m["frontend"]["client"] == "fetch"]
    if rows:
        return f"the wrapper's fetch is matched to {len(rows)} routes"
    return None if listed(env, "small", "GET", "/api/v1/me") else "GET /api/v1/me, which nothing calls, is not listed"


@case(
    "R2",
    "A template gap is matched across several segments, so a string names routes it can never call",
    "a route no call reaches is listed as uncalled, with no other call's line as evidence",
    "#694",
)
def gap_over_segments(env: Env) -> str | None:
    wrong = [
        f"{m} {p} named at {evidence(env, m, p)}"
        for m, p in (("GET", "/onboarding/status"), ("POST", "/device/v1/status"))
        if evidence(env, m, p)
    ]
    return "; ".join(wrong) or None


@case(
    "R3",
    "`${CONST}/export?` with CONST known is evidence for exports under other paths",
    "only the export under the constant's path is named by it",
    "#694",
)
def known_constant(env: Env) -> str | None:
    repo = unmatched(env, "app")[0]
    line = f"frontend/lib/api.ts:{repo.line('frontend/lib/api.ts', 'VEHICLE_USAGE_PATH}/export')}"
    wrong = [p for m, p in (("GET", "/admin/reports/export"),) if line in evidence(env, m, p)]
    return f"{', '.join(wrong)} named by {line}, which fills the gap with /analytics/vehicles" if wrong else None


def export_match(env: Env, path: str) -> list[dict[str, Any]]:
    _, reply = answer(env, "app", "route-match", "--path", path)
    return reply["matches"]


@case(
    "R4",
    "A POST export whose method sits in `request.method` is read as GET",
    "the POST route is matched, or the call's method is UNKNOWN, never GET",
    "#695",
)
def nested_method(env: Env) -> str | None:
    rows = export_match(env, "/holiday-certifications/export")
    if any(r["frontend"]["method"] in ("POST", "UNKNOWN") for r in rows):
        return None
    reply = answer(env, "app", "route-unmatched", "--side", "frontend")[1]
    got = [f"{c['method']} {c['path']}" for c in reply["frontend_only"] if "holiday" in c["path"]]
    return f"no match; read as {got or 'no call'}"


@case(
    "R5",
    "Any string in any file, a doc included, hides an uncalled route from the backend-only list",
    "a route named only by docs is listed as uncalled",
    "rc12 (string mentions)",
)
def docs_hide_routes(env: Env) -> str | None:
    if listed(env, "app", "GET", "/health"):
        return None
    return f"GET /health is not listed; named at {evidence(env, 'GET', '/health')}"
