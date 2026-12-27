"""``stack-intel init``: set a repository up from what it proves about itself.

It detects the config (``repo_shape``), plans the config file and the pieces
(``repo_wiring``), prints the plan, writes it, and ends with the docs check.
A table or piece that is not proven is left out and said so; nothing unproven
is written. An existing config is kept as it is.

Standard output, in order (``init_output`` builds the lines): the header, what
detection found, ``Not set up`` (the pieces left out that the repository does
not have, with the reason and, for an absent one, the command that adds it),
``Left as it is`` (the pieces left out that it does have), the files (``Wrote N files``, ``Would write N files``,
or ``Already set up: ... Nothing to write.``), what the pieces did, the
``Docs check`` line, ``Worth a look`` and ``Next``. The files are printed as
soon as they are written, so a stop after that still leaves the list on screen.

- On a terminal, without ``--yes``: a numbered question for each ambiguity
  ("none" is always a choice), the files, then ``Write these files? [Y/n]``.
- ``--yes``: no question; every ambiguity is left out and printed.
- Not a terminal and no ``--yes``: the plan is printed, nothing is written, exit 2.
- ``--dry-run``: nothing is written in the repository; the docs check runs
  against the proposed config from a temporary file outside it.
- ``--verbose``: also every file on its own line and the check's reference counts.
- ``--timings``: the wall time of each phase on standard error at the end
  (`timings`), the first check's own phases among them.

Proving the launcher and installing TypeScript can each take a minute on a
cold machine, so each shows one progress line on standard error while it runs
(erased when done on a terminal, printed once otherwise); standard output
holds only the plan and the summary.

Every run that writes records the running release in ``.stack-intel/init.toml``,
whatever pieces it sets up: that record is what makes a later run one that
updates what is there and adds nothing. A recorded release newer than the
running one stops the run: ``init`` only moves a repository up.

Exit codes: 0 set up, or nothing to do (problems are printed, not counted);
2 could not: not a git work tree, an invalid existing config, a pre-rename
``.code-intel/config.toml``, a recorded release newer than the running one, a
target refused or changed before it was written, a piece that refused the run,
no terminal without ``--yes``, or no answer at a prompt; 130 interrupted at a
prompt. A stop says on standard error which files, if any, were written first.
"""

from __future__ import annotations

import argparse
import importlib.metadata
import os
import sys
import tempfile
from collections.abc import Generator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import TYPE_CHECKING, Any

from stack_intel import (
    agent_files,
    agent_json,
    cli,
    config_text,
    doc_sync,
    init_output,
    launcher,
    repo_shape,
    repo_wiring,
    shape_backend,
    shape_frontend,
    timings,
    wiring_git,
    wiring_json,
)
from stack_intel.cli import Context, UsageError, resolve_repo_root, version_text
from stack_intel.config import (
    CONFIG_REL,
    DEFAULT_LAUNCHER,
    INIT_COMMAND,
    AgentsConfig,
    Config,
    ConfigError,
    ConfigFile,
    parse_config,
)
from stack_intel.config_paths import missing_paths
from stack_intel.doc_rules import is_markdown, matches_any
from stack_intel.init_text import RERUN, Item, keeping
from stack_intel.repo_files import RepoFiles, RepoFilesError, list_repo_files
from stack_intel.repo_shape import LeftOut, Proven, Row
from stack_intel.repo_wiring import Stop
from stack_intel.terminal import printable

if TYPE_CHECKING:
    from stack_intel import doc_check
    from stack_intel.doc_report import Finding

NEEDS_CONFIG = False
PROG = "stack-intel init"
EXIT_OK = 0
EXIT_CANNOT = 2
EXIT_INTERRUPTED = 130
NOT_A_TERMINAL = f"{PROG}: not a terminal, so nothing was written. To write these files, run it again with --yes."
_FIX = f"run {INIT_COMMAND} again"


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
        "--verbose",
        action="store_true",
        help="also print what detection read, each candidate as TOML, every file and the check's reference counts",
    )
    parser.add_argument(
        "--timings", action="store_true", help="print the wall time of each phase to standard error at the end"
    )


