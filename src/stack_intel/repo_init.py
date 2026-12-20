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
- ``--timings``: the wall time of each phase on standard error at the end
  (`timings`), the first check's own phases among them.

Proving the launcher and installing TypeScript can each take a minute on a
cold machine, so each says on standard error when it starts and how long it
took; standard output holds only the plan and the summary.

Every run that writes records the running release in ``.stack-intel/init.toml``,
whatever pieces it sets up: that record is what makes a later run one that
updates what is there and adds nothing. A recorded release newer than the
running one stops the run: ``init`` only moves a repository up.

Exit codes: 0 set up, or nothing to do (findings are printed, not counted);
2 could not: not a git work tree, an invalid existing config, a pre-rename
``.code-intel/config.toml``, a recorded release newer than the running one, a
target refused or changed before it was written, a piece that refused the run,
no terminal without ``--yes``, or no answer at a prompt; 130 interrupted at a
prompt.
"""

from __future__ import annotations

import argparse
import importlib.metadata
import os
import sys
import tempfile
import traceback
from collections.abc import Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Literal

from stack_intel import (
    cli,
    config_text,
    doc_sync,
    launcher,
    repo_shape,
    repo_wiring,
    shape_backend,
    shape_frontend,
    timings,
    wiring_json,
)
from stack_intel.cli import Context, UsageError, resolve_repo_root, version_text
from stack_intel.config import (
    CONFIG_REL,
    DEFAULT_LAUNCHER,
    INIT_COMMAND,
    Config,
    ConfigError,
    ConfigFile,
    parse_config,
)
from stack_intel.config_paths import missing_paths
from stack_intel.init_text import Item
from stack_intel.repo_files import RepoFiles, RepoFilesError, list_repo_files
from stack_intel.repo_shape import LeftOut, Proven, Row
from stack_intel.repo_wiring import Stop
from stack_intel.terminal import printable

NEEDS_CONFIG = False
PROG = "stack-intel init"
EXIT_OK = 0
EXIT_CANNOT = 2
EXIT_INTERRUPTED = 130
FIRST_FINDINGS = 10
NOT_A_TERMINAL = f"{PROG}: not a terminal; pass --yes to write this, or --dry-run to preview"
_FIX = f"run {INIT_COMMAND} again"

type Stage = Literal["plan", "dry-run", "wrote"]
_FILE_HEADINGS: dict[Stage, tuple[str, str, str]] = {
    "plan": ("Plan", "create", "update"),
    "dry-run": ("Would write", "would create", "would update"),
    "wrote": ("Wrote", "created", "updated"),
}


class _Interrupted(Exception):
    """Ctrl-C at a prompt: nothing was written."""


def add_arguments(parser: argparse.ArgumentParser) -> None:
    parser.description = (
        "Set this repository up for stack-intel: detect the config, wire the agents, the git hooks and CI, "
        "and run the first check. Run it again to move to a newer release."
    )
    pieces = ", ".join(piece.name for piece in repo_wiring.PIECES)
    parser.add_argument("--yes", action="store_true", help="ask nothing; leave every ambiguity out and print it")
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="print the plan and the first findings and write nothing in the repository (with a [frontend], "
        "the first check installs TypeScript into ~/.cache/stack-intel, as any first doc-check does; proving "
        "the launcher puts the release into uv's cache)",
    )
    parser.add_argument("--skip", default="", metavar="PIECE[,...]", help=f"pieces to leave out ({pieces})")
    parser.add_argument("--add", default="", metavar="PIECE[,...]", help="pieces to add on a later run")
    parser.add_argument(
        "--timings", action="store_true", help="print the wall time of each phase to standard error at the end"
    )


def main(argv: Sequence[str]) -> int:
    return cli.main(["init", *argv])


def _interactive() -> bool:
    return sys.stdin.isatty() and sys.stdout.isatty()


def _say(line: str = "") -> None:
    print(printable(line))


def _say_indented(first: str, text: str, indent: int) -> None:
    """``text`` after ``first``, each further line of it indented to line up under the first."""
    lines = text.splitlines() or [""]
    _say(f"{first}{lines[0]}")
    for line in lines[1:]:
        _say(f"{'':<{indent}}{line}")


def _say_item(first: str, item: Item, indent: int) -> None:
    """``item`` after ``first``: its text and its ``after`` line up at ``indent``, its block 2 deeper."""
    _say_indented(first, item.text, indent)
    for line in item.block:
        _say(f"{'':<{indent + 2}}{line}")
    if item.after:
        _say_indented(f"{'':<{indent}}", item.after, indent)


def _pieces(value: str, known: Sequence[str]) -> set[str]:
    names = {name.strip() for name in value.split(",") if name.strip()}
    if unknown := sorted(names - set(known)):
        raise Stop(f"unknown piece {unknown[0]!r} (pieces: {', '.join(known) or 'none'})")
    return names


def _commented(text: str) -> list[str]:
    return [f"# {line}".rstrip() for line in text.splitlines()]


@dataclass
class _Run:
    root: Path
    files: RepoFiles
    stages: tuple[tuple[Row[Any], ...], ...]
    existing: Config | None
    version: str
    recorded: str | None
    skipped: list[tuple[str, Item]] = field(default_factory=list)
    not_set_up: list[str] = field(default_factory=list)
    planned: list[repo_wiring.Piece] = field(default_factory=list)

    @property
    def rows(self) -> tuple[Row[Any], ...]:
        """Every detector's rows, in order; a candidate picked at a question is ``Proven``."""
        return tuple(row for stage in self.stages for row in stage)

    @property
    def base(self) -> Config:
        return repo_shape.empty_config((self.root / CONFIG_REL).resolve())

    def table(self, row: Row[Any], value: object) -> str:
        """``value`` as the TOML table it would be."""
        return config_text.render(row.place(self.base, value))

    def new_config_text(self) -> str:
        """The config file to create: the proposal, then each left-out reading as a comment.
        Empty when there is a config already or nothing is proven. ``Stop`` when the text does not
        read back as the proposal."""
        if self.existing is not None:
            return ""
        proposal = repo_shape.proposal(self.rows, self.base)
        text = config_text.render(proposal)
        if not text:
            return ""
        comments: list[str] = []
        for row in self.rows:
            if isinstance(row.finding, LeftOut):
                comments.extend(_commented(f"{row.label}: {row.finding.reason}"))
                for candidate in row.finding.candidates:
                    comments.extend(_commented(self.table(row, candidate)))
        if comments:
            text += "\n# Left out, not proven. Uncomment a table when it is right.\n" + "\n".join(comments) + "\n"
        try:
            same = parse_config(text, proposal.display, proposal.path) == proposal
        except ConfigError:
            same = False
        if not same:
            raise Stop("the config to write does not read back as the one detected, so nothing was written")
        return text


