# /// script
# requires-python = ">=3.14"
# dependencies = []
# ///
"""Compare the docs check's verdict on every reference between two stack-intel revisions.

Runs ``doc-check --json`` with each revision over a corpus of repositories and
pairs each reference (doc, line, kind and text) with its status under both.
``doc-check --json`` reports only the findings and the status counts, so each
run also reads the per-reference statuses from the report the check was built
from (``AnalysisRuntime.get_doc_report``), in the same process. A finding that
is no reference's (an orphaned doc, an unused ignore entry, an agent-file
finding) is compared as a row of its own.

A repository whose head run is incomplete where base's was complete, or
exits higher than base's, also counts as a change toward a finding: an
incomplete report can hide findings.

Exit status: 1 when a verdict or a run moved toward a finding, 2 when a
repository could not be checked or the audit itself failed, 0 otherwise.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
import time
import traceback
from collections import Counter
from collections.abc import Iterable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

SCRIPT_REPO = Path(__file__).resolve().parent.parent
DEFAULT_WORK = Path.home() / ".cache" / "stack-intel-audit"
CONFIG_REL = ".stack-intel/config.toml"
ABSENT = "absent"
NOT_CHECKED = "not_checked"

# The broadest scope for a repository without a config; the agent files are always checked besides.
DEFAULT_CONFIG = """\
[docs]
scope = ["README.md", "docs/**/*.md"]
"""

# Runs inside a revision's environment: doc-check itself, then every reference of the report it was built from.
DRIVER = """\
import io, json, sys
from pathlib import Path
from stack_intel import doc_check, repo_files
from stack_intel.analysis_runtime import AnalysisRuntime
from stack_intel.config import ConfigFile, NotConfigured

repo, config = Path(sys.argv[1]), sys.argv[2]
runtime = AnalysisRuntime(repo, ConfigFile.locate(repo, Path(config) if config else None), [])
out, err = io.StringIO(), io.StringIO()
code = doc_check.check(runtime, out, err, as_json=True)
result = {"exit": code, "stderr": err.getvalue()[-4000:], "check": None, "references": []}
if out.getvalue():
    result["check"] = json.loads(out.getvalue())
    try:
        with repo_files.one_listing():
            report = runtime.get_doc_report().report
        result["references"] = [
            [r.doc, r.line, r.kind, r.text, r.status, r.broken] for r in report.references()
        ]
    except NotConfigured:
        pass
