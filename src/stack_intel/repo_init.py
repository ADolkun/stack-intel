"""``stack-intel init``: set a repository up from what it proves about itself.

It detects the config (``repo_shape``), plans the config file and the pieces
(``repo_wiring``), prints the plan, writes it, and ends with the first check.
A table or piece that is not proven is left out and said so; nothing unproven
is written. An existing config is kept as it is.

- On a terminal, without ``--yes``: a numbered question for each ambiguity
  ("none" is always a choice), then ``Proceed? [Y/n]``.
- ``--yes``: no question; every ambiguity is left out and printed.
- Not a terminal and no ``--yes``: the plan is printed, nothing is written, exit 2.
- ``--dry-run``: nothing is written in the repository; the first check runs
  against the proposed config from a temporary file outside it.

Exit codes: 0 set up, or nothing to do (findings are printed, not counted);
2 could not: not a git work tree, an invalid existing config, a pre-rename
``.code-intel/config.toml``, a target refused, or no terminal without ``--yes``.
"""

from __future__ import annotations

import argparse
import io
import os
import sys
import tempfile
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

from stack_intel import config_text, doc_sync, repo_shape, repo_wiring
from stack_intel.cli import Context, UsageError, resolve_repo_root, version_text
from stack_intel.config import CONFIG_REL, DEFAULT_LAUNCHER, Config, ConfigError, ConfigFile
from stack_intel.config_paths import missing_paths
from stack_intel.repo_files import RepoFiles, RepoFilesError, list_repo_files
from stack_intel.repo_shape import LeftOut, Proven, Row
from stack_intel.terminal import printable

NEEDS_CONFIG = False
PROG = "stack-intel init"
EXIT_OK = 0
EXIT_CANNOT = 2
FIRST_FINDINGS = 10
NOT_A_TERMINAL = f"{PROG}: not a terminal; pass --yes to write this, or --dry-run to preview"
_FIX = "run stack-intel init again"

type Stage = Literal["plan", "dry-run", "wrote"]
_FILE_HEADINGS: dict[Stage, tuple[str, str, str]] = {
    "plan": ("Plan", "create", "update"),
    "dry-run": ("Would write", "would create", "would update"),
    "wrote": ("Wrote", "created", "updated"),
}


class _Stop(Exception):
    """``init`` cannot go on; the message is printed on standard error and the exit code is 2."""


def add_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--yes", action="store_true", help="ask nothing; leave every ambiguity out and print it")
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="print the plan and the first findings and write nothing in the repository (with a [frontend], "
        "the first check installs TypeScript into ~/.cache/stack-intel, as any first doc-check does)",
    )
    parser.add_argument("--skip", default="", metavar="PIECE[,...]", help="pieces to leave out")
    parser.add_argument("--add", default="", metavar="PIECE[,...]", help="pieces to add on a later run")


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog=PROG, description="Set this repository up for stack-intel.")
    parser.add_argument("--repo-root", type=Path, help="repository to set up (default: the current git work tree)")
    add_arguments(parser)
    return run(parser.parse_args(argv), None)


def _interactive() -> bool:
    return sys.stdin.isatty() and sys.stdout.isatty()


def _say(line: str = "") -> None:
    print(printable(line))


def _pieces(value: str, known: Sequence[str]) -> set[str]:
    names = {name.strip() for name in value.split(",") if name.strip()}
    if unknown := sorted(names - set(known)):
        raise _Stop(f"unknown piece {unknown[0]!r} (pieces: {', '.join(known) or 'none'})")
    return names


