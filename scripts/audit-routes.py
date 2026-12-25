# /// script
# requires-python = ">=3.14"
# dependencies = []
# ///
"""Compare the route analysis of two stack-intel revisions over real frontends.

Scans every repository of a corpus with each revision and pairs the call rows (file, line, client and URL), the
diagnostics and the wrappers ``init`` would propose. Both sides read the same clients: the repository's own
``[[frontend.clients]]``, else ``fetch``, an ``axios`` instance, and the clients and wrappers that base's ``init``
finds. The corpus, the revisions and the clones are those of ``audit-verdicts.py``, beside this script.

A scan's CPU time is the fastest of two, and a repository whose head then looks slower is scanned twice more. The
pass that proposes wrappers is not timed.

Each revision scans a repository twice, in the order base, head, head, base, and every CPU time is kept: one time
has measured half again over the next on the same code. A repository is slower when each of head's times is over each
of base's by more than 1.2 times and 0.3 s, not slower when none is, and its time is not settled otherwise. The pass
that proposes wrappers is not timed.

Exit status, the first that applies: 3 when a file's analysis newly fails (``analysis_failed``) or head cannot scan
a repository base scanned; 4 when a repository is slower; 1 when a row was lost, a method became ``UNKNOWN`` or a
diagnostic is new; 2 when a repository could not be scanned, its time is not settled or the audit itself failed;
0 otherwise.
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import sys
import time
import traceback
from collections import Counter
from collections.abc import Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, Protocol

if TYPE_CHECKING:
    from types import ModuleType


def _load_verdicts() -> ModuleType:
    spec = importlib.util.spec_from_file_location(
        "audit_routes_verdicts", Path(__file__).with_name("audit-verdicts.py")
    )
    assert spec is not None  # noqa: S101 -- tells the type checker what the lookup above guarantees
    assert spec.loader is not None  # noqa: S101 -- the same
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


verdicts = _load_verdicts()

SLOWER_RATIO = 1.2
SLOWER_SECONDS = 0.3  # under this a ratio measures the interpreter's noise
TIMINGS = 2  # of each side


def over(before: float, after: float) -> bool:
    return after > before * SLOWER_RATIO and after - before >= SLOWER_SECONDS


def slower(before: Sequence[float], after: Sequence[float]) -> bool | None:
    """Whether head's CPU times are over base's; None where the times do not say."""
    if min(len(before), len(after)) < TIMINGS:
        return None
    if over(max(before), min(after)):
        return True
    return None if over(min(before), max(after)) else False


class _Side(Protocol):
    """What this script reads of ``audit-verdicts.py``'s ``Side``, which no import statement can name."""

    python: str


# Preloaded into the helper. The helper kills its compiler and exits at once, which leaves the compiler's CPU time,
# often more than the helper's own, to no process that waits for it. This holds the exit until the compiler is waited for.
REAP = """\
const { ChildProcess } = require("child_process");
const live = new Set();
const spawn = ChildProcess.prototype.spawn;
ChildProcess.prototype.spawn = function (...args) {
  const result = spawn.apply(this, args);
  live.add(this);
  this.once("exit", () => live.delete(this));
  return result;
};
const exit = process.exit.bind(process);
process.exit = (code) => {
  if (live.size === 0) return exit(code);
  for (const child of live) {
    child.ref();
    child.once("exit", () => live.size === 0 && exit(code));
    child.kill("SIGKILL");
  }
};
"""