def _resolve(repo_root: Path | None) -> tuple[Path, Config | None]:
    """The repository and its existing config, which must be valid."""
    try:
        root = resolve_repo_root(repo_root)
    except UsageError as exc:
        raise Stop(str(exc)) from exc
    file = ConfigFile.locate(root)
    if not os.path.lexists(file.path) and not (file.old_path is not None and file.old_path.exists()):
        return root, None
    try:
        existing = file.parse(file.read_bytes())
    except ConfigError as exc:
        raise Stop(f"{exc}; init keeps an existing config, so fix it first") from exc
    if missing := missing_paths(existing, root):
        key, path, problem = missing[0]
        raise Stop(f'{existing.display}: {key} = "{path}" {problem}; fix the path in the config')
    return root, existing


def _print_rows(state: _Run, rows: Sequence[Row[Any]], after: str = "") -> None:
    """Detected, left out (with each candidate as TOML to paste), not found, and notes on a table the kept config
    sets; ``after`` ends each heading."""
    kept = set(state.existing.tables) if state.existing is not None else set()
    noted = [row for row in rows if not isinstance(row.finding, Proven | LeftOut) and row.notes]
    sections: list[tuple[str, list[Row[Any]]]] = [
        (f"Detected{after}", [row for row in rows if isinstance(row.finding, Proven)]),
        (f"Left out (not proven){after}", [row for row in rows if isinstance(row.finding, LeftOut)]),
        (f"Not found{after}", [row for row in noted if row.label not in kept]),
        (f"Notes on the kept config{after}", [row for row in noted if row.label in kept]),
    ]
    width = max((len(row.label) for _, rows in sections for row in rows), default=0) + 3
    for heading, rows in sections:
        if not rows:
            continue
        _say()
        _say(heading)
        for row in rows:
            finding = row.finding
            first = (
                row.detail if isinstance(finding, Proven) else finding.reason if isinstance(finding, LeftOut) else ""
            )
            lines = [line for text in (first, *row.notes) if text for line in text.splitlines()]
            for number, line in enumerate(lines):
                _say(f"  {row.label if number == 0 else '':<{width}}{line}")
            if isinstance(finding, LeftOut):
                for number, candidate in enumerate(finding.candidates, 1):
                    _say(f"  {'':<{width}}candidate {number}:")
                    for line in state.table(row, candidate).splitlines():
                        _say(f"  {'':<{width}}  {line}")