@dataclass
class _Run:
    root: Path
    files: RepoFiles
    rows: tuple[Row[Any], ...]
    existing: Config | None
    chosen: dict[int, int] = field(default_factory=dict)
    skipped: list[tuple[str, str]] = field(default_factory=list)
    not_set_up: list[str] = field(default_factory=list)
    planned: list[repo_wiring.Piece] = field(default_factory=list)

    @property
    def base(self) -> Config:
        return repo_shape.empty_config((self.root / CONFIG_REL).resolve())

    def table(self, row: Row[Any], value: object) -> str:
        """``value`` as the TOML table it would be."""
        return config_text.render(row.place(self.base, value))

    def new_config_text(self) -> str:
        """The config file to create: the proposal, then each left-out reading as a comment.
        Empty when there is a config already or nothing is proven."""
        if self.existing is not None:
            return ""
        text = config_text.render(repo_shape.proposal(self.rows, self.base, self.chosen))
        if not text:
            return ""
        comments: list[str] = []
        for index, row in enumerate(self.rows):
            if isinstance(row.finding, LeftOut) and index not in self.chosen:
                comments.append(f"# {row.label}: {row.finding.reason}")
                for candidate in row.finding.candidates:
                    comments.extend(f"# {line}".rstrip() for line in self.table(row, candidate).splitlines())
        if comments:
            text += "\n# Left out, not proven. Uncomment a table when it is right.\n" + "\n".join(comments) + "\n"
        return text


def _resolve(repo_root: Path | None) -> tuple[Path, Config | None]:
    """The repository and its existing config, which must be valid."""
    try:
        root = resolve_repo_root(repo_root)
    except UsageError as exc:
        raise _Stop(str(exc)) from exc
    file = ConfigFile.locate(root)
    if not os.path.lexists(file.path) and not (file.old_path is not None and file.old_path.exists()):
        return root, None
    try:
        existing = file.parse(file.read_bytes())
    except ConfigError as exc:
        raise _Stop(f"{exc}; init keeps an existing config, so fix it first") from exc
    if missing := missing_paths(existing, root):
        key, path, problem = missing[0]
        raise _Stop(f'{existing.display}: {key} = "{path}" {problem}; fix the path in the config')
    return root, existing


def _print_rows(state: _Run) -> None:
    width = max((len(row.label) for row in state.rows), default=0) + 3
    sections: list[tuple[str, list[tuple[Row[Any], str]]]] = [
        ("Detected", [(r, r.detail) for r in state.rows if isinstance(r.finding, Proven)]),
        ("Left out (not proven)", [(r, r.finding.reason) for r in state.rows if isinstance(r.finding, LeftOut)]),
        ("Not found", [(r, "") for r in state.rows if not isinstance(r.finding, Proven | LeftOut) and r.notes]),
    ]
    for heading, rows in sections:
        if not rows:
            continue
        _say()
        _say(heading)
        for row, first in rows:
            lines = [first, *row.notes] if first else list(row.notes)
            for number, line in enumerate(lines):
                _say(f"  {row.label if number == 0 else '':<{width}}{line}")


def _new_tables(state: _Run, existing: Config) -> None:
    """Notes for the tables detection proves that the existing config lacks; the config is not changed."""
    _say()
    _say(f"Kept {existing.display}")
    for row in state.rows:
        if not isinstance(row.finding, Proven):
            continue
        added = sorted(set(row.place(existing, row.finding.value).tables) - set(existing.tables))
        if added:
            _say(f"  it has no {', '.join(f'[{t}]' for t in added)}; this was detected:")
            for line in state.table(row, row.finding.value).splitlines():
                _say(f"    {line}")


def _ask(question: str, options: Sequence[str]) -> int | None:
    """The index of the option picked; None for "none", and at the end of input."""
    _say()
    _say(question)
    for number, option in enumerate(options, 1):
        for index, line in enumerate(option.splitlines()):
            _say(f"  {f'{number}.' if index == 0 else '':<4}{line}")
    _say("  0.  none")
    while True:
        try:
            answer = input(f"Choose 0-{len(options)}: ").strip()
        except EOFError:
            return None
        if answer.isdecimal() and int(answer) <= len(options):
            return int(answer) - 1 if int(answer) else None
        _say(f"Answer a number from 0 to {len(options)}.")