# Runs inside a revision's environment. The second argument is the clients to scan with, or null for base, which
# chooses them for both sides.
DRIVER = """\
import dataclasses, json, os, sys, tempfile
from pathlib import Path
from stack_intel import provision, route_map, shape_frontend, ts_bridge
from stack_intel.config import ClientSpec, load_config, parse_config
from stack_intel.repo_files import list_repo_files
from stack_intel.repo_shape import Survey

# A client whose config names no `base_path`: "" in a revision that has no other word for it, where a later one reads ""
# as a path set to nothing. Between the two runs it is null.
UNSET = {f.name: f.default for f in dataclasses.fields(ClientSpec)}["base_path"]

repo, given = Path(sys.argv[1]), json.loads(sys.argv[2])
config = load_config(repo).frontend if (repo / ".stack-intel/config.toml").is_file() else None
default = sys.argv[3] if len(sys.argv) > 3 else '[frontend]\\nroot = "."\\n'
frontend = config or parse_config(default).require_frontend()
toolchain = provision.find_toolchain(repo, frontend_root=frontend.root)
work = tempfile.TemporaryDirectory()
reap = Path(work.name) / "reap.cjs"
reap.write_text(REAP, encoding="utf-8")
runtime_argv = ts_bridge.Toolchain.runtime_argv
ts_bridge.Toolchain.runtime_argv = lambda self: [*runtime_argv(self), "-r", str(reap)]


def scan(clients, propose=False):
    result = route_map.scan_frontend(
        repo, dataclasses.replace(frontend, clients=tuple(clients)), toolchain, propose_wrappers=propose
    )
    if isinstance(result, route_map.FrontendUnavailable):
        sys.exit(result.message)
    return result


start = list(frontend.clients)
if not start:
    found = shape_frontend._found_clients(Survey(repo, list_repo_files(repo)), frontend)
    plain = [
        ClientSpec(kind="global", name="fetch", url_arg=0, init_arg=1),
        ClientSpec(kind="instance", package="axios", export="default"),
    ]
    start = list(dict.fromkeys(plain + [
        client.spec for client in found
        if client.spec is not None and client.spec.kind != "global" and client.spec.package != "axios"
    ]))
wrappers = scan(start, propose=True).wrappers
if given is not None:
    clients = [
        ClientSpec(**client | {"base_path": UNSET if client["base_path"] is None else client["base_path"]})
        for client in given
    ]
elif frontend.clients:
    clients = start
else:
    clients = list(dict.fromkeys(start + [
        ClientSpec(
            kind="method" if w.member else "call", module=w.module, export=w.export, member=w.member,
            url_arg=w.url_arg, init_arg=w.init_arg, default_method=w.default_method, base_path=w.base_path or UNSET,
        )
        for w in wrappers
    ]))


def cpu():
    # The children are the Node helper and, through REAP, its compiler: both are waited for when the scan returns.
    times = os.times()
    return times.user + times.system + times.children_user + times.children_system


started = cpu()
result = scan(clients)
seconds = cpu() - started


def url(variant):
    return "".join(part["text"] if "text" in part else "{" + part["expr"] + "}" for part in variant["parts"])


json.dump({
    "cpu_seconds": round(seconds, 2),
    "clients": [
        dataclasses.asdict(client) | ({"base_path": None} if client.base_path == UNSET else {}) for client in clients
    ],
    "wrappers": [
        f"{w.module} {w.export}{'.' + w.member if w.member else ''} (url_arg {w.url_arg}, init_arg {w.init_arg}, "
        f"default {w.default_method}{', base ' + w.base_path if w.base_path else ''})"
        for w in wrappers
    ],
    "rows": [
        [c["file"], c["line"], c["client"] or "", c["method"], url(v)] for c in result.calls for v in c["urls"]
    ],
    "diagnostics": [[p.file or "", p.line or 0, p.kind, p.message] for p in result.problems if p.is_diagnostic],
}, sys.stdout)
"""


@dataclass
class RepoResult:
    entry: Any
    commit: str = ""
    error: str | None = None
    runs: dict[str, dict[str, Any]] = field(default_factory=dict)


@dataclass
class Comparison:
    """What differs between one repository's two runs, each item as the text the report prints."""

    lost: list[str] = field(default_factory=list)
    gained: list[str] = field(default_factory=list)
    changed: list[str] = field(default_factory=list)
    unknown: list[str] = field(default_factory=list)  # the changed methods that became UNKNOWN
    new: list[str] = field(default_factory=list)
    gone: list[str] = field(default_factory=list)
    reworded: list[str] = field(default_factory=list)
    unproposed: list[str] = field(default_factory=list)
    crashed: list[str] = field(default_factory=list)  # the new diagnostics that are analysis_failed
    known: list[str] = field(default_factory=list)  # the changed methods that were UNKNOWN

    @property
    def regressed(self) -> bool:
        return bool(self.lost or self.unknown or self.new)


def _paired[K](
    base: Sequence[tuple[K, str]], head: Sequence[tuple[K, str]]
) -> tuple[list[tuple[K, str, str]], list[tuple[K, str]], list[tuple[K, str]]]:
    """``(site, value)`` items as ``(changed, removed, added)``: at one site, a value only base has and one only
    head has are one change from the first to the second.
    """
    before, after = Counter(base), Counter(head)
    removed, added = sorted((before - after).elements()), sorted((after - before).elements())
    changed = []
    for site, value in list(removed):
        match = next((item for item in added if item[0] == site), None)
        if match is not None:
            added.remove(match)
            removed.remove((site, value))
            changed.append((site, value, match[1]))
    return changed, removed, added