def _parts(config: Config) -> set[str]:
    clients = config.frontend is not None and bool(config.frontend.clients)
    return {*config.tables, *(("frontend.clients",) if clients else ())}


def _new_tables(state: _Run, existing: Config) -> None:
    """Notes for what detection proves that the existing config lacks, each row placed after the ones before
    it, so a client goes under the existing or detected ``[frontend]``; the config is not changed."""
    _say()
    _say(f"Kept {existing.display}")
    config = existing
    for row in state.rows:
        if not isinstance(row.finding, Proven):
            continue
        placed = row.place(config, row.finding.value)
        added = sorted(_parts(placed) - _parts(config))
        if not added:
            continue
        config = placed
        if added == ["frontend.clients"] and placed.frontend is not None:
            _say("  it has no [[frontend.clients]]; init does not change an existing config, so paste this:")
            text = config_text.render_clients(placed.frontend.clients)
        else:
            _say(f"  it has no {', '.join(f'[{t}]' for t in added)}; this was detected:")
            text = state.table(row, row.finding.value)
        for line in text.splitlines():
            _say(f"    {line}")


def _input(prompt: str) -> str:
    try:
        return input(prompt).strip()
    except EOFError as exc:
        raise Stop("no answer at the prompt (end of input); nothing was written") from exc
    except KeyboardInterrupt as exc:
        raise _Interrupted from exc


def _ask(question: str, options: Sequence[str]) -> int | None:
    """The index of the option picked; None for "none"."""
    _say()
    _say_indented("", question, 2)
    for number, option in enumerate(options, 1):
        for index, line in enumerate(option.splitlines()):
            _say(f"  {f'{number}.' if index == 0 else '':<4}{line}")
    _say("  0.  none")
    while True:
        answer = _input(f"Choose 0-{len(options)}: ")
        if answer.isdecimal() and int(answer) <= len(options):
            return int(answer) - 1 if int(answer) else None
        _say(f"Answer a number from 0 to {len(options)}.")


def _confirm() -> bool:
    return _input("Proceed? [Y/n] ").lower() in ("", "y", "yes")


def _questions(state: _Run) -> None:
    """A question for each left-out row with candidates, detector by detector. A pick is proven from then on, and
    the detectors after its own run again against it, so what they prove only beside it (a frontend client
    beside the backend) is in the same run; what they find is printed, and their questions follow."""
    stage = 0
    while stage < len(state.stages):
        rows = list(state.stages[stage])
        picked = False
        for index, row in enumerate(rows):
            finding = row.finding
            if isinstance(finding, LeftOut) and finding.candidates:
                options = [state.table(row, candidate) for candidate in finding.candidates]
                choice = _ask(f"{row.label}: {finding.reason}. Which one?", options)
                if choice is not None:
                    rows[index] = replace(row, finding=Proven(finding.candidates[choice]))
                    picked = True
        if picked and stage + 1 < len(state.stages):
            done = (*state.stages[:stage], tuple(rows))
            with timings.span("detect"):
                state.stages = repo_shape.detect_stages(state.root, state.files, state.existing, done)
            _print_rows(state, [row for later in state.stages[stage + 1 :] for row in later], " with your choice")
        elif picked:
            state.stages = (*state.stages[:stage], tuple(rows))
        stage += 1


def _running_version() -> str:
    try:
        return launcher.running_version()
    except importlib.metadata.PackageNotFoundError as exc:
        raise Stop("the stack-intel distribution is not installed, so there is no release to record") from exc


