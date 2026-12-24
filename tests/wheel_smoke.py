"""Smoke test of an installed stack-intel wheel, run by the venv's interpreter
that has only the wheel and its dependencies installed:

    <venv>/bin/python tests/wheel_smoke.py <the wheel it installed>

Uses the stdlib and ``mcp`` only, so it runs without dev dependencies and
without ``src/`` on the path. Not collected by pytest.
"""

from __future__ import annotations

import asyncio
import csv
import importlib.metadata
import io
import json
import os
import re
import subprocess
import sys
import tempfile
import tomllib
import zipfile
from importlib import resources
from pathlib import Path

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

import stack_intel

CHECKOUT = Path(__file__).resolve().parent.parent
BIN = Path(sys.executable).parent
STACK_INTEL = BIN / "stack-intel"
TIMEOUT = 120

TOOLS = {
    "di_deps",
    "di_reverse",
    "route_match",
    "route_unmatched",
    "status",
    "jsx_usage",
    "symbol_resolve",
    "symbol_refs",
    "protocol_implementers",
    "registry_lookup",
    "doc_refs",
    "refresh",
}

CONFIG = """\
[backend]
root = "backend"
package = "service_backend"
app = "service_backend.main:app"
python_version_file = ".python-version"

[frontend]
root = "frontend"
tsconfig = "frontend/tsconfig.json"

[[frontend.clients]]
kind = "global"
name = "fetch"
url_arg = 0
init_arg = 1
same_origin_only = true

[docs]
scope = ["docs/**/*.md"]
route_prefixes = ["/api"]

[docs.reachability]
root = "docs/README.md"
include = ["docs/**/*.md"]
exclude = []
"""

MAIN = """\
from fastapi import FastAPI

app = FastAPI()


@app.get("/api/items")
def list_items() -> list[int]:
    return []
"""

ITEMS_TSX = """\
export async function loadItems(): Promise<unknown> {
  const response = await fetch("/api/items");
  return response.json();
}

export const ItemList = () => <ul />;
"""

GUIDE = """\
# Guide

`GET /api/items` lists the items; the handler is in `backend/service_backend/main.py`.

The frontend renders them with `ItemList`.

Build the frontend with `npm run build`.
"""

FILES = {
    ".stack-intel/config.toml": CONFIG,
    ".python-version": "3.14\n",
    "backend/service_backend/__init__.py": "",
    "backend/service_backend/main.py": MAIN,
    "frontend/package.json": '{"name": "web", "private": true, "scripts": {"build": "tsc"}}\n',
    "frontend/tsconfig.json": '{"compilerOptions": {"jsx": "react-jsx", "strict": true}, "include": ["src"]}\n',
    "frontend/src/items.tsx": ITEMS_TSX,
    "docs/README.md": "# Docs\n\n- [Guide](guide.md)\n",
    "docs/guide.md": GUIDE,
}

CLEAN_SUMMARY = "doc-check: 0 findings in 2 docs (5 references, 5 checked); 0 agent files (0 references, 0 findings)"
ROUTE_NOT_FOUND = (
    "docs/guide.md:3: route not found: GET /api/items (not in the analyzed backend routes). "
    "Fix: remove the mention, or add the route"
)


def check(condition: bool, message: str) -> None:
    if not condition:
        sys.exit(f"wheel smoke: FAIL: {message}")


def run(env: dict[str, str], cwd: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [str(STACK_INTEL), *args], cwd=cwd, env=env, capture_output=True, text=True, timeout=TIMEOUT, check=False
    )


def check_ok(proc: subprocess.CompletedProcess[str], what: str) -> None:
    check(proc.returncode == 0, f"{what} exited {proc.returncode}\nstdout:\n{proc.stdout}\nstderr:\n{proc.stderr}")


def check_installed_wheel(wheel: Path) -> None:
    """The installed package is ``wheel``'s, not a copy of the same version from an index: every package file
    has the hash ``wheel``'s RECORD gives it.
    """
    with zipfile.ZipFile(wheel) as archive:
        record = next(name for name in archive.namelist() if name.endswith(".dist-info/RECORD"))
        rows = csv.reader(io.StringIO(archive.read(record).decode("utf-8")))
        built = {row[0]: row[1] for row in rows if row and row[0].startswith("stack_intel/")}
    files = importlib.metadata.distribution("stack-intel").files or []
    installed = {
        str(f): f"{f.hash.mode}={f.hash.value}"
        for f in files
        if f.hash is not None and str(f).startswith("stack_intel/")
    }
    check(installed == built, f"the installed stack_intel is not the one in {wheel.name}")


def check_installed_package() -> None:
    package = Path(stack_intel.__file__).resolve().parent
    check(package.is_relative_to(Path(sys.prefix).resolve()), f"stack_intel imported from {package}, not the venv")
    check(not package.is_relative_to(CHECKOUT), f"stack_intel imported from the checkout: {package}")
    files = resources.files("stack_intel")
    for rel in ("ts/helper.cjs", "ts/package.json", "ts/package-lock.json", "ts/bunfig-empty.toml", "ts/tsconfig.json"):
        check(files.joinpath(rel).is_file(), f"{rel} missing from the installed package")
    check(any(package.glob("ts/*.cjs")) and any(package.glob("oracles/*.cjs")), "no ts/*.cjs or oracles/*.cjs")
    snapshots = [path.parent.name for path in package.glob("templates/*/entries.json")]
    check("0.3.0rc6" in snapshots, f"the templates of earlier releases are missing: {snapshots}")
    for version in snapshots:
        for name in ("entries.json", "workflow.yml"):
            check(files.joinpath(f"templates/{version}/{name}").is_file(), f"templates/{version}/{name} missing")
    leaked = [str(p) for p in package.rglob("node_modules")]
    check(not leaked, f"node_modules packaged: {leaked}")
    record = importlib.metadata.distribution("stack-intel").files or []
    packaged_cjs = {str(f) for f in record if str(f).endswith(".cjs")}
    for path in [*package.glob("ts/*.cjs"), *package.glob("oracles/*.cjs")]:
        check(path.relative_to(package.parent).as_posix() in packaged_cjs, f"{path} is not in the wheel's RECORD")