json.dump(result, sys.stdout)
"""


class AuditError(Exception):
    pass


@dataclass(frozen=True)
class CorpusEntry:
    source: str
    commit: str | None
    name: str


@dataclass(frozen=True)
class Verdict:
    status: str
    finding: bool


ABSENT_VERDICT = Verdict(ABSENT, finding=False)

# doc, line, kind, text, and the occurrence among rows sharing those four.
Key = tuple[str, int, str, str, int]


@dataclass
class Side:
    label: str
    spec: str
    checkout: Path
    python: str = ""
    sha: str | None = None
    worktree: bool = False


@dataclass
class RepoResult:
    entry: CorpusEntry
    commit: str = ""
    error: str | None = None
    runs: dict[str, dict[str, Any]] = field(default_factory=dict)
    verdicts: dict[str, dict[Key, Verdict]] = field(default_factory=dict)


_COMMENT_RE = re.compile(r"(?:^|\s)#.*$")


def parse_corpus_line(line: str) -> tuple[str, str | None] | None:
    """``(source, commit or None)``, or None for a blank or comment line. Raises ``ValueError``."""
    fields = _COMMENT_RE.sub("", line).split()
    if not fields:
        return None
    if len(fields) > 2:
        raise ValueError(f"expected a repository and an optional commit, got {len(fields)} fields")
    return fields[0], fields[1] if len(fields) == 2 else None


def entry_name(source: str) -> str:
    """A directory name for ``source``: its last two path components, so ``owner-repo`` for a GitHub URL."""
    path = re.sub(r"^[a-z][a-z0-9+.-]*://[^/]*/|^[^/@:]+@[^:]+:", "", source.rstrip("/"))
    parts = [p.removesuffix(".git") for p in path.split("/") if p and p not in (".", "..")]
    name = re.sub(r"[^A-Za-z0-9._-]+", "_", "-".join(parts[-2:])).strip("._-")
    return name or hashlib.sha256(source.encode()).hexdigest()[:12]


def parse_corpus(text: str, origin: str = "corpus") -> list[CorpusEntry]:
    entries: list[CorpusEntry] = []
    seen: dict[str, str] = {}
    for number, line in enumerate(text.splitlines(), 1):
        try:
            parsed = parse_corpus_line(line)
        except ValueError as exc:
            raise AuditError(f"{origin}:{number}: {exc}") from exc
        if parsed is None:
            continue
        source, commit = parsed
        name = entry_name(source)
        if name in seen:
            raise AuditError(f"{origin}:{number}: {source} and {seen[name]} share the clone directory {name}")
        seen[name] = source
        entries.append(CorpusEntry(source, commit, name))
    return entries


def verdict_mismatch(references: Iterable[Sequence[Any]], findings: Iterable[Mapping[str, Any]]) -> str | None:
    """Why the report's broken references and doc-check's findings of the same run disagree, or None.

    Every broken reference is a finding, and every finding of a kind the references have is a broken
    reference; the findings of other kinds (an orphaned doc, an unused ignore entry, an agent file) are
    no reference's.
    """
    references = list(references)
    kinds = {ref[2] for ref in references}
    broken = Counter((doc, line, kind, text) for doc, line, kind, text, _, is_broken in references if is_broken)
    found = Counter((f["file"], f["line"], f["kind"], f["text"]) for f in findings if f["kind"] in kinds)
    problems = [
        f"{sum(rows.values())} {what}, first {':'.join(map(str, min(rows)))}"
        for rows, what in (
            (broken - found, "broken references doc-check did not report"),
            (found - broken, "doc-check findings no broken reference accounts for"),
        )
        if rows
    ]
    return "; ".join(problems) or None


def verdict_rows(references: Iterable[Sequence[Any]], findings: Iterable[Mapping[str, Any]]) -> dict[Key, Verdict]:
    """Every reference's verdict, plus each finding no failing reference accounts for.

    ``references``: ``[doc, line, kind, text, status, broken]``; ``findings``: doc-check's JSON findings.
    """
    rows: list[tuple[str, int, str, str, Verdict]] = []
    failing: Counter[tuple[str, int, str, str]] = Counter()
    for doc, line, kind, text, status, broken in references:
        rows.append((doc, line, kind, text, Verdict(status, bool(broken))))
        if broken:
            failing[doc, line, kind, text] += 1
    for f in findings:
        key = (f["file"], f["line"], f["kind"], f["text"])
        if failing[key]:
            failing[key] -= 1
        else:
            rows.append((*key, Verdict(f["status"], finding=True)))
    keyed: dict[Key, Verdict] = {}
    occurrences: Counter[tuple[str, int, str, str]] = Counter()
    for doc, line, kind, text, verdict in sorted(rows, key=lambda r: (*r[:4], r[4].status)):
        n = occurrences[doc, line, kind, text]
        occurrences[doc, line, kind, text] += 1
        keyed[doc, line, kind, text, n] = verdict
    return keyed


@dataclass(frozen=True)
class Change:
    key: Key
    base: Verdict
    head: Verdict

    @property
    def toward_finding(self) -> bool:
        return self.head.finding and not self.base.finding

    @property
    def became_not_checked(self) -> bool:
        return self.head.status == NOT_CHECKED and self.base.status not in (NOT_CHECKED, ABSENT)


def compare(base: Mapping[Key, Verdict], head: Mapping[Key, Verdict]) -> list[Change]:
    """The rows whose verdict differs, a row only one side has included (its other side ``absent``)."""
    changes = []
    for key in sorted(base.keys() | head.keys()):
        before, after = base.get(key, ABSENT_VERDICT), head.get(key, ABSENT_VERDICT)
        if before != after:
            changes.append(Change(key, before, after))
    return changes


def transitions(changes: Iterable[Change]) -> Counter[tuple[str, str]]:
    return Counter((c.base.status, c.head.status) for c in changes)


def _clean_env(**extra: str) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if k not in ("VIRTUAL_ENV", "UV_PROJECT_ENVIRONMENT")}
    return {**env, **extra}


def run_command(argv: Sequence[str | Path], *, cwd: Path | None = None, env: Mapping[str, str] | None = None) -> str:
    proc = subprocess.run(
        [str(a) for a in argv], cwd=cwd, env=env or _clean_env(), capture_output=True, text=True, check=False
    )
    if proc.returncode != 0:
        command = " ".join(str(a) for a in argv)
        raise AuditError(f"{command} exited {proc.returncode}: {proc.stderr.strip()[-2000:]}")
    return proc.stdout


def run_git(repo: Path, *args: str) -> str:
    return run_command(["git", "-C", repo, *args]).strip()


def prepare_side(label: str, spec: str, revisions_dir: Path, made: dict[str, Side]) -> Side:
    """A checkout of ``spec`` (a directory, or a revision of this checkout) with its interpreter."""
    if Path(spec).expanduser().is_dir():
        side = Side(label, spec, Path(spec).expanduser().resolve())
    else:
        sha = run_git(SCRIPT_REPO, "rev-parse", "--verify", f"{spec}^{{commit}}")
        if sha in made:
            reused = made[sha]
            return Side(label, spec, reused.checkout, reused.python, sha)
        path = Path(tempfile.mkdtemp(prefix=f"{label}-", dir=revisions_dir))
        run_git(SCRIPT_REPO, "worktree", "add", "--detach", str(path), sha)
        side = Side(label, spec, path, sha=sha, worktree=True)
        made[sha] = side
        run_command(["uv", "sync", "--frozen", "--project", path])
    out = run_command(
        ["uv", "run", "--frozen", "--project", side.checkout, "python", "-c", "import sys; print(sys.executable)"]
    )
    side.python = out.strip()
    if side.sha is None:
        side.sha = run_git(side.checkout, "rev-parse", "HEAD")
    return side


def prepare_clone(entry: CorpusEntry, repos_dir: Path) -> tuple[Path, str]:
    """The clone at the pinned commit, or at the default branch's head; returns it and the commit."""
    clone = repos_dir / entry.name
    if not (clone / ".git").exists():
        run_command(["git", "clone", "--quiet", "--filter=blob:none", "--no-checkout", entry.source, clone])
    elif entry.commit is None or not command_succeeds(
        ["git", "-C", clone, "cat-file", "-e", f"{entry.commit}^{{commit}}"]
    ):
        run_git(clone, "fetch", "--quiet", "--filter=blob:none", "origin")
        if entry.commit is None:
            run_git(clone, "remote", "set-head", "origin", "--auto")
    target = entry.commit or "origin/HEAD"
    commit = run_git(clone, "rev-parse", "--verify", f"{target}^{{commit}}")
    run_git(clone, "-c", "advice.detachedHead=false", "switch", "--quiet", "--detach", commit)
    return clone, commit