def _only_upward(recorded: str | None, version: str) -> None:
    if recorded is not None and launcher.newer(recorded, version):
        raise Stop(
            f"this repository was set up with stack-intel {recorded}, newer than {version}; run {launcher.UPGRADE}"
        )


def _record(state: _Run, setup: repo_wiring.Setup) -> None:
    """Plan the record of the running release, created or moved."""
    if state.recorded == state.version:
        return
    moved = f"from {state.recorded} to {state.version}" if state.recorded is not None else ""
    setup.pending[launcher.RECORD_REL] = repo_wiring.Change(
        launcher.RECORD_REL, launcher.record_text(state.version), moved
    )


def _kept(piece: repo_wiring.Piece, setup: repo_wiring.Setup, add: set[str]) -> bool:
    """Whether the run sets ``piece`` up or brings it up to date: every piece on a first run; on a later run
    the ones present and the ones ``--add`` names."""
    return setup.first_run or piece.name in add or piece.present(setup)


def _plan(state: _Run, skip: set[str], add: set[str]) -> repo_wiring.Setup:
    """The version record and the config file, then every piece this run sets up or brings up to date."""
    existing = state.existing
    config = existing or repo_shape.proposal(state.rows, state.base)
    first_run = state.recorded is None
    setup = repo_wiring.Setup(state.root, state.files, config if config.tables else None, first_run)
    if text := state.new_config_text():
        setup.pending[CONFIG_REL] = repo_wiring.Change(CONFIG_REL, text)
    _record(state, setup)
    if any(piece.name not in skip and _kept(piece, setup, add) for piece in repo_wiring.PIECES):
        choice = launcher.choose(state.root, state.files, setup.config)
        setup.launcher, setup.no_launcher = choice.launcher, choice.reason
        setup.notes.extend(choice.notes)
    for piece in repo_wiring.PIECES:
        if (reason := piece.applies(setup)) is not None:
            state.skipped.append((piece.name, reason))
        elif piece.name in skip:
            state.skipped.append((piece.name, Item("--skip")))
        elif not _kept(piece, setup, add):
            state.not_set_up.append(piece.name)
        elif piece.launched and setup.launcher is None:
            assert setup.no_launcher is not None
            state.skipped.append((piece.name, setup.no_launcher))
        else:
            state.planned.append(piece)
    # A launcher that did not start: why is said under each piece skipped for it, else in the notes.
    if setup.no_launcher is not None and setup.no_launcher not in (reason for _, reason in state.skipped):
        text = setup.no_launcher.text
        setup.notes.append(replace(setup.no_launcher, text=f"{text[0].upper()}{text[1:]}"))
    setup.pieces = frozenset(piece.name for piece in state.planned)
    setup.added = frozenset(add)
    for piece in state.planned:
        for change in piece.plan(setup):
            setup.pending[change.rel] = change
    if existing is None and list(setup.pending) == [launcher.RECORD_REL]:
        # Nothing was detected and no piece wrote: a record alone would set nothing up.
        setup.pending.clear()
    if CONFIG_REL in setup.pending and existing is None:
        setup.next_steps.extend(_left_out_step(state, row) for row in state.rows if _has_candidates(row))
    if state.not_set_up:
        names = ",".join(state.not_set_up)
        setup.next_steps.append(
            Item(
                "Add what this repository does not have; a later run adds a piece only when --add names it:",
                block=(f"{INIT_COMMAND} --add {names}",),
            )
        )
    if (step := wiring_json.copilot_step(setup)) is not None:
        setup.next_steps.append(step)
    return setup


def _has_candidates(row: Row[Any]) -> bool:
    return isinstance(row.finding, LeftOut) and bool(row.finding.candidates)


def _left_out_step(state: _Run, row: Row[Any]) -> Item:
    """What a table left out of the config costs and how it comes back: the config holds its candidates as
    comments, and a later run proves what depends on it against the config's table."""
    assert isinstance(row.finding, LeftOut)
    count = len(row.finding.candidates)
    which = (
        "the candidate as a comment: uncomment it when it is right"
        if count == 1
        else f"the {count} candidates as comments: uncomment the right one"
    )
    clients = any(
        other.label == shape_frontend.CLIENTS_LABEL and isinstance(other.finding, LeftOut) for other in state.rows
    )
    costs = ""
    if row.label == shape_backend.LABEL:
        costs = " Without [backend], the docs check does not check route mentions" + (
            ", and no frontend client is proven." if clients else "."
        )
    # Every table can move the generated texts (the routing block, the cards, a routes region), so a commit of
    # the config alone would fail the docs check as stale: the way back is always another run.
    again = f"run {INIT_COMMAND} again, which brings the generated text up to date with it"
    if row.label == shape_backend.LABEL and clients:
        again += ", proves the frontend clients against it and prints them to paste"
    elif row.label == shape_frontend.LABEL:
        again += ", proves the frontend clients, if any, and prints them to paste"
    return Item(
        f"[{row.label}] is left out: {row.finding.reason}.{costs}",
        after=f"{CONFIG_REL} holds {which}, then {again}.",
    )


