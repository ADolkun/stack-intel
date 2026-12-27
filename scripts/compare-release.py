"""Compare what a checkout costs on a large repository with what the last release on PyPI costs.

    uv run --locked python scripts/compare-release.py --repo PATH

Measures doc-check, doc-impact over a large merge, and a Stop after a backend edit and after a frontend edit, each cold
and warm, as CPU seconds, wall seconds and peak memory of every process the command starts, a reader that outlives it
included. Cold starts on an empty cache; warm runs again on the same one, a Stop in a session of its own. The hooks run
without their time limits, so that a slow one costs what it takes. The two sides alternate and each step's best of
``--runs`` counts, since the machine may be busy: CPU time and memory are judged, wall time is only shown. The repository
is copied first, so nothing in it changes.

Exit status: 1 when a step is clearly worse than the release, 2 when something could not be measured, else 0.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import tomllib
import traceback
import urllib.request
import uuid
from collections.abc import Iterator
from contextlib import suppress
from dataclasses import dataclass, field
from pathlib import Path

import psutil

CHECKOUT = Path(__file__).resolve().parent.parent
PYPI = "https://pypi.org/pypi/stack-intel/json"
CACHE = Path.home() / ".cache" / "stack-intel-compare"

# A public repository of the audit corpus with a FastAPI backend and a TypeScript frontend, for a machine that has no
# large one of its own.
CORPUS_URL = "https://github.com/mealie-recipes/mealie.git"
CORPUS_COMMIT = "cdc5fca567a6022faa0c7a6f7ea6d9e3310fbbbd"
# GitHub has answered a CI runner's fetch with 403 and served the next one.
FETCH_WAITS = (30, 60)
# Commits fetched: enough for a merge of MERGE_FILES files.
CORPUS_DEPTH = 1000
CORPUS_CONFIG = """\
[backend]
root = "."
package = "mealie"
app = "mealie.app:app"

[frontend]
root = "frontend"

# Without a client no call is compared, and a Stop never reads the frontend.
[[frontend.clients]]
kind = "global"
name = "fetch"
url_arg = 0
init_arg = 1

[[frontend.clients]]
kind = "instance"
package = "axios"
export = "default"

[docs]
scope = ["*.md", "docs/**/*.md"]
"""
# Its docs name few functions, and doc-impact's cost grows with the mentions of names a merge defines.
CORPUS_PACKAGE = "mealie"
CORPUS_MENTIONS = 1000

# Clearly worse: over both the ratio and the difference. Between runs of one version against itself, a step's CPU time
# has differed by a third (1.3 s, a reader started beside a hook) and its peak memory by an eighth.
CPU_RATIO, CPU_SECONDS = 1.5, 2.0
MEMORY_RATIO, MEMORY_MB = 1.25, 100.0

MERGE_FILES = 1000
SAMPLE_S = 0.05
STEP_LIMIT_S = 900
MARK = "STACK_INTEL_COMPARE"
# `stack-intel hook EVENT` with no limit on its time. Exit 3: this version keeps its limits elsewhere.
HOOK = """\
import sys
from stack_intel import cli, hooks
limits = getattr(hooks, "GIVE_UP_S", None)
if not isinstance(limits, dict) or "stop" not in limits:
    sys.exit(3)
limits.update(dict.fromkeys(limits, 600.0))
if hasattr(hooks, "CHECK_S"):
    hooks.CHECK_S = 600.0