def worktree_state(clone: Path) -> dict[str, str]:
    """A digest of each path ``git status`` lists, tracked or not, ignored included. A checkout can differ from
    its commit before any run (paths that differ only by case, on a case-insensitive file system), so a run is
    judged by what it changes in this state, not by whether the tree is clean.
    """
    out = subprocess.run(
        ["git", "-C", str(clone), "status", "--porcelain=v1", "-z", "--untracked-files=all", "--ignored=traditional"],
        capture_output=True,
        check=True,
    ).stdout
    entries = iter(out.split(b"\0"))
    state: dict[str, str] = {}
    for entry in entries:
        if not entry:
            continue
        if entry[:1] in (b"R", b"C"):
            next(entries)
        rel = os.fsdecode(entry[3:])
        path = clone / rel
        if path.is_symlink():
            state[rel] = "link " + os.readlink(path)  # noqa: PTH115 -- `Path` would tidy the link's text
        elif path.is_file():
            state[rel] = hashlib.sha256(path.read_bytes()).hexdigest()
        else:
            state[rel] = "absent"
    return state


def changed_paths(before: Mapping[str, str], after: Mapping[str, str]) -> list[str]:
    return sorted(rel for rel in before.keys() | after.keys() if before.get(rel, "clean") != after.get(rel, "clean"))


def command_succeeds(argv: Sequence[str | Path]) -> bool:
    return subprocess.run([str(a) for a in argv], capture_output=True, check=False).returncode == 0


def run_side(side: Side, clone: Path, config: Path | None, cache: Path) -> dict[str, Any]:
    env = _clean_env(STACK_INTEL_CACHE_DIR=str(cache))
    started = time.monotonic()
    # -I keeps the clone (the working directory) off sys.path.
    out = run_command([side.python, "-I", "-c", DRIVER, clone, config or ""], cwd=clone, env=env)
    result = json.loads(out)
    result["seconds"] = round(time.monotonic() - started, 1)
    return result


