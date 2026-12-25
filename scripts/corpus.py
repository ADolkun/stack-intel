"""Compare what this checkout reads in pinned public repositories with the text committed for each.

``corpus.toml`` of the corpus directory lists the repositories, each pinned to a commit. For each one the frontend is
scanned and ``doc-check`` run, and the route rows, the route diagnostics, the wrappers ``init`` would propose, the docs
findings and the reference counts must be the lines of ``<name>.txt`` beside it. ``--update`` rewrites those files, so a
change that moves a result commits the new lines. Run it with the interpreter of the stack-intel under test:
``uv run --locked``.

Exit status: 1 when a result differs, 2 when a repository could not be judged: the analysis crashed, a file could not be
analysed or parsed, the git history could not be read, or the commit could not be fetched. ``--update`` writes nothing
for such a repository.
"""

from __future__ import annotations

import argparse
import difflib
import importlib.util
import json
import os
import sys
import tempfile
import tomllib
import traceback
from collections.abc import Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from types import ModuleType

ROOT = Path(__file__).resolve().parent.parent
LIST = "corpus.toml"
# What can move a result: the analysis, the versions it runs with, the corpus and the scripts that judge it.
JUDGED = (
    "src/stack_intel/",
    "uv.lock",
    "tests/corpus/",
    "scripts/corpus.py",
    "scripts/audit-",
    ".github/workflows/ci.yml",
)
# The analysis answers an exception on one file with either of these, so neither is a result to commit.
BROKEN_KINDS = ("analysis_failed", "parse_failed")
# A history that was not read changes verdicts with the machine's load, not with the code.
BROKEN_LIMITATIONS = ("history_timeout", "history_unreadable")


def _load_routes() -> ModuleType:
    spec = importlib.util.spec_from_file_location("corpus_audit_routes", ROOT / "scripts" / "audit-routes.py")
    assert spec is not None  # noqa: S101 -- tells the type checker what the lookup above guarantees
    assert spec.loader is not None  # noqa: S101 -- the same
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


routes = _load_routes()
# The copy `routes` loaded, so that one `except` catches what either raises.
verdicts = routes.verdicts


class CorpusError(Exception):
    pass


@dataclass(frozen=True)
class Repository:
    name: str
    url: str
    commit: str
    why: str
    root: str = "."
    tsconfig: str = ""

    def config(self) -> str:
        """The ``[frontend]`` table of a repository that commits none of its own."""
        named = f"tsconfig = {json.dumps(self.tsconfig)}\n" if self.tsconfig else ""
        return f"[frontend]\nroot = {json.dumps(self.root)}\n{named}"


def repositories(corpus: Path) -> list[Repository]:
    try:
        tables = tomllib.loads((corpus / LIST).read_text(encoding="utf-8"))["repository"]
        found = [Repository(**table) for table in tables]
    except (OSError, KeyError, TypeError, tomllib.TOMLDecodeError) as exc:
        raise CorpusError(f"{corpus / LIST}: {exc!r}") from exc
    if not found:
        raise CorpusError(f"{corpus / LIST} names no repository")
    return found


def clone_at(repository: Repository, work: Path) -> Path:
    """The pinned commit with its whole history, which the docs check reads, and nothing newer."""
    clone = work / "repos" / f"{repository.name}-{repository.commit[:12]}"
    has = ["git", "-C", clone, "cat-file", "-e", f"{repository.commit}^{{commit}}"]
    if not (clone / ".git").is_dir():
        verdicts.run_command(["git", "init", "--quiet", clone])
        verdicts.run_git(clone, "remote", "add", "origin", repository.url)
    if not verdicts.command_succeeds(has):
        verdicts.run_git(clone, "fetch", "--quiet", "--no-tags", "origin", repository.commit)
    verdicts.run_git(
        clone, "-c", "advice.detachedHead=false", "switch", "--quiet", "--force", "--detach", repository.commit
    )
    # A file left in a cached clone would be read as the repository's.
    verdicts.run_git(clone, "clean", "--quiet", "-ffdx")
    return clone


def _line(*parts: object) -> str:
    return " ".join(str(part) for part in parts if part != "").replace("\n", " ").replace("\r", " ")