def _confirm() -> bool:
    try:
        answer = input("Proceed? [Y/n] ").strip().lower()
    except EOFError:
        return False
    return answer in ("", "y", "yes")


def _questions(state: _Run) -> None:
    for index, row in enumerate(state.rows):
        finding = row.finding
        if isinstance(finding, LeftOut) and finding.candidates:
            options = [state.table(row, candidate) for candidate in finding.candidates]
            picked = _ask(f"{row.label}: {finding.reason}. Which one?", options)
            if picked is not None:
                state.chosen[index] = picked


def _plan(state: _Run, skip: set[str], add: set[str]) -> repo_wiring.Setup:
    """The config file and every piece this run sets up or brings up to date."""
    existing = state.existing
    config = existing or repo_shape.proposal(state.rows, state.base, state.chosen)
    first_run = existing is None or not repo_wiring.set_up_by_init(existing)
    setup = repo_wiring.Setup(state.root, state.files, config if config.tables else None, first_run)
    if text := state.new_config_text():
        setup.pending[CONFIG_REL] = repo_wiring.Change(CONFIG_REL, text)
    for piece in repo_wiring.PIECES:
        if (reason := piece.applies(setup)) is not None:
            state.skipped.append((piece.name, reason))
        elif piece.name in skip:
            state.skipped.append((piece.name, "--skip"))
        elif not first_run and piece.name not in add and not piece.present(setup):
            state.not_set_up.append(piece.name)
        else:
            state.planned.append(piece)
            for change in piece.plan(setup):
                setup.pending[change.rel] = change
    return setup


def _writes(setup: repo_wiring.Setup) -> list[doc_sync.Plan]:
    """The writes of the planned texts that differ from what the files hold."""
    plans = []
    for change in setup.pending.values():
        try:
            plan = doc_sync.plan_card(setup.root, change.rel, change.text, _FIX)
        except doc_sync.Refused as exc:
            raise _Stop(str(exc)) from exc
        if plan is not None:
            plans.append(plan)
    return plans


def _print_files(state: _Run, setup: repo_wiring.Setup, plans: Sequence[doc_sync.Plan], stage: Stage) -> None:
    heading, create, update = _FILE_HEADINGS[stage]
    if plans:
        _say()
        _say(heading)
        for plan in plans:
            what = setup.pending[plan.rel].what
            _say(f"  {create if plan.before is None else update:<14}{plan.rel}{f' ({what})' if what else ''}")
    if stage == "wrote":
        for piece in state.planned:
            for line in piece.finish(setup):
                _say(f"  {line}")


def _print_pieces(state: _Run) -> None:
    if state.skipped:
        _say()
        _say("Skipped")
        for name, reason in state.skipped:
            _say(f"  {name}: {reason}")
    if state.not_set_up:
        _say()
        _say("Not set up")
        for name in state.not_set_up:
            _say(f"  {name}: stack-intel init --add {name}")


def _first_check(root: Path, file: ConfigFile, launcher: str | None) -> int:
    """Run the docs check, print its summary and first findings, and return the number of findings.
    ``launcher``: how to run the whole check, None when it cannot be run yet (a dry run)."""
    from stack_intel import doc_check
    from stack_intel.analysis_runtime import AnalysisRuntime

    out, err = io.StringIO(), io.StringIO()
    code = doc_check.check(AnalysisRuntime(root, file, []), out, err)
    findings = out.getvalue().splitlines()
    notes = err.getvalue().splitlines()
    summary = next((line for line in reversed(notes) if line.startswith(f"{doc_check.PROG}: ")), "")
    _say()
    _say(f"First check: {summary.removeprefix(f'{doc_check.PROG}: ') or 'it did not run'}")
    for line in findings[:FIRST_FINDINGS]:
        _say(f"  {line}")
    if len(findings) > FIRST_FINDINGS:
        rest = f"; all: {launcher} doc-check" if launcher is not None else ""
        _say(f"  (first {FIRST_FINDINGS} shown{rest})")
    if code == doc_check.EXIT_CANNOT_RUN:
        for line in notes:
            if line != summary:
                _say(f"  {line}")
    return len(findings)