def audit_repo(entry: CorpusEntry, sides: Sequence[Side], work: Path, default_config: Path) -> RepoResult:
    result = RepoResult(entry)
    try:
        clone, result.commit = prepare_clone(entry, work / "repos")
        before = worktree_state(clone)
        config = None if (clone / CONFIG_REL).is_file() else default_config
        for side in sides:
            run = run_side(side, clone, config, work / "cache" / side.label)
            check = run["check"]
            if check is None:
                raise AuditError(f"{side.label}: doc-check exited {run['exit']}: {run['stderr'].strip()}")
            if mismatch := verdict_mismatch(run["references"], check["findings"]):
                raise AuditError(f"{side.label}: the report and doc-check disagree: {mismatch}")
            result.runs[side.label] = {
                "exit": run["exit"],
                "complete": check["complete"],
                "diagnostics": check.get("diagnostics", []),
                "reference_counts": check.get("reference_counts", {}),
                "stderr": run["stderr"],
                "seconds": run["seconds"],
            }
            result.verdicts[side.label] = verdict_rows(run["references"], check["findings"])
        if changed := changed_paths(before, worktree_state(clone)):
            raise AuditError(f"the check changed files of the clone: {', '.join(changed[:10])}")
    except AuditError as exc:
        result.error = str(exc)
    except Exception as exc:  # noqa: BLE001 -- one repository's failure is its result; the others still run
        result.error = "".join(traceback.format_exception(exc)).strip()
    return result


def run_regressed(runs: Mapping[str, Mapping[str, Any]]) -> bool:
    base, head = runs["base"], runs["head"]
    return (base["complete"] and not head["complete"]) or head["exit"] > base["exit"]


def _diagnostic_text(diagnostic: Mapping[str, Any]) -> str:
    where = f"{diagnostic['file']}:{diagnostic['line']}: " if diagnostic.get("file") else ""
    return f"{where}{diagnostic.get('message', diagnostic.get('kind', ''))}"


def _share(part: int, whole: int) -> str:
    return f"{100 * part / whole:.1f}%" if whole else "n/a"


def _key_text(key: Key) -> str:
    doc, line, kind, text, _ = key
    return f"{doc}:{line}  {kind}  {text}"