def _place(file: str | None, line: int | None) -> str:
    return f"{file}:{line or 0}" if file else ""


def _diagnostic(file: str | None, line: int | None, kind: str, message: str) -> str:
    place = _place(file, line)
    return _line(place, kind, " ".join(message.removeprefix(f"{place}: ").split()))


def _docs_diagnostic(found: dict[str, Any]) -> str:
    return _diagnostic(found.get("file"), found.get("line"), found.get("kind", ""), found.get("message", ""))


def failures(scan: dict[str, Any], docs: dict[str, Any]) -> list[str]:
    """What in the two runs is the analysis breaking rather than reading the repository."""
    found = [_diagnostic(*item) for item in scan["diagnostics"] if item[2] in BROKEN_KINDS]
    if docs["check"] is None:
        found.append(f"doc-check exited {docs['exit']}: {docs['stderr'].strip()}")
    else:
        found += [_docs_diagnostic(d) for d in docs["check"].get("diagnostics", []) if d.get("kind") in BROKEN_KINDS]
        limitations = docs["check"].get("analysis_limitations", [])
        found += [_docs_diagnostic(d) for d in limitations if d.get("kind") in BROKEN_LIMITATIONS]
    if "Traceback (most recent call last)" in docs["stderr"]:
        found.append(docs["stderr"].strip())
    return found


def text_of(repository: Repository, scan: dict[str, Any], docs: dict[str, Any]) -> str:
    check = docs["check"]
    sections = {
        "route rows": [
            _line(_place(file, line), method, url, f"({client})") for file, line, client, method, url in scan["rows"]
        ],
        "route diagnostics": [_diagnostic(*found) for found in scan["diagnostics"]],
        "proposed wrappers": list(scan["wrappers"]),
        # Without the advice: its history search stops after a time, so it can differ between machines.
        "docs findings": [
            _line(_place(f["file"], f["line"]), f["kind"], f["status"], f["text"], f["message"])
            for f in check["findings"]
        ],
        "docs diagnostics": [_docs_diagnostic(d) for d in check.get("diagnostics", [])],
        # A reader that stops reading moves no finding: its references turn `not_checked` or are not found at all.
        "docs references": [
            _line(kind, status, count)
            for kind, statuses in check.get("reference_counts", {}).items()
            for status, count in statuses.items()
        ]
        + [_line("agent files", name, count) for name, count in check.get("agent_files", {}).items()]
        + [_line(name, check[name]) for name in ("doc_count", "rule_docs", "home_outside")],
    }
    lines = [f"# {repository.url} at {repository.commit}"]
    for title, items in sections.items():
        lines += ["", f"[{title}: {len(items)}]", *sorted(items)]
    return "\n".join(lines) + "\n"


def read(repository: Repository, work: Path, default_config: Path) -> str:
    """The repository's results as text. Raises ``CorpusError`` or ``verdicts.AuditError``."""
    clone = clone_at(repository, work)
    before = verdicts.worktree_state(clone)
    side = verdicts.Side("this", ".", ROOT, sys.executable)
    scan = routes.run_side(side, clone, None, repository.config())
    config = None if (clone / verdicts.CONFIG_REL).is_file() else default_config
    with tempfile.TemporaryDirectory(dir=work) as cache:
        docs = verdicts.run_side(side, clone, config, Path(cache))
    if broken := failures(scan, docs):
        raise CorpusError("the analysis failed:\n" + "\n".join(broken))
    if changed := verdicts.changed_paths(before, verdicts.worktree_state(clone)):
        raise CorpusError(f"the analysis changed files of the clone: {', '.join(changed[:10])}")
    text = text_of(repository, scan, docs)
    return text.replace(str(clone.resolve()), "<repository>").replace(str(clone), "<repository>")


def judged_changes(base: str, checkout: Path) -> list[str]:
    """The paths changed since ``checkout`` left ``base``, committed or not, that can move a result."""
    top = Path(verdicts.run_git(checkout, "rev-parse", "--show-toplevel"))
    start = verdicts.run_git(top, "merge-base", base, "HEAD")
    changed = verdicts.run_git(top, "diff", "--name-only", "--no-renames", "-z", start)
    new = verdicts.run_git(top, "ls-files", "--others", "--exclude-standard", "-z")
    return [path for path in (changed + "\0" + new).split("\0") if path.startswith(JUDGED)]