def main(argv: Sequence[str]) -> int:
    return cli.main(["init", *argv])


def _interactive() -> bool:
    return sys.stdin.isatty() and sys.stdout.isatty()


def _say(line: str = "") -> None:
    print(printable(line))


def _stderr(line: str) -> None:
    """A line on standard error after the standard output printed so far, so ``2>&1`` keeps the order."""
    sys.stdout.flush()
    print(line, file=sys.stderr, flush=True)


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
    not_set_up: list[tuple[str, Item]] = field(default_factory=list)
    left_as_is: list[tuple[str, Item]] = field(default_factory=list)
    planned: list[repo_wiring.Piece] = field(default_factory=list)
    unsettled: set[str] = field(default_factory=set)
    left_out: list[Item] = field(default_factory=list)
    suggested: bool = False

    @property
    def rows(self) -> tuple[Row[Any], ...]:
        """Every detector's rows, in order; a candidate picked at a question is ``Proven``."""
        return tuple(row for stage in self.stages for row in stage)

    @property
    def base(self) -> Config:
        return repo_shape.empty_config((self.root / CONFIG_REL).resolve())

    def new_config_text(self) -> str:
        """The config file to create: the proposal, then each left-out reading as a comment.
        Empty when there is a config already or nothing is proven. ``Stop`` when the text does not
        read back as the proposal.
        """
        if self.existing is not None:
            return ""
        proposal = repo_shape.proposal(self.rows, self.base)
        text = config_text.render(proposal)
        if not text:
            return ""
        for row in self.rows:
            if row.comment:
                above = "\n".join(_commented("\n".join(row.comment)))
                text = text.replace(f"[{row.label}]\n", f"{above}\n[{row.label}]\n", 1)
        comments: list[str] = []
        for row in self.rows:
            # A comment outlives the backend being chosen, and this reason would then be false.
            if isinstance(row.finding, LeftOut) and row.finding.reason != shape_frontend.NEEDS_BACKEND:
                comments.extend(_commented(f"{row.label}: {row.finding.reason}"))
                for candidate in row.finding.candidates:
                    comments.extend(_commented(init_output.table_toml(row, candidate, self.base)))
        if comments:
            text += "\n# Left out, not proven. Uncomment a table when it is right.\n" + "\n".join(comments) + "\n"
        try:
            same = parse_config(text, proposal.display, proposal.path) == proposal
        except ConfigError:
            same = False
        if not same:
            raise Stop("the config init would write does not read back as the one it detected")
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
        raise Stop(f"{exc}. Fix it, then run init again.") from exc
    if missing := missing_paths(existing, root):
        key, path, problem = missing[0]
        raise Stop(f'{existing.display}: {key} = "{path}" {problem}. Fix the path, then run init again.')
    return root, existing


def _detected(state: _Run, *, verbose: bool) -> list[init_output.Table]:
    return init_output.detected_tables(state.rows, state.base, verbose=verbose)


def _tables_block(state: _Run, *, verbose: bool) -> list[str]:
    """``Detected`` for a fresh run, ``Using`` the kept config, with what detection found that it lacks."""
    if state.existing is None:
        return init_output.tables_block("Detected", _detected(state, verbose=verbose))
    tables, state.suggested = init_output.kept_tables(state.rows, state.existing, state.base, verbose=verbose)
    return init_output.tables_block(f"Using {state.existing.display}", tables)


def _input(prompt: str) -> str:
    try:
        return input(prompt).strip()
    except EOFError as exc:
        raise Stop("no answer at the prompt (end of input)") from exc
    except KeyboardInterrupt as exc:
        raise _Interrupted from exc


def _pick(label: str, count: int) -> int | None:
    """The index of the candidate picked at the question for ``label``; None for 0."""
    _say()
    choose = f"1-{count}" if count > 1 else "1"
    prompt = f"Which [{label}] should the config use? Choose {choose}, or 0 to leave it out: "
    while True:
        answer = _input(prompt)
        if answer.isdecimal() and int(answer) <= count:
            return int(answer) - 1 if int(answer) else None
        _say(f"Answer a number from 0 to {count}.")