def compare(base: dict[str, Any], head: dict[str, Any]) -> Comparison:
    def rows(run: dict[str, Any]) -> list[tuple[tuple[str, int, str, str], str]]:
        return [((file, line, client, url), method) for file, line, client, method, url in run["rows"]]

    def diagnostics(run: dict[str, Any]) -> list[tuple[tuple[str, int, str], str]]:
        return [((file, line, kind), message) for file, line, kind, message in run["diagnostics"]]

    def row(site: tuple[str, int, str, str], method: str) -> str:
        file, line, client, url = site
        return f"{file}:{line}  {method} {url}  ({client})"

    def said(site: tuple[str, int, str], message: str) -> str:
        return f"{site[2]}  {message}"

    out = Comparison()
    methods, lost, gained = _paired(rows(base), rows(head))
    out.lost = [row(*item) for item in lost]
    out.gained = [row(*item) for item in gained]
    for (file, line, client, url), before, after in methods:
        text = f"{file}:{line}  {url}  ({client})  {before} -> {after}"
        out.changed.append(text)
        if after == "UNKNOWN":
            out.unknown.append(text)
        if before == "UNKNOWN":
            out.known.append(text)
    reworded, gone, new = _paired(diagnostics(base), diagnostics(head))
    out.new = [said(*item) for item in new]
    out.crashed = [said(site, message) for site, message in new if site[2] == "analysis_failed"]
    out.gone = [said(*item) for item in gone]
    out.reworded = [f"{said(site, before)}\n      -> {after}" for site, before, after in reworded]
    out.unproposed = sorted((Counter(base["wrappers"]) - Counter(head["wrappers"])).elements())
    return out


SECTIONS = (
    ("rows lost", "lost"),
    ("rows gained", "gained"),
    ("methods changed", "changed"),
    ("files newly failing analysis", "crashed"),
    ("new diagnostics", "new"),
    ("gone diagnostics", "gone"),
    ("reworded diagnostics", "reworded"),
    ("wrappers no longer proposed", "unproposed"),
)


def report(results: Sequence[RepoResult], sides: Sequence[Any], seconds: float) -> tuple[dict[str, Any], str, int]:
    """(the JSON comparison, the text report, the exit status)."""
    scanned = [(r, compare(r.runs["base"], r.runs["head"])) for r in results if r.error is None]
    failed = [r for r in results if r.error is not None]

    def where(r: RepoResult) -> str:
        return f"{r.entry.name}@{r.commit[:12]}"

    rows = {side: sum(len(r.runs[side]["rows"]) for r, _ in scanned) for side in ("base", "head")}
    lines = [
        f"base {sides[0].spec} ({sides[0].sha}), head {sides[1].spec} ({sides[1].sha})",
        f"{len(scanned)} of {len(results)} repositories scanned, rows {rows['base']} -> {rows['head']}, {seconds:.0f}s",
    ]
    for title, name in SECTIONS:
        found = [(r, item) for r, comparison in scanned for item in getattr(comparison, name)]
        lines += ["", f"{title}: {len(found)}", *(f"  {where(r)}  {item}" for r, item in found)]

    def times(r: RepoResult) -> str:
        return " -> ".join(", ".join(map(str, r.runs[side]["cpu_seconds"])) for side in ("base", "head"))

    lines += ["", "scan CPU seconds, base -> head:"]
    lines += (f"  {where(r)}  {times(r)}" for r, _ in scanned)
    if failed:
        lines += ["", "could not scan:", *(f"  {r.entry.name}: {r.error}" for r in failed)]

    payload = {
        "base": {"spec": sides[0].spec, "sha": sides[0].sha},
        "head": {"spec": sides[1].spec, "sha": sides[1].sha},
        "seconds": round(seconds, 1),
        "repos": [
            {"source": r.entry.source, "name": r.entry.name, "commit": r.commit, "error": r.error, "runs": r.runs}
            | ({name: getattr(comparison, name) for _, name in SECTIONS} if comparison is not None else {})
            for r, comparison in [*scanned, *((r, None) for r in failed)]
        ],
    }
    crashed = sum(len(c.crashed) for _, c in scanned)
    judged = [(r, slower(r.runs["base"]["cpu_seconds"], r.runs["head"]["cpu_seconds"])) for r, _ in scanned]
    slow = [f"{where(r)} {times(r)}" for r, verdict in judged if verdict]
    unsettled = [where(r) for r, verdict in judged if verdict is None]
    changed = sum(len(c.lost) + len(c.unknown) + len(c.new) for _, c in scanned)
    unscanned = len(failed) if results else 1
    broke = [r.entry.name for r in failed if "base" in r.runs]
    found = [
        (3, broke, f"head could not scan what base scanned: {', '.join(broke)}"),
        (3, crashed, f"analysis newly failed: {crashed}"),
        (4, slow, f"slower: {'; '.join(slow)}"),
        (1, changed, f"{changed} lost, UNKNOWN or newly diagnosed"),
        (2, unscanned, f"{len(failed)} of {len(results)} repositories not scanned"),
        (2, unsettled, f"CPU time not settled, scan again on an idle machine: {', '.join(unsettled)}"),
    ]
    failures = [(code, said) for code, count, said in found if count]
    status = failures[0][0] if failures else 0
    lines += ["", *([f"FAIL: {said}" for _, said in failures] or ["verdict: ok"])]
    lines.append(
        f"gain: {sum(len(c.gained) for _, c in scanned)} rows gained, {sum(len(c.lost) for _, c in scanned)} lost, "
        f"{sum(len(c.known) for _, c in scanned)} methods became known, "
        f"in {sum(bool(c.gained or c.known) for _, c in scanned)} of {len(scanned)} repositories"
    )
    return payload, "\n".join(lines), status