def main(argv: Sequence[str] | None = None) -> int:
    try:
        return _run(argv)
    except (CorpusError, verdicts.AuditError) as exc:
        print(f"corpus: {exc}", file=sys.stderr)
        return 2
    except Exception:  # noqa: BLE001 -- exit 2, not the 1 an uncaught exception gives
        traceback.print_exc()
        return 2


def _run(argv: Sequence[str] | None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--update", action="store_true", help="rewrite the committed text")
    parser.add_argument("--base", help="judge nothing when nothing since this revision can move a result")
    parser.add_argument("--corpus", type=Path, default=ROOT / "tests" / "corpus", help="the corpus directory")
    parser.add_argument("--work", type=Path, default=Path.home() / ".cache" / "stack-intel-corpus", help="the clones")
    parser.add_argument("--jobs", type=int, default=min(4, os.cpu_count() or 1), help="repositories read at once")
    args = parser.parse_args(argv)

    if args.base is not None and not judged_changes(args.base, Path.cwd()):
        print(f"corpus: nothing to judge, no change since {args.base} to what the analysis reads or decides")
        return 0
    # The user's git settings would change what the analysis reads of a clone. git reads its default ignore and
    # attributes files even without a config file, so both are named.
    os.environ.update(
        GIT_CONFIG_NOSYSTEM="1",
        GIT_CONFIG_GLOBAL=os.devnull,
        GIT_CONFIG_COUNT="2",
        GIT_CONFIG_KEY_0="core.excludesFile",
        GIT_CONFIG_VALUE_0=os.devnull,
        GIT_CONFIG_KEY_1="core.attributesFile",
        GIT_CONFIG_VALUE_1=os.devnull,
    )
    listed = repositories(args.corpus)
    work = args.work.expanduser().resolve()
    (work / "repos").mkdir(parents=True, exist_ok=True)
    default_config = work / "default-config.toml"
    default_config.write_text(verdicts.DEFAULT_CONFIG, encoding="utf-8")

    def attempt(repository: Repository) -> tuple[str | None, str]:
        try:
            return read(repository, work, default_config), ""
        except (CorpusError, verdicts.AuditError) as exc:
            return None, str(exc)
        except Exception as exc:  # noqa: BLE001 -- one repository's failure is its result; the others still run
            return None, "".join(traceback.format_exception(exc)).strip()

    with ThreadPoolExecutor(max_workers=max(1, args.jobs)) as pool:
        results = list(pool.map(attempt, listed))

    differing: list[str] = []
    broken: list[str] = []
    for repository, (text, error) in zip(listed, results, strict=True):
        expected = args.corpus / f"{repository.name}.txt"
        if text is None:
            broken.append(repository.name)
            print(f"\n{repository.name}: could not be judged\n{error}")
            continue
        committed = expected.read_text(encoding="utf-8") if expected.is_file() else ""
        if text == committed:
            continue
        differing.append(repository.name)
        if args.update:
            expected.write_text(text, encoding="utf-8")
        else:
            print(f"\n{repository.name}: differs from {expected.name}")
            sys.stdout.writelines(
                difflib.unified_diff(
                    committed.splitlines(keepends=True),
                    text.splitlines(keepends=True),
                    f"{expected.name} (committed)",
                    f"{expected.name} (read now)",
                    n=0,
                )
            )
    stale = sorted({path.stem for path in args.corpus.glob("*.txt")} - {repository.name for repository in listed})
    if args.update:
        for name in stale:
            (args.corpus / f"{name}.txt").unlink()
        print(f"\ncorpus: rewrote {len(differing)} of {len(listed)} files")
    else:
        if stale:
            print(f"\ntext with no repository in {LIST}: {', '.join(stale)}")
            differing += stale
        print(f"\ncorpus: {len(listed) - len(broken)} of {len(listed)} repositories read, {len(differing)} differ")
        if differing:
            print("corpus: if each line above is meant, run `uv run --locked python scripts/corpus.py --update`")
    if broken:
        return 2
    return 1 if differing and not args.update else 0


if __name__ == "__main__":
    sys.exit(main())