def _writes(setup: repo_wiring.Setup) -> list[doc_sync.Plan]:
    """The writes of the planned texts that differ from what the files hold."""
    plans = []
    for change in setup.pending.values():
        try:
            plan = doc_sync.plan_card(setup.root, change.rel, change.text, _FIX)
        except doc_sync.Refused as exc:
            raise Stop(str(exc)) from exc
        if plan is not None:
            plans.append(plan)
    return plans


def _print_files(setup: repo_wiring.Setup, plans: Sequence[doc_sync.Plan], stage: Stage) -> None:
    heading, create, update = _FILE_HEADINGS[stage]
    if plans:
        _say()
        _say(heading)
        for plan in plans:
            what = setup.pending[plan.rel].what
            _say(f"  {create if plan.before is None else update:<14}{plan.rel}{f' ({what})' if what else ''}")


def _print_pieces(state: _Run, setup: repo_wiring.Setup) -> None:
    if state.skipped:
        _say()
        _say("Skipped")
        reasons: dict[Item, list[str]] = {}
        for name, reason in state.skipped:
            reasons.setdefault(reason, []).append(name)
        for reason, names in reasons.items():
            joined = ", ".join(names)
            _say_item(f"  {joined}: ", reason, len(joined) + 4)
    if state.not_set_up:
        _say()
        _say("Not set up (see Next)")
        for name in state.not_set_up:
            _say(f"  {name}")
    if setup.notes:
        _say()
        _say("Notes")
        for note in setup.notes:
            _say_item("  ", note, 2)


def _finish(state: _Run, setup: repo_wiring.Setup) -> None:
    for piece in state.planned:
        for line in piece.finish(setup):
            _say_indented("  ", line, 2)


def _first_check(root: Path, file: ConfigFile, launcher: str | None) -> int:
    """Run the docs check, print its summary and first findings, and return the number of findings.
    ``launcher``: how to run the whole check, None when it cannot be run yet (a dry run)."""
    from stack_intel import doc_check, doc_presenters
    from stack_intel.analysis_runtime import AnalysisRuntime

    with timings.span("first check"):
        checked = doc_check.evaluate(AnalysisRuntime(root, file, []))
    _say()
    if isinstance(checked, doc_check.CannotRun):
        _say(f"First check: {printable(checked.message)}")
        if checked.exc is not None:
            for line in "".join(traceback.format_exception(checked.exc)).splitlines():
                _say(f"  {line}")
        return 0
    result = checked.result
    _say(f"First check: {doc_check.summary(result).removeprefix(f'{doc_check.PROG}: ')}")
    findings, notes = doc_presenters.doc_check_lines(result)
    for line in findings[:FIRST_FINDINGS]:
        _say(f"  {line}")
    if len(findings) > FIRST_FINDINGS:
        rest = f"; all: {launcher} doc-check" if launcher is not None else ""
        _say(f"  (first {FIRST_FINDINGS} shown{rest})")
    if not result.complete:
        for line in "\n".join([*(printable(note) for note in result.notes), *notes]).splitlines():
            _say(f"  {line}")
    return len(result.findings)


def _preview_check(setup: repo_wiring.Setup) -> int:
    """The first check of a dry run, against the config the plan leaves: the file itself when the plan does
    not change it, else the planned text written outside the repository."""
    if CONFIG_REL not in setup.pending:
        if setup.text(CONFIG_REL) is None:
            return 0
        return _first_check(setup.root, ConfigFile.locate(setup.root), None)
    with tempfile.TemporaryDirectory(prefix="stack-intel-init-") as scratch:
        proposed = Path(scratch) / "config.toml"
        proposed.write_text(setup.pending[CONFIG_REL].text, encoding="utf-8")
        return _first_check(setup.root, ConfigFile.locate(setup.root, proposed), None)