def _confirm() -> bool:
    return _input("Write these files? [Y/n] ").lower() in ("", "y", "yes")


def _questions(state: _Run, *, verbose: bool) -> None:
    """A question for each left-out row with candidates, detector by detector. A pick is proven from then on, and
    the detectors after its own run again against it, so what they prove only beside it (a frontend client
    beside the backend) is in the same run. Each pick is followed by the row it made and the later rows it
    changed.
    """
    stage = 0
    while stage < len(state.stages):
        rows = list(state.stages[stage])
        before = _detected(state, verbose=verbose)
        picked = False
        for index, row in enumerate(rows):
            finding = row.finding
            if isinstance(finding, LeftOut) and finding.candidates:
                choice = _pick(row.label, len(finding.candidates))
                if choice is not None:
                    rows[index] = replace(row, finding=Proven(finding.candidates[choice]))
                    picked = True
        if picked and stage + 1 < len(state.stages):
            done = (*state.stages[:stage], tuple(rows))
            with timings.span("detect"):
                state.stages = repo_shape.detect_stages(state.root, state.files, state.existing, done)
        elif picked:
            state.stages = (*state.stages[:stage], tuple(rows))
        if picked:
            changed = [table for table in _detected(state, verbose=verbose) if table not in before]
            _emit(init_output.tables_block("With your choice", changed))
        stage += 1


def _running_version() -> str:
    try:
        return launcher.running_version()
    except importlib.metadata.PackageNotFoundError as exc:
        raise Stop("the stack-intel distribution is not installed, so there is no release to record") from exc