def canonical(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def check_locked_set() -> None:
    """Every installed distribution is one the locked extra pins, at a version uv.lock holds for it.

    Compared in this direction, the check needs no marker evaluation.
    """
    metadata = importlib.metadata.metadata("stack-intel")
    check("locked" in (metadata.get_all("Provides-Extra") or []), "the wheel has no locked extra")
    pinned = {
        canonical(requirement.split("==", 1)[0].strip())
        for requirement in metadata.get_all("Requires-Dist") or []
        if "extra == 'locked'" in requirement
    }
    lock = tomllib.loads((CHECKOUT / "uv.lock").read_text(encoding="utf-8"))
    versions: dict[str, set[str]] = {}
    for package in lock["package"]:
        versions.setdefault(canonical(package["name"]), set()).add(package.get("version", ""))
    for dist in importlib.metadata.distributions():
        name = canonical(dist.metadata["Name"])
        if name == "stack-intel":
            continue
        check(name in pinned, f"{name} is installed but the locked extra does not pin it")
        locked = sorted(versions.get(name, set()))
        check(dist.version in locked, f"{name} {dist.version} is installed, uv.lock holds {locked}")


def check_version(env: dict[str, str], cwd: Path) -> None:
    proc = run(env, cwd, "--version")
    check_ok(proc, "stack-intel --version")
    expected = f"stack-intel {importlib.metadata.version('stack-intel')}"
    check(proc.stdout.strip() == expected, f"--version printed {proc.stdout!r}, expected {expected!r}")


def write_fixture(repo: Path, env: dict[str, str]) -> None:
    for rel, text in FILES.items():
        path = repo / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    for git in (["init", "-q"], ["add", "-A"]):
        subprocess.run(["git", *git], cwd=repo, env=env, check=True)


def check_commands(env: dict[str, str], repo: Path) -> None:
    check_ok(run(env, repo, "setup"), "stack-intel setup")
    check_ok(run(env, repo, "config-check"), "stack-intel config-check")
    proc = run(env, repo, "doc-check")
    check_ok(proc, "stack-intel doc-check on the clean fixture")
    check(proc.stdout == "", f"doc-check printed findings on the clean fixture:\n{proc.stdout}")
    check(CLEAN_SUMMARY in proc.stderr.splitlines(), f"expected {CLEAN_SUMMARY!r} in:\n{proc.stderr}")


def check_doc_check_fails_on_drift(env: dict[str, str], repo: Path) -> None:
    main = repo / "backend/service_backend/main.py"
    main.write_text(MAIN.replace('"/api/items"', '"/api/things"'), encoding="utf-8")
    proc = run(env, repo, "doc-check")
    check(proc.returncode == 1, f"doc-check after renaming the route exited {proc.returncode}\n{proc.stderr}")
    check(ROUTE_NOT_FOUND in proc.stdout.splitlines(), f"expected {ROUTE_NOT_FOUND!r} in:\n{proc.stdout}")


async def check_mcp(env: dict[str, str], repo: Path) -> None:
    server = StdioServerParameters(command=str(STACK_INTEL), args=["mcp", "--repo-root", str(repo)], env=env)
    async with stdio_client(server) as (read, write), ClientSession(read, write) as session:
        await session.initialize()
        names = {tool.name for tool in (await session.list_tools()).tools}
        check(names == TOOLS, f"tools {sorted(names)}, expected {sorted(TOOLS)}")
        result = await session.call_tool("status", {"output_format": "json"})
        check(not result.is_error, f"status failed: {result.content}")
        (item,) = result.content
        text = getattr(item, "text", "")
        payload = json.loads(text)
        check(payload.get("repo_root") == str(repo), f"status repo_root {payload.get('repo_root')!r}, expected {repo}")
        navigation = payload.get("navigation") or {}
        check(navigation.get("usable") is True, f"status navigation {navigation!r}: the pinned ty is not installed")
        result = await session.call_tool("symbol_refs", {"name": "list_items", "output_format": "json"})
        check(not result.is_error, f"symbol_refs failed: {result.content}")
        (item,) = result.content
        answer = json.loads(getattr(item, "text", ""))
        found = (answer.get("status"), answer.get("cause"), answer.get("detail"))
        check(found[0] == "proven", f"symbol_refs list_items answered {found}: the installed ty did not run")


def main() -> None:
    if len(sys.argv) != 2:
        sys.exit("usage: <venv>/bin/python tests/wheel_smoke.py <the wheel it installed>")
    check_installed_wheel(Path(sys.argv[1]))
    check_installed_package()
    check_locked_set()
    with tempfile.TemporaryDirectory(prefix="stack-intel-smoke-") as tmp:
        root = Path(tmp).resolve()
        (root / "config").mkdir()
        env = {
            **os.environ,
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": os.devnull,
            "XDG_CONFIG_HOME": str(root / "config"),
            "STACK_INTEL_CACHE_DIR": str(root / "cache"),
        }
        env.pop("STACK_INTEL_TYPESCRIPT_DIR", None)
        repo = root / "repo"
        check_version(env, root)
        write_fixture(repo, env)
        check_commands(env, repo)
        asyncio.run(asyncio.wait_for(check_mcp(env, repo), TIMEOUT))
        check_doc_check_fails_on_drift(env, repo)
    print("wheel smoke: ok")


if __name__ == "__main__":
    main()