def _launcher(config: Config) -> str:
    return config.agents.launcher if config.agents is not None else DEFAULT_LAUNCHER


def _check_written(root: Path) -> int:
    """The path check of ``config-check`` and the first check, on the config the run leaves (if any)."""
    file = ConfigFile.locate(root)
    if not os.path.lexists(file.path):
        return 0
    try:
        config = file.parse(file.read_bytes())
    except ConfigError as exc:
        raise Stop(f"the config written does not read back: {exc}") from exc
    for key, path, problem in missing_paths(config, root):
        print(printable(f'{PROG}: {config.display}: {key} = "{path}" {problem}'), file=sys.stderr)
    return _first_check(root, file, _launcher(config))


def _next_steps(setup: repo_wiring.Setup, findings: int, wrote: bool) -> None:
    """Fixing the findings and committing, when they apply, then the steps the pieces added."""
    steps: list[Item] = []
    if findings:
        steps.append(
            Item(
                "Fix each finding in the doc. When the doc is right and the check cannot know it,",
                after="add a [[docs.ignore]] entry with its reason. Never silence a finding that is true.",
            )
        )
    if wrote:
        steps.append(Item("Review and commit: git status"))
    steps.extend(setup.next_steps)
    if steps:
        _say()
        _say("Next")
        for number, step in enumerate(steps, 1):
            _say_item(f"  {number}. ", step, 5)


def _write(plans: Sequence[doc_sync.Plan]) -> None:
    for plan in plans:
        try:
            doc_sync.write(plan)
        except doc_sync.Refused as exc:
            raise Stop(str(exc)) from exc


def _init(args: argparse.Namespace) -> int:
    known = [piece.name for piece in repo_wiring.PIECES]
    skip, add = _pieces(args.skip, known), _pieces(args.add, known)
    root, existing = _resolve(args.repo_root)
    version, recorded = _running_version(), repo_wiring.recorded_version(root)
    _only_upward(recorded, version)
    with timings.span("list files"):
        files = list_repo_files(root)
    with timings.span("detect"):
        stages = repo_shape.detect_stages(root, files, existing)
    state = _Run(root, files, stages, existing, version, recorded)
    _say(f"{version_text()} · {root}{' · dry run: nothing is written in the repository' if args.dry_run else ''}")
    _print_rows(state, state.rows)
    if existing is not None:
        _new_tables(state, existing)
    asking = not args.yes and not args.dry_run and _interactive()
    if asking and existing is None:
        _questions(state)
    with timings.span("plan"):
        setup = _plan(state, skip, add)
    _print_pieces(state, setup)
    with timings.span("plan"):
        plans = _writes(setup)
    if args.dry_run:
        _print_files(setup, plans, "dry-run")
        _next_steps(setup, _preview_check(setup), wrote=False)
        return EXIT_OK
    if not plans:
        _say()
        _say("Nothing to write.")
        _finish(state, setup)
        _next_steps(setup, _check_written(root), wrote=False)
        return EXIT_OK
    if not args.yes:
        _print_files(setup, plans, "plan")
        if not asking:
            _next_steps(setup, 0, wrote=False)
            print(NOT_A_TERMINAL, file=sys.stderr)
            return EXIT_CANNOT
        if not _confirm():
            _say("Nothing written.")
            return EXIT_OK
    with timings.span("write"):
        _write(plans)
    _print_files(setup, plans, "wrote")
    _finish(state, setup)
    _next_steps(setup, _check_written(root), wrote=True)
    return EXIT_OK


def run(args: argparse.Namespace, context: Context | None) -> int:
    if not args.timings:
        return _run(args)
    timings.enable()
    try:
        return _run(args)
    finally:
        timings.report(sys.stderr)


def _run(args: argparse.Namespace) -> int:
    try:
        return _init(args)
    except (Stop, RepoFilesError) as exc:
        print(printable(f"{PROG}: {exc}"), file=sys.stderr)
        return EXIT_CANNOT
    except _Interrupted:
        print(f"\n{PROG}: interrupted; nothing was written", file=sys.stderr)
        return EXIT_INTERRUPTED