def _only_upward(recorded: str | None, version: str) -> None:
    if recorded is not None and launcher.newer(recorded, version):
        raise Stop(
            f"this repository was set up with stack-intel {recorded}, newer than this one ({version}). "
            f"Run {launcher.UPGRADE} instead."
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
    the ones present and the ones ``--add`` names.
    """
    return setup.first_run or piece.name in add or piece.present(setup)


@contextmanager
def _watch(state: _Run, setup: repo_wiring.Setup, piece: repo_wiring.Piece) -> Generator[None]:
    """Remember ``piece`` when the block adds a step or a note: it is not set up while it still has something
    to say.
    """
    before = len(setup.next_steps), len(setup.notes)
    yield
    if (len(setup.next_steps), len(setup.notes)) != before:
        state.unsettled.add(piece.name)


def _staying(setup: repo_wiring.Setup, piece: str) -> Item:
    """Why a piece that is there and was skipped is left as it is."""
    from stack_intel import wiring_git

    rel = wiring_git.wired_file(setup, piece)
    return Item("left out with --skip, which removes nothing" + (f": {rel} stays" if rel else ""))


def _plan(state: _Run, skip: set[str], add: set[str], *, writing: bool) -> repo_wiring.Setup:
    """The version record and the config file, then every piece this run sets up or brings up to date."""
    existing = state.existing
    config = existing or repo_shape.proposal(state.rows, state.base)
    first_run = state.recorded is None
    setup = repo_wiring.Setup(state.root, state.files, config if config.tables else None, first_run, writing)
    if text := state.new_config_text():
        setup.pending[CONFIG_REL] = repo_wiring.Change(CONFIG_REL, text)
    _record(state, setup)
    if any(piece.name not in skip and _kept(piece, setup, add) for piece in repo_wiring.PIECES):
        choice = launcher.choose(state.root, state.files, setup.config)
        setup.launcher, setup.no_launcher = choice.launcher, choice.reason
        setup.notes.extend(choice.notes)
    left: list[tuple[repo_wiring.Piece, Item | None]] = []
    skipped = Item("left out with --skip")
    for piece in repo_wiring.PIECES:
        if (reason := piece.applies(setup)) is not None:
            left.append((piece, reason))
        elif piece.name in skip:
            left.append((piece, skipped))
        elif not _kept(piece, setup, add):
            left.append((piece, None))
        elif piece.launched and setup.launcher is None:
            assert setup.no_launcher is not None
            left.append((piece, setup.no_launcher))
        else:
            state.planned.append(piece)
    absent = [piece.name for piece, reason in left if reason is None]
    adding = Item(
        f"not set up by stack-intel here. To add {'it' if len(absent) == 1 else 'them'}, run:",
        block=(f"{INIT_COMMAND} --add {','.join(absent)}",),
    )
    for piece, reason in left:
        if reason is not None and piece.present(setup):
            state.left_as_is.append((piece.name, _staying(setup, piece.name) if reason is skipped else reason))
        else:
            state.not_set_up.append((piece.name, adding if reason is None else reason))
    # A launcher that did not start: why is said under each piece left out for it, else in the notes.
    shown = [reason for _, reason in (*state.not_set_up, *state.left_as_is)]
    if setup.no_launcher is not None and setup.no_launcher not in shown:
        text = setup.no_launcher.text
        setup.notes.append(replace(setup.no_launcher, text=f"{text[0].upper()}{text[1:]}"))
    setup.pieces = frozenset(piece.name for piece in state.planned)
    setup.added = frozenset(add)
    for piece in state.planned:
        with _watch(state, setup, piece):
            for change in piece.plan(setup):
                setup.pending[change.rel] = change
    if existing is None and list(setup.pending) == [launcher.RECORD_REL]:
        # Nothing was detected and no piece wrote: a record alone would set nothing up.
        setup.pending.clear()
    if CONFIG_REL in setup.pending and existing is None:
        state.left_out = [_left_out_step(state, row, written=writing) for row in state.rows if _has_candidates(row)]
    if writing and (step := wiring_json.copilot_step(setup)) is not None:
        setup.next_steps.append(step)
    return setup


def _has_candidates(row: Row[Any]) -> bool:
    return isinstance(row.finding, LeftOut) and bool(row.finding.candidates) and not row.finding.unasked


def _left_out_step(state: _Run, row: Row[Any], *, written: bool) -> Item:
    """What a table left out of the config costs and how it comes back: the config holds its candidates as
    comments, and a later run proves what depends on it against the config's table.
    """
    assert isinstance(row.finding, LeftOut)
    count = len(row.finding.candidates)
    clients = any(
        other.label == shape_frontend.CLIENTS_LABEL and isinstance(other.finding, LeftOut) for other in state.rows
    )
    after = ""
    if row.label == shape_backend.LABEL:
        after = "Until then, the docs check does not check route mentions" + (
            " and no frontend client is proven." if clients else "."
        )
    elif row.label == shape_frontend.LABEL and clients:
        after = "Until then, the frontend clients are not proven."
    which = f"one of its {count} candidates" if count > 1 else "its candidate"
    if written:
        return Item(
            f"Choose the {row.label}: uncomment {which} in {CONFIG_REL}, then run:", block=(INIT_COMMAND,), after=after
        )
    return Item(
        f"Choose the {row.label} once init has written {CONFIG_REL}: uncomment {which} there, then run init again.",
        after=after,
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
            plans.append(replace(plan, mode=plan.mode | 0o111) if change.executable else plan)
    return plans


def _files(
    state: _Run, setup: repo_wiring.Setup, plans: Sequence[doc_sync.Plan], heading: str, *, verbose: bool
) -> list[str]:
    """The files the run writes, or what it says when there are none."""
    if not plans:
        set_up = [piece.name for piece in state.planned if piece.name not in state.unsettled and _present(piece, setup)]
        return init_output.nothing_to_write(set_up)
    files = [init_output.FileLine(plan.rel, plan.before is None, setup.pending[plan.rel].what) for plan in plans]
    return init_output.files_block(heading, files, verbose=verbose)


def _runs(setup: repo_wiring.Setup, verb: str) -> list[str]:
    """What the run would run after the writes: ``verb`` is ``Would`` or ``Will``."""
    return ["", *(f"{verb} run {run}." for run in setup.runs)] if setup.runs else []


def _present(piece: repo_wiring.Piece, setup: repo_wiring.Setup) -> bool:
    """``piece.present``, except that hooks only in ``.claude/settings.local.json`` are one person's, and git
    hooks count only once this clone has them installed.
    """
    if piece.name == "hooks":
        return wiring_json.shared_hooks(setup)
    if piece.name == "git-hooks":
        return piece.present(setup) and wiring_git.hooks_installed(setup)
    return piece.present(setup)


def _finish(state: _Run, setup: repo_wiring.Setup) -> list[str]:
    """What the pieces do after the writes, one line each."""
    done: list[str] = []
    for piece in state.planned:
        with _watch(state, setup, piece):
            done.extend(piece.finish(setup))
    return done


@dataclass(frozen=True)
class _Check:
    """The docs check of a run: None when none ran. ``launcher``: how to run the whole check, None when it cannot
    be run yet (a dry run). ``proposed``: it read the config the run would write, from the file ``scratch`` names.
    ``missing``: configured paths the checkout does not have. ``unread``: the files a dry run plans that the
    check reads once written, each with ``(new)`` or ``(changed)``.
    """

    checked: doc_check.Checked | doc_check.CannotRun | None = None
    launcher: str | None = None
    proposed: bool = False
    scratch: str = ""
    missing: tuple[Item, ...] = ()
    unread: tuple[str, ...] = ()


def _first_check(root: Path, file: ConfigFile) -> doc_check.Checked | doc_check.CannotRun:
    from stack_intel import doc_check
    from stack_intel.analysis_runtime import AnalysisRuntime

    with timings.span("first check"):
        return doc_check.evaluate(AnalysisRuntime(root, file, []))


def _unread(setup: repo_wiring.Setup, plans: Sequence[doc_sync.Plan]) -> tuple[str, ...]:
    """The planned files the check reads once they are written: a dry run checks the repository as it is, so
    their counts differ from the written run's.
    """
    config = setup.config
    if config is None:
        return ()
    scope = config.docs.scope if config.docs is not None else ()
    visible = {*setup.files.files, *setup.pending}
    read = {
        *agent_files.instruction_files(visible, config.agents or AgentsConfig()),
        *agent_json.reference_files(visible),
    }
    return tuple(
        f"{plan.rel} ({'new' if plan.before is None else 'changed'})"
        for plan in plans
        if plan.rel in read or (is_markdown(plan.rel) and matches_any(plan.rel, scope))
    )


def _preview_check(setup: repo_wiring.Setup, plans: Sequence[doc_sync.Plan]) -> _Check:
    """The check of a dry run, against the config the plan leaves: the file itself when the plan does not change
    it, else the planned text written outside the repository.
    """
    unread = _unread(setup, plans)
    if CONFIG_REL not in setup.pending:
        if setup.text(CONFIG_REL) is None:
            return _Check()
        return _Check(_first_check(setup.root, ConfigFile.locate(setup.root)), unread=unread)
    with tempfile.TemporaryDirectory(prefix="stack-intel-init-") as scratch:
        proposed = Path(scratch) / "config.toml"
        proposed.write_text(setup.pending[CONFIG_REL].text, encoding="utf-8")
        checked = _first_check(setup.root, ConfigFile.locate(setup.root, proposed))
        return _Check(checked, proposed=True, scratch=str(proposed.resolve()), unread=unread)


def _launcher(config: Config) -> str:
    return config.agents.launcher if config.agents is not None else DEFAULT_LAUNCHER


def _check_written(root: Path) -> _Check:
    """The path check of ``config-check`` and the docs check, on the config the run leaves (if any)."""
    file = ConfigFile.locate(root)
    if not os.path.lexists(file.path):
        return _Check()
    try:
        config = file.parse(file.read_bytes())
    except ConfigError as exc:
        raise Stop(f"the config written does not read back: {exc}") from exc
    missing = tuple(
        Item(f'{config.display}: {key} = "{path}" {problem}.') for key, path, problem in missing_paths(config, root)
    )
    return _Check(_first_check(root, file), _launcher(config), missing=missing)


def _gated(state: _Run, setup: repo_wiring.Setup) -> str:
    """What the gates this run leaves do while the docs check has findings."""
    from stack_intel import wiring_git

    planned = {piece.name for piece in state.planned}
    hooks = wiring_git.checks_before_push(setup) if "git-hooks" in planned else []
    ci = wiring_git.ci_fails_on(setup) if "ci" in planned else None
    brought = ci == "brought"
    on_brought = " The CI job fails a pull request only for problems it brings." if brought else ""
    # A hook of the repository's own may run the check without either flag, which fails on every finding.
    if not all(map(wiring_git.names_base, hooks)):
        also = " and the CI job fails every pull request" if ci == "every" else ""
        return (
            "The pre-push hook runs the whole docs check: once the hooks are on, it refuses every push"
            f"{also} until these are fixed, whatever the change.{on_brought}"
        )
    if hooks:
        every = (
            " The CI job fails every pull request until they are fixed, whatever the change." if ci == "every" else ""
        )
        return (
            "The pre-push hook runs the whole docs check: once the hooks are on, it refuses a push only for "
            "problems the push brings, not for ones a remote branch already has; with no remote branch yet, the first "
            f"push fails on every finding.{on_brought or every}"
        )
    if brought:
        return (
            "The CI job runs the whole docs check and fails a pull request only for problems it brings, not for ones "
            "its target branch already has."
        )
    if ci == "every":
        return (
            "The CI job runs the whole docs check, so it fails every pull request until these are fixed, "
            "whatever the change."
        )
    return ""


def _fix_steps(state: _Run, setup: repo_wiring.Setup, check: _Check, findings: Sequence[Finding]) -> list[Item]:
    if not any(finding.fails for finding in findings):
        return [Item("Look at the names the docs check lists: none of them stops a push or a CI run.")]
    after = _gated(state, setup)
    if check.launcher is None:
        fix = Item("Fix each problem in its doc.", after=after)
    else:
        fix = Item(
            "Fix each problem in its doc. To list them all, run:",
            block=(f"{check.launcher} doc-check",),
            after=after,
        )
    ignore = Item(
        "To accept a finding on purpose, where the doc is right and the check cannot know it, add to "
        f"{CONFIG_REL}, never to silence a true one:",
        block=(
            "[[docs.ignore]]",
            'file = "docs/guide.md"',
            'kind = "route"  # link, path, route, symbol, command or file_claim',
            'text = "/api/external"  # the text it names, as the doc writes it',
            'reason = "Served by another service."',
        ),
    )
    return [fix, ignore]


def _steps(state: _Run, setup: repo_wiring.Setup, check: _Check, *, wrote: bool) -> list[Item]:
    """The left-out tables, fixing the problems and committing, when they apply, then the steps the pieces added."""
    from stack_intel import doc_check

    steps = [init_output.use_what_init_found()] if state.suggested else []
    steps += state.left_out
    if isinstance(check.checked, doc_check.Checked) and check.checked.result.findings:
        steps += _fix_steps(state, setup, check, check.checked.result.findings)
    if wrote:
        steps.append(Item("Review and commit what init wrote:", block=("git status",)))
    return [*steps, *setup.next_steps]


def _report(state: _Run, setup: repo_wiring.Setup, check: _Check, *, wrote: bool, verbose: bool) -> None:
    """The docs check, Worth a look and Next."""
    from stack_intel import doc_check

    lines: list[str] = []
    notes: list[Item] = []
    if check.checked is not None:
        lines += init_output.check_lines(
            check.checked,
            proposed=check.proposed,
            verbose=verbose,
            scratch=check.scratch,
            unread=check.unread,
        )
        if isinstance(check.checked, doc_check.Checked):
            notes = [Item(note) for note in check.checked.result.notes]
    lines += init_output.worth_a_look([*setup.notes, *init_output.row_notes(state.rows), *notes, *check.missing])
    lines += init_output.next_steps(_steps(state, setup, check, wrote=wrote))
    _emit(lines)


def _emit(lines: Sequence[str]) -> None:
    """One section at a time, so what is printed stays whole when a later step stops the run."""
    if lines:
        print("\n".join(lines))


@dataclass
class _Written:
    """The files a run has written, for the line a stop adds."""

    total: int = 0
    rels: list[str] = field(default_factory=list)

    def report(self) -> str:
        if not self.rels:
            return "nothing was written"
        return (
            f"it wrote {len(self.rels)} of {init_output.plural(self.total, 'file')} before stopping: "
            f"{', '.join(self.rels)}"
        )


def _write(plans: Sequence[doc_sync.Plan], written: _Written) -> None:
    written.total = len(plans)
    for plan in plans:
        try:
            doc_sync.write(plan)
        except doc_sync.Refused as exc:
            raise Stop(str(exc)) from exc
        written.rels.append(plan.rel)


def _header(root: Path, *, dry_run: bool) -> str:
    home = Path.home().resolve()
    shown = (
        "~" if root == home else f"~/{root.relative_to(home).as_posix()}" if root.is_relative_to(home) else str(root)
    )
    suffix = " · dry run (writes nothing in the repository)" if dry_run else ""
    return f"{version_text()} · {shown}{suffix}"


def _init(args: argparse.Namespace, written: _Written) -> int:
    known = [piece.name for piece in repo_wiring.PIECES]
    skip, add = _pieces(args.skip, known), _pieces(args.add, known)
    RERUN.set((INIT_COMMAND, ",".join(name for name in known if name in skip)))
    root, existing = _resolve(args.repo_root)
    version, recorded = _running_version(), repo_wiring.recorded_version(root)
    _only_upward(recorded, version)
    _say(_header(root, dry_run=args.dry_run))
    sys.stdout.flush()
    with timings.span("list files"):
        files = list_repo_files(root)
    with timings.span("detect"):
        stages = repo_shape.detect_stages(root, files, existing)
    state = _Run(root, files, stages, existing, version, recorded)
    asking = not args.yes and not args.dry_run and _interactive()
    if asking:
        _emit(_tables_block(state, verbose=args.verbose))
        if existing is None:
            _questions(state, verbose=args.verbose)
    with timings.span("plan"):
        setup = _plan(state, skip, add, writing=(args.yes and not args.dry_run) or asking)
        plans = _writes(setup)
        setup.changed = frozenset(plan.rel for plan in plans)
    if not asking:
        _emit(_tables_block(state, verbose=args.verbose))
    _emit(init_output.not_set_up(state.not_set_up))
    _emit(init_output.left_as_is(state.left_as_is))
    if args.dry_run:
        _emit(_files(state, setup, plans, "Would write", verbose=args.verbose))
        _emit(_runs(setup, "Would"))
        _report(state, setup, _preview_check(setup, plans), wrote=False, verbose=args.verbose)
        return EXIT_OK
    if not plans:
        done = _finish(state, setup)
        _emit(_files(state, setup, plans, "", verbose=args.verbose))
        _emit(done)
        _report(state, setup, _check_written(root), wrote=False, verbose=args.verbose)
        return EXIT_OK
    if not args.yes:
        _emit(_files(state, setup, plans, "Will write" if asking else "Would write", verbose=args.verbose))
        _emit(_runs(setup, "Will" if asking else "Would"))
        if not asking:
            _report(state, setup, _Check(), wrote=False, verbose=args.verbose)
            _stderr(NOT_A_TERMINAL)
            return EXIT_CANNOT
        if not _confirm():
            _say("Nothing was written.")
            return EXIT_OK
    with timings.span("write"):
        _write(plans, written)
    if args.yes:
        _emit(_files(state, setup, plans, "Wrote", verbose=args.verbose))
    else:
        _emit(["", f"Wrote {init_output.plural(len(plans), 'file')}."])
    _emit(_finish(state, setup))
    _report(state, setup, _check_written(root), wrote=True, verbose=args.verbose)
    return EXIT_OK


def run(args: argparse.Namespace, _context: Context | None) -> int:
    if not args.timings:
        return _run(args)
    timings.enable()
    try:
        return _run(args)
    finally:
        timings.report(sys.stderr)


def _run(args: argparse.Namespace) -> int:
    written = _Written()
    rerun = RERUN.set(("", ""))
    try:
        return _init(args, written)
    except (Stop, RepoFilesError) as exc:
        _stderr(printable(f"{PROG}: {keeping(str(exc))}"))
        _stderr(f"{PROG}: {written.report()}")
        return EXIT_CANNOT
    except _Interrupted:
        _stderr(f"\n{PROG}: interrupted; nothing was written")
        return EXIT_INTERRUPTED
    finally:
        RERUN.reset(rerun)