def run_side(
    side: _Side, clone: Path, clients: list[dict[str, Any]] | None, default: str | None = None
) -> dict[str, Any]:
    """``default``: the config of a repository that has none, when ``[frontend] root = "."`` will not do."""
    # -I keeps the clone (the working directory) off sys.path.
    argv = [
        side.python,
        "-I",
        "-c",
        f"REAP = {REAP!r}\n{DRIVER}",
        clone,
        json.dumps(clients),
        *([default] if default else []),
    ]
    return json.loads(verdicts.run_command(argv, cwd=clone))


def _time_again(result: RepoResult, base: _Side, head: _Side, clone: Path) -> None:
    """The second time of each side, head's first, so that neither side always runs after the other."""
    clients = result.runs["base"]["clients"]
    try:
        for name, side in (("head", head), ("base", base)):
            result.runs[name]["cpu_seconds"].append(run_side(side, clone, clients)["cpu_seconds"])
    except verdicts.AuditError as exc:
        print(f"audit-routes: {result.entry.name} was not timed again: {exc}", file=sys.stderr)


def audit_repo(entry: object, sides: Sequence[_Side], work: Path) -> RepoResult:
    result = RepoResult(entry)
    try:
        clone, result.commit = verdicts.prepare_clone(entry, work / "repos")
        base, head = sides
        for name, side in (("base", base), ("head", head)):
            run = run_side(side, clone, result.runs["base"]["clients"] if name == "head" else None)
            result.runs[name] = run | {"cpu_seconds": [run["cpu_seconds"]]}
        _time_again(result, base, head, clone)
    except verdicts.AuditError as exc:
        result.error = str(exc)
    except Exception as exc:  # noqa: BLE001 -- one repository's failure is its result; the others still run
        result.error = "".join(traceback.format_exception(exc)).strip()
    return result


def main(argv: Sequence[str] | None = None) -> int:
    try:
        return _audit(argv)
    except Exception:  # noqa: BLE001 -- exit 2, not the 1 an uncaught exception gives
        traceback.print_exc()
        return 2


def _audit(argv: Sequence[str] | None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--base", required=True, help="a stack-intel checkout directory, or a revision of this one")
    parser.add_argument("--head", required=True, help="a stack-intel checkout directory, or a revision of this one")
    parser.add_argument("--corpus", required=True, type=Path, help="one repository (URL or path) and commit per line")
    parser.add_argument(
        "--work", type=Path, default=verdicts.DEFAULT_WORK, help=f"clones (default: {verdicts.DEFAULT_WORK})"
    )
    parser.add_argument("--jobs", type=int, default=1, help="repositories scanned at once (default: 1)")
    parser.add_argument("--json", type=Path, help="write the full comparison here")
    args = parser.parse_args(argv)

    started = time.monotonic()
    work = args.work.expanduser().resolve()
    try:
        entries = verdicts.parse_corpus(args.corpus.read_text(), str(args.corpus))
    except (OSError, verdicts.AuditError) as exc:
        print(f"audit-routes: {exc}", file=sys.stderr)
        return 2
    for sub in ("repos", "revisions"):
        (work / sub).mkdir(parents=True, exist_ok=True)

    made: dict[str, Any] = {}
    try:
        try:
            sides = [
                verdicts.prepare_side(label, spec, work / "revisions", made)
                for label, spec in (("base", args.base), ("head", args.head))
            ]
        except verdicts.AuditError as exc:
            print(f"audit-routes: {exc}", file=sys.stderr)
            return 2

        def audit(entry: object) -> RepoResult:
            return audit_repo(entry, sides, work)

        with ThreadPoolExecutor(max_workers=max(1, args.jobs)) as pool:
            results = list(pool.map(audit, entries))
    finally:
        for side in made.values():
            if not verdicts.command_succeeds(
                ["git", "-C", verdicts.SCRIPT_REPO, "worktree", "remove", "--force", side.checkout]
            ):
                print(f"audit-routes: could not remove the worktree {side.checkout}", file=sys.stderr)

    payload, text, status = report(results, sides, time.monotonic() - started)
    print(text)
    if args.json is not None:
        args.json.write_text(json.dumps(payload, indent=1) + "\n")
    return status


if __name__ == "__main__":
    sys.exit(main())