def report(results: Sequence[RepoResult], sides: Sequence[Side], seconds: float) -> tuple[dict[str, Any], str, int]:
    """(the JSON comparison, the text report, the exit status)."""
    all_changes: list[tuple[RepoResult, Change]] = []
    references = 0
    head_kinds: Counter[str] = Counter()
    for r in results:
        if r.error is None:
            references += len(r.verdicts["head"])
            all_changes.extend((r, c) for c in compare(r.verdicts["base"], r.verdicts["head"]))
            for kind, by_status in r.runs["head"]["reference_counts"].items():
                head_kinds[kind] += sum(by_status.values())
    counts = transitions(c for _, c in all_changes)
    toward = [(r, c) for r, c in all_changes if c.toward_finding]
    regressed = [r for r in results if r.error is None and run_regressed(r.runs)]
    exposed_kinds = sorted({c.key[2] for _, c in all_changes if c.became_not_checked})
    exposed = sum(1 for _, c in all_changes if c.became_not_checked)
    exposed_of = sum(head_kinds[k] for k in exposed_kinds)
    incomplete = [
        (r, label, run) for r in results for label, run in r.runs.items() if r.error is None and not run["complete"]
    ]
    failed = [r for r in results if r.error is not None]

    lines = [
        f"base {sides[0].spec} ({sides[0].sha}), head {sides[1].spec} ({sides[1].sha})",
        (
            f"{len(results) - len(failed)} of {len(results)} repositories checked, {references} references "
            f"(head), {len(all_changes)} changed verdicts, {seconds:.0f}s"
        ),
        "",
        "transitions:",
        *(f"  {a} -> {b}: {n}" for (a, b), n in sorted(counts.items(), key=lambda i: (-i[1], i[0]))),
        *([] if counts else ["  none"]),
        "",
        "references (head):",
        *(f"  {kind}: {n}" for kind, n in sorted(head_kinds.items())),
        *([] if head_kinds else ["  none"]),
        "",
        f"toward a finding: {len(toward) + len(regressed)}",
        *(
            f"  {r.entry.name}@{r.commit[:12]}  {_key_text(c.key)}  {c.base.status} -> {c.head.status}"
            for r, c in toward
        ),
    ]
    for r in regressed:
        base, head = r.runs["base"], r.runs["head"]
        lines.append(
            f"  {r.entry.name}@{r.commit[:12]}  doc-check exited {base['exit']} -> {head['exit']}"
            f"{'' if head['complete'] else ', head incomplete'}"
        )
        lines += [f"    {_diagnostic_text(d)}" for d in head["diagnostics"]]
    lines.append(
        f"became not_checked: {exposed}"
        + (
            f", {_share(exposed, exposed_of)} of the {exposed_of} {' and '.join(exposed_kinds)} references (head)"
            if exposed
            else ""
        )
    )
    if incomplete:
        lines += ["", "incomplete runs:"]
        for r, label, run in incomplete:
            lines.append(f"  {r.entry.name}@{r.commit[:12]} {label}: doc-check exited {run['exit']}")
            lines += [f"    {_diagnostic_text(d)}" for d in run["diagnostics"]]
    if failed:
        lines += ["", "could not check:", *(f"  {r.entry.name}: {r.error}" for r in failed)]

    payload = {
        "base": {"spec": sides[0].spec, "sha": sides[0].sha},
        "head": {"spec": sides[1].spec, "sha": sides[1].sha},
        "seconds": round(seconds, 1),
        "reference_count": references,
        "transitions": [{"from": a, "to": b, "count": n} for (a, b), n in sorted(counts.items())],
        "reference_counts": dict(sorted(head_kinds.items())),
        "became_not_checked": exposed,
        "became_not_checked_of": {"kinds": exposed_kinds, "references": exposed_of},
        "toward_finding": len(toward),
        "runs_toward_finding": [r.entry.name for r in regressed],
        "incomplete_runs": [
            {"name": r.entry.name, "side": label, "exit": run["exit"], "diagnostics": run["diagnostics"]}
            for r, label, run in incomplete
        ],
        "repos": [
            {
                "source": r.entry.source,
                "name": r.entry.name,
                "commit": r.commit,
                "error": r.error,
                "runs": r.runs,
                "changes": [
                    {
                        "doc": c.key[0],
                        "line": c.key[1],
                        "kind": c.key[2],
                        "text": c.key[3],
                        "base": c.base.status,
                        "head": c.head.status,
                        "toward_finding": c.toward_finding,
                    }
                    for rr, c in all_changes
                    if rr is r
                ],
            }
            for r in results
        ],
    }
    status = 1 if toward or regressed else 2 if failed else 0
    return payload, "\n".join(lines), status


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
    parser.add_argument("--work", type=Path, default=DEFAULT_WORK, help=f"clones and caches (default: {DEFAULT_WORK})")
    parser.add_argument("--jobs", type=int, default=4, help="repositories checked at once (default: 4)")
    parser.add_argument("--json", type=Path, help="write the full comparison here")
    args = parser.parse_args(argv)

    started = time.monotonic()
    work = args.work.expanduser().resolve()
    try:
        entries = parse_corpus(args.corpus.read_text(), str(args.corpus))
    except (OSError, AuditError) as exc:
        print(f"audit-verdicts: {exc}", file=sys.stderr)
        return 2
    for sub in ("repos", "revisions", "cache/base", "cache/head"):
        (work / sub).mkdir(parents=True, exist_ok=True)
    default_config = work / "default-config.toml"
    default_config.write_text(DEFAULT_CONFIG)

    made: dict[str, Side] = {}
    try:
        try:
            sides = [
                prepare_side(label, spec, work / "revisions", made)
                for label, spec in (("base", args.base), ("head", args.head))
            ]
        except AuditError as exc:
            print(f"audit-verdicts: {exc}", file=sys.stderr)
            return 2

        def audit(entry: CorpusEntry) -> RepoResult:
            return audit_repo(entry, sides, work, default_config)

        with ThreadPoolExecutor(max_workers=max(1, args.jobs)) as pool:
            results = list(pool.map(audit, entries))
    finally:
        for side in made.values():
            if not command_succeeds(["git", "-C", SCRIPT_REPO, "worktree", "remove", "--force", side.checkout]):
                print(f"audit-verdicts: could not remove the worktree {side.checkout}", file=sys.stderr)

    payload, text, status = report(results, sides, time.monotonic() - started)
    print(text)
    if args.json is not None:
        args.json.write_text(json.dumps(payload, indent=1) + "\n")
    return status


if __name__ == "__main__":
    sys.exit(main())