sys.exit(cli.main(["hook", sys.argv[1]]))
"""

ROUTE_RE = re.compile(r"""@\w+\.(?:get|post|put|delete|patch)\(\s*["']/[^"'\n]*""")
CALL_RE = re.compile(r"""["'`]/(?:api|v1)/""")


class CannotMeasureError(Exception):
    pass


@dataclass
class Cost:
    cpu: float
    wall: float
    memory: float

    def best(self, other: Cost) -> Cost:
        return Cost(min(self.cpu, other.cpu), min(self.wall, other.wall), min(self.memory, other.memory))


@dataclass
class Tree:
    """The processes one command starts, sampled while they run."""

    mark: str
    seen: dict[psutil.Process, float] = field(default_factory=dict)
    since: float = field(default_factory=time.time)
    looked: set[int] = field(default_factory=set)
    peak: float = 0.0

    def sample(self) -> bool:
        """Whether any of them still runs."""
        pids = {process.pid for process in self.seen}
        for process in psutil.process_iter(["ppid"]):
            if process.pid in pids:
                continue
            if process.info["ppid"] in pids or self._orphan(process):
                self.seen[process] = 0.0
                pids.add(process.pid)
        memory, alive = 0.0, False
        for process in self.seen:
            try:
                with process.oneshot():
                    if process.status() == psutil.STATUS_ZOMBIE:
                        continue
                    times = process.cpu_times()
                    self.seen[process] = times.user + times.system
                    memory += process.memory_info().rss
                    alive = True
            except psutil.Error:
                continue
        self.peak = max(self.peak, memory)
        return alive

    def _orphan(self, process: psutil.Process) -> bool:
        """A reader whose parent ended before a sample saw it: it carries the command's mark."""
        if process.pid in self.looked:
            return False
        self.looked.add(process.pid)
        try:
            return process.create_time() >= self.since - 1 and process.environ().get(MARK) == self.mark
        # psutil on macOS raises SystemError for a process that ends while its environment is read.
        except psutil.Error, SystemError:
            return False


def measure(argv: list[str], cwd: Path, env: dict[str, str], stdin: str = "") -> tuple[Cost, str]:
    mark = uuid.uuid4().hex
    with tempfile.TemporaryFile("w+") as given, tempfile.TemporaryFile("w+") as out:
        given.write(stdin)
        given.seek(0)
        started = time.monotonic()
        root = subprocess.Popen(argv, cwd=cwd, env=env | {MARK: mark}, stdin=given, stdout=out, stderr=out)
        tree = Tree(mark, {psutil.Process(root.pid): 0.0})
        status, wall, reaped, ended = None, 0.0, 0.0, set[int]()
        while True:
            alive = tree.sample()
            if status is None:
                pid, code, usage = os.wait4(root.pid, os.WNOHANG)
                if pid:
                    status, wall = os.waitstatus_to_exitcode(code), time.monotonic() - started
                    reaped = usage.ru_utime + usage.ru_stime
                    ended = {root.pid} | {process.pid for process in tree.seen if not process.is_running()}
                    root.returncode = status
            elif not alive:
                break
            if time.monotonic() - started > STEP_LIMIT_S:
                for process in tree.seen:
                    with suppress(psutil.Error):
                        process.kill()
                raise CannotMeasureError(f"{' '.join(argv)} ran over {STEP_LIMIT_S} s")
            time.sleep(SAMPLE_S)
        out.seek(0)
        said = out.read()
    if status not in (0, 1):
        raise CannotMeasureError(f"{' '.join(argv)} exited {status}: {said[-2000:]}")
    # wait4 has the short children the samples miss, but not the processes that outlived the command, and not one that
    # ended without being waited for, such as the compiler the helper kills. Each sum is a floor, so the larger counts.
    later = sum(used for process, used in tree.seen.items() if process.pid not in ended)
    cpu = max(reaped + later, sum(tree.seen.values()))
    return Cost(cpu, wall, tree.peak / 1e6), said


def run(*argv: str | Path, cwd: Path | None = None, env: dict[str, str] | None = None) -> str:
    done = subprocess.run([str(a) for a in argv], cwd=cwd, env=env, capture_output=True, text=True, check=False)
    if done.returncode:
        raise CannotMeasureError(f"{' '.join(map(str, argv))} exited {done.returncode}: {done.stderr.strip()[-2000:]}")
    return done.stdout


def git(repo: Path, *args: str) -> str:
    return run("git", "-C", repo, *args).strip()


@dataclass
class Side:
    name: str
    # The environment stack-intel is installed in.
    venv: Path
    # Holds the TypeScript `setup` installed, which each cold cache borrows.
    tools: Path

    @property
    def command(self) -> Path:
        return self.venv / "bin" / "stack-intel"

    def hook(self, event: str) -> list[str]:
        return [str(self.venv / "bin" / "python"), "-I", "-c", HOOK, event]

    def env(self, cache: Path) -> dict[str, str]:
        if not (cache / "ts").exists():
            cache.mkdir(parents=True, exist_ok=True)
            (cache / "ts").symlink_to(self.tools / "ts")
        kept = {k: v for k, v in os.environ.items() if k not in ("VIRTUAL_ENV", "STACK_INTEL_TYPESCRIPT_DIR")}
        return kept | {"STACK_INTEL_CACHE_DIR": str(cache)}


def latest_release() -> str:
    with urllib.request.urlopen(PYPI, timeout=60) as answer:
        releases = json.load(answer)["releases"]
    uploads = {
        version: max(f["upload_time_iso_8601"] for f in files)
        for version, files in releases.items()
        if files and not all(f["yanked"] for f in files)
    }
    return max(uploads, key=uploads.__getitem__)


def side(name: str, venv: Path, work: Path) -> Side:
    made = Side(name, venv, work / f"tools-{name}")
    made.tools.mkdir()
    # From outside `work`: setup installs nothing into a cache inside the repository it is run in.
    run(made.command, "setup", cwd=venv, env=os.environ | {"STACK_INTEL_CACHE_DIR": str(made.tools)})
    return made


def release_side(version: str, work: Path) -> Side:
    venv = work / "release"
    run("uv", "venv", "--quiet", "--python", "3.14", venv)
    options = ("--quiet", "--compile-bytecode", "--python", venv / "bin" / "python")
    run("uv", "pip", "install", *options, f"stack-intel[locked]=={version}")
    return side(version, venv, work)


def head_side(checkout: Path, work: Path) -> Side:
    venv = work / "head"
    # An environment of its own: an exact sync of the checkout's would take the tools out of it.
    env = {k: v for k, v in os.environ.items() if k != "VIRTUAL_ENV"} | {"UV_PROJECT_ENVIRONMENT": str(venv)}
    run("uv", "sync", "--quiet", "--locked", "--no-default-groups", "--compile-bytecode", cwd=checkout, env=env)
    return side("head", venv, work)


def corpus_clone() -> Path:
    clone = CACHE / f"corpus-{CORPUS_COMMIT[:12]}"
    if not (clone / ".git").exists():
        run("git", "init", "--quiet", clone)
    fetch = ("fetch", "--quiet", "--depth", str(CORPUS_DEPTH), CORPUS_URL, CORPUS_COMMIT)
    for wait in FETCH_WAITS:
        try:
            git(clone, *fetch)
            break
        except CannotMeasureError as failure:
            print(f"compare-release: trying again in {wait} s: {failure}", file=sys.stderr)
            time.sleep(wait)
    else:
        git(clone, *fetch)
    git(clone, "-c", "advice.detachedHead=false", "switch", "--quiet", "--detach", CORPUS_COMMIT)
    return clone


def mention(repo: Path, names: int) -> None:
    """Commit ``names`` new functions and a page that names each."""
    named = [f"compare_release_{number}" for number in range(names)]
    module, page = repo / CORPUS_PACKAGE / "compare_release.py", repo / "docs" / "compare-release.md"
    module.write_text("".join(f"def {name}(a):\n    return a\n\n\n" for name in named), encoding="utf-8")
    page.parent.mkdir(exist_ok=True)
    page.write_text("".join(f"Call `{name}()` first.\n\n" for name in named), encoding="utf-8")
    git(repo, "add", "-f", "--", str(module), str(page))
    author = ("-c", "user.name=compare", "-c", "user.email=compare@localhost", "-c", f"core.hooksPath={os.devnull}")
    git(repo, *author, "commit", "--quiet", "--no-verify", "-m", "new functions and a page that names them")


def copy_of(source: Path, config: str | None, work: Path) -> Path:
    repo = work / "repo"
    run("git", "clone", "--quiet", "--no-hardlinks", source, repo)
    git(repo, "-c", "advice.detachedHead=false", "switch", "--quiet", "--detach", git(source, "rev-parse", "HEAD"))
    if (source / ".stack-intel").is_dir():
        shutil.copytree(source / ".stack-intel", repo / ".stack-intel", dirs_exist_ok=True)
    elif config:
        (repo / ".stack-intel").mkdir(exist_ok=True)
        (repo / ".stack-intel" / "config.toml").write_text(config, encoding="utf-8")
    if not (repo / ".stack-intel" / "config.toml").is_file():
        raise CannotMeasureError(f"{source} has no .stack-intel/config.toml")
    # The frontend's installed packages are what make its types large, and a clone has none.
    for found in [*source.glob("node_modules"), *source.glob("*/node_modules"), *source.glob("*/*/node_modules")]:
        where = repo / found.relative_to(source)
        if "node_modules" not in found.parent.parts and where.parent.is_dir() and not where.exists():
            where.symlink_to(found)
    with (repo / ".git" / "info" / "exclude").open("a", encoding="utf-8") as ignored:
        ignored.write("node_modules\n.stack-intel/\n")
    return repo


def merge_base(repo: Path) -> str:
    """The nearest first-parent ancestor whose difference to HEAD is a large merge, else the oldest."""
    commits = git(repo, "rev-list", "--first-parent", "HEAD").split()
    if len(commits) < 2:
        raise CannotMeasureError("doc-impact needs a commit before HEAD: this repository has one")
    at = 1
    while (
        at < len(commits) - 1 and len(git(repo, "diff", "--name-only", commits[at], "HEAD").splitlines()) < MERGE_FILES
    ):
        at = min(at * 2, len(commits) - 1)
    return commits[at]


def edited(repo: Path, root: str, suffixes: tuple[str, ...], pattern: re.Pattern[str]) -> tuple[Path, int]:
    """(the file under ``root`` that ``pattern`` matches most, where its first match ends)."""
    best: tuple[int, str, int] | None = None
    for name in git(repo, "ls-files", "--", root).splitlines():
        if not name.endswith(suffixes) or re.search(r"(?:^|/)tests?/|\.(?:test|spec|gen|d)\.|/generated/", name):
            continue
        found = list(pattern.finditer((repo / name).read_text(encoding="utf-8", errors="replace")))
        if found and (best is None or len(found) > best[0]):
            best = (len(found), name, found[0].end())
    if best is None:
        raise CannotMeasureError(f"no file under {root} to edit: none matches {pattern.pattern}")
    return repo / best[1], best[2]


@dataclass
class Plan:
    repo: Path
    base: str
    backend: tuple[Path, int]
    frontend: tuple[Path, int]


def plan(repo: Path, base: str | None) -> Plan:
    config = tomllib.loads((repo / ".stack-intel" / "config.toml").read_text(encoding="utf-8"))
    return Plan(
        repo,
        base or merge_base(repo),
        edited(repo, config["backend"]["root"], (".py",), ROUTE_RE),
        edited(repo, config["frontend"]["root"], (".ts", ".tsx"), CALL_RE),
    )


def stopped(cache: Path, session: str) -> bool:
    """Whether the Stop of ``session`` finished its comparison, as it records it, and left nothing in the record
    of its check: a part it could not compare stays there. A release without records has none.
    """
    events = cache / "hooks" / session / "events.jsonl"
    if not events.is_file() or '"stop_digest"' not in events.read_text(encoding="utf-8"):
        return False
    return not any(record.stat().st_size for record in cache.glob(f"checks/*/{session}-*.jsonl"))


def stop_steps(side: Side, plan: Plan, cache: Path, edit: str) -> Iterator[tuple[str, Cost]]:
    path, at = plan.backend if edit == "backend" else plan.frontend
    env = side.env(cache)
    before = path.read_text(encoding="utf-8")
    for number, warmth in enumerate(("cold", "warm"), 1):
        session = uuid.uuid4().hex
        given = json.dumps({"session_id": session, "cwd": str(plan.repo), "source": "startup"})
        cost, _ = measure(side.hook("session-start"), plan.repo, env, given)
        yield f"session-start before the {edit} edit, {warmth}", cost
        try:
            path.write_text(f"{before[:at]}-compare{number}{before[at:]}", encoding="utf-8")
            cost, said = measure(side.hook("stop"), plan.repo, env, given)
        finally:
            path.write_text(before, encoding="utf-8")
        # A hook exits 0 whatever happens to it, and one that did nothing is cheap.
        if not stopped(cache, session) or "not checked" in said:
            raise CannotMeasureError(f"{side.name}: the Stop after the {edit} edit did not check it: {said[-1000:]}")
        yield f"stop after a {edit} edit, {warmth}", cost


def round_of(side: Side, plan: Plan, work: Path, scenario: str) -> Iterator[tuple[str, Cost]]:
    """One scenario of one side, on a cache of its own."""
    with tempfile.TemporaryDirectory(dir=work) as cache:
        if scenario in ("backend", "frontend"):
            yield from stop_steps(side, plan, Path(cache), scenario)
            return
        argv = [str(side.command), scenario, *(["--base", plan.base] if scenario == "doc-impact" else [])]
        for warmth in ("cold", "warm"):
            cost, _ = measure(argv, plan.repo, side.env(Path(cache)))
            yield f"{scenario}, {warmth}", cost


def measured(sides: tuple[Side, Side], plan: Plan, work: Path, runs: int) -> dict[str, dict[str, Cost]]:
    """Each step's best cost by side name, the sides taking turns at going first."""
    costs: dict[str, dict[str, Cost]] = {}
    for number in range(runs):
        for scenario in ("doc-check", "doc-impact", "backend", "frontend"):
            for one in sides if number % 2 == 0 else sides[::-1]:
                for step, cost in round_of(one, plan, work, scenario):
                    best = costs.setdefault(step, {})
                    best[one.name] = cost.best(best[one.name]) if one.name in best else cost
                    print(
                        f"run {number + 1}: {one.name}: {step}: {cost.cpu:.1f} cpu s, {cost.wall:.1f} s, "
                        f"{cost.memory:.0f} MB",
                        file=sys.stderr,
                        flush=True,
                    )
    return costs


def over(before: float, after: float, ratio: float, least: float) -> bool:
    return after > before * ratio and after - before > least


def worse(before: Cost, after: Cost) -> list[str]:
    out = []
    if over(before.cpu, after.cpu, CPU_RATIO, CPU_SECONDS):
        out.append(f"CPU {before.cpu:.1f} s -> {after.cpu:.1f} s")
    if over(before.memory, after.memory, MEMORY_RATIO, MEMORY_MB):
        out.append(f"peak memory {before.memory:.0f} MB -> {after.memory:.0f} MB")
    return out


def report(costs: dict[str, dict[str, Cost]], release: str) -> int:
    print(f"\n{'':44}{release:>24}{'this checkout':>24}")
    print(f"{'step':44}{'cpu s  wall s     MB':>24}{'cpu s  wall s     MB':>24}")
    failures: list[str] = []
    for step, by in costs.items():
        cells = [f"{c.cpu:7.1f}{c.wall:8.1f}{c.memory:7.0f}" for c in (by[release], by["head"])]
        print(f"{step:44}{cells[0]:>24}{cells[1]:>24}")
        failures += [f"{step}: {said}" for said in worse(by[release], by["head"])]
    for failure in failures:
        print(f"WORSE: {failure}")
    if not failures:
        print(f"no step is clearly worse than {release}")
    return 1 if failures else 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--repo", type=Path, help="a repository with a stack-intel config (default: a public one)")
    parser.add_argument("--head", type=Path, default=CHECKOUT, help="the checkout to measure (default: this one)")
    parser.add_argument("--release", help="the version to compare with (default: the last on PyPI)")
    parser.add_argument("--base", help=f"doc-impact's base (default: a merge of {MERGE_FILES} files or more)")
    parser.add_argument("--runs", type=int, default=2, help="runs of each side, the best of which counts")
    args = parser.parse_args(argv)
    CACHE.mkdir(parents=True, exist_ok=True)
    try:
        release = args.release or latest_release()
        with tempfile.TemporaryDirectory(dir=CACHE) as made:
            work = Path(made)
            source = args.repo.expanduser().resolve() if args.repo else corpus_clone()
            repo = copy_of(source, None if args.repo else CORPUS_CONFIG, work)
            if not args.repo:
                mention(repo, CORPUS_MENTIONS)
            sides = (release_side(release, work), head_side(args.head.resolve(), work))
            return report(measured(sides, plan(repo, args.base), work, args.runs), release)
    except (CannotMeasureError, OSError) as failure:
        print(f"compare-release: {failure}", file=sys.stderr)
        return 2
    except Exception:  # noqa: BLE001 -- exit 2, not the 1 an uncaught exception gives, which says "worse"
        traceback.print_exc()
        return 2


if __name__ == "__main__":
    sys.exit(main())