def _preview_check(state: _Run) -> int:
    """The first check of a dry run, against the proposed config written outside the repository."""
    if state.existing is not None:
        return _first_check(state.root, ConfigFile.locate(state.root), None)
    if not (text := state.new_config_text()):
        return 0
    with tempfile.TemporaryDirectory(prefix="stack-intel-init-") as scratch:
        proposed = Path(scratch) / "config.toml"
        proposed.write_text(text, encoding="utf-8")
        return _first_check(state.root, ConfigFile.locate(state.root, proposed), None)


def _launcher(config: Config) -> str:
    return config.agents.launcher if config.agents is not None else DEFAULT_LAUNCHER


def _check_written(root: Path) -> int:
    """The path check of ``config-check`` and the first check, on the config the run leaves."""
    file = ConfigFile.locate(root)
    try:
        config = file.parse(file.read_bytes())
    except ConfigError:
        return 0
    for key, path, problem in missing_paths(config, root):
        print(printable(f'{PROG}: {config.display}: {key} = "{path}" {problem}'), file=sys.stderr)
    return _first_check(root, file, _launcher(config))


def _next_steps(findings: int, wrote: bool) -> None:
    steps: list[tuple[str, ...]] = []
    if findings:
        steps.append(
            (
                "Fix each finding in the doc. When the doc is right and the check cannot know it,",
                "add a [[docs.ignore]] entry with its reason. Never silence a finding that is true.",
            )
        )
    if wrote:
        steps.append(("Review and commit: git status",))
    if steps:
        _say()
        _say("Next")
        for number, lines in enumerate(steps, 1):
            _say(f"  {number}. {lines[0]}")
            for line in lines[1:]:
                _say(f"     {line}")


def _write(plans: Sequence[doc_sync.Plan]) -> None:
    for plan in plans:
        try:
            doc_sync.write(plan)
        except doc_sync.Refused as exc:
            raise _Stop(str(exc)) from exc


def _init(args: argparse.Namespace) -> int:
    known = [piece.name for piece in repo_wiring.PIECES]
    skip, add = _pieces(args.skip, known), _pieces(args.add, known)
    root, existing = _resolve(args.repo_root)
    files = list_repo_files(root)
    state = _Run(root, files, repo_shape.detect(root, files), existing)
    _say(f"{version_text()} · {root}{' · dry run: nothing is written' if args.dry_run else ''}")
    _print_rows(state)
    if existing is not None:
        _new_tables(state, existing)
    asking = not args.yes and not args.dry_run and _interactive()
    if asking and existing is None:
        _questions(state)
    setup = _plan(state, skip, add)
    _print_pieces(state)
    plans = _writes(setup)
    if args.dry_run:
        _print_files(state, setup, plans, "dry-run")
        _next_steps(_preview_check(state), wrote=False)
        return EXIT_OK
    if not plans:
        _say()
        _say("Nothing to write.")
        findings = _check_written(root) if existing is not None else 0
        _next_steps(findings, wrote=False)
        return EXIT_OK
    if not args.yes:
        _print_files(state, setup, plans, "plan")
        if not asking:
            print(NOT_A_TERMINAL, file=sys.stderr)
            return EXIT_CANNOT
        if not _confirm():
            _say("Nothing written.")
            return EXIT_OK
    _write(plans)
    _print_files(state, setup, plans, "wrote")
    _next_steps(_check_written(root), wrote=True)
    return EXIT_OK


def run(args: argparse.Namespace, context: Context | None) -> int:
    try:
        return _init(args)
    except (_Stop, RepoFilesError) as exc:
        print(printable(f"{PROG}: {exc}"), file=sys.stderr)
        return EXIT_CANNOT
