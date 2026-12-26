# /// script
# requires-python = ">=3.14"
# dependencies = []
# ///
"""Say whether a pull request's run already passed the Linux suites on the tree a push to main checks out. ci.yml then
leaves them out.

    uv run --no-project scripts/linux_proven.py BEFORE

BEFORE is the commit main was at. Each pull request's run records the tree it tests, in the name of an artifact. The
push is proven when a successful pull request run of ci.yml recorded this tree and every Linux gate passed in it: the
same files, so the same workflow. A push that changes uv.lock or pyproject.toml runs them, which saves their caches
under the new key for the pull requests; a release commit is one, its version being in pyproject.toml.

Writes `proven=true` or `proven=false` to $GITHUB_OUTPUT. What it cannot read is not proven.
"""

import json
import os
import subprocess
import sys
from collections.abc import Callable, Iterable
from pathlib import Path
from typing import Any

REPOSITORY = "ADolkun/stack-intel"
WORKFLOW = ".github/workflows/ci.yml"
CACHE_KEYS = {"uv.lock", "pyproject.toml"}
GATES = (
    "test (ubuntu-latest)",
    "test (ubuntu-latest, Python 3.15)",
    "test (ubuntu-latest, FastAPI copy model)",
    "test (ubuntu-latest, Node 24)",
    "test (ubuntu-latest, Bun 1.4.5 without Node)",
)


def proof(tree: str, changed: Iterable[str], get: Callable[[str], dict[str, Any]]) -> int | None:
    """The run that proves ``tree``, or None. ``get`` reads a path under the repository's ``actions``."""
    if CACHE_KEYS & set(changed):
        return None
    for artifact in get(f"artifacts?name=tree-{tree}&per_page=100")["artifacts"]:
        number = artifact["workflow_run"]["id"]
        run = get(f"runs/{number}")
        if (
            run["path"] != WORKFLOW
            or run["event"] != "pull_request"
            or run["conclusion"] != "success"
            or (run["head_repository"] or {}).get("full_name") != REPOSITORY
        ):
            continue
        jobs = get(f"runs/{number}/jobs?filter=latest&per_page=100")["jobs"]
        if set(GATES) <= {job["name"] for job in jobs if job["conclusion"] == "success"}:
            return number
    return None


def _actions(path: str) -> dict[str, Any]:
    command = ["gh", "api", f"repos/{REPOSITORY}/actions/{path}"]
    return json.loads(subprocess.run(command, stdout=subprocess.PIPE, text=True, check=True).stdout)


def _git(*arguments: str) -> str:
    return subprocess.run(["git", *arguments], stdout=subprocess.PIPE, text=True, check=True).stdout


def main() -> int:
    try:
        tree = _git("rev-parse", "HEAD^{tree}").strip()
        changed = _git("diff", "--name-only", "--no-renames", sys.argv[1], "HEAD").splitlines()
        run = proof(tree, changed, _actions)
    except (subprocess.CalledProcessError, ValueError, KeyError) as problem:
        print(f"::warning::Could not look for a run that passed this tree: {problem}")
        run = None
    print(f"Run {run} passed the Linux suites on this tree." if run else "The Linux suites run.")
    with Path(os.environ["GITHUB_OUTPUT"]).open("a", encoding="utf-8") as out:
        out.write(f"proven={'true' if run else 'false'}\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
