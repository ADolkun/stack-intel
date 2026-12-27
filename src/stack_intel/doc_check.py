"""``stack-intel doc-check``: the docs against the code, plus the agent instruction files.

Checks links, anchors, repository paths, backend routes, frontend pages, code
symbols, npm scripts and orphaned docs in the config's ``[docs]`` scope, and the agent
instruction files at their Claude Code and Copilot locations (``agent_files``).
The agent instruction files are always checked, whatever ``[docs]`` says (and
without ``[docs]`` they are all that is); with no ``[docs]`` and no agent file
there is nothing to check, which is exit code 2 rather than a pass.
It needs only Python, git and markdown-it-py, plus Node.js or Bun and the
shared TypeScript install (``stack-intel setup``) for react-router pages and
frontend definition locations.

``--files PATH…`` checks only the named docs and agent files: each gets the
findings the full check gives it, but nothing that is a verdict over every doc
(orphaned docs, the unused ignore entries of other docs), and only what those
docs' checks read is analyzed. A named file that is not a checked doc is noted
on standard error and skipped, so a hook may pass whatever file was edited.

``--base REV`` fails only on what the change brought since the branch forked
from ``REV`` (``doc_compare``): standard output holds the new findings that fail
and then, ending ``Does not fail``, those that do not and have evidence; the others
and the ones the base had are counted on standard error, with ``--json`` too.
With no findings no base is looked up.

``--pushed`` checks what ``HEAD`` holds (``pushed_copy``) and fails in the same way on what the push brought,
against the newest commits a remote branch holds.

``--timings`` prints the wall time of each phase to standard error after the
summary (`timings`).

Standard output holds only the findings, one ``path:line: message`` line each,
those with evidence first and the rest under one heading line, which ``--base``
never prints (or, with ``--json``, one JSON document). Everything else goes to standard
error: the incomplete banner, the analysis limitations (informational) and a
one-line summary. Route references left unchecked because routes were not
read are named before the findings and in the summary, and the JSON reads
``complete: false``; the exit code does not change.

Exit codes:

- 0: no finding that fails (limitations do not count, a missing JavaScript runtime or TypeScript included), or
  with ``--base`` or ``--pushed`` none that fails;
- 1: findings, other than missing symbols whose name the code never held;
- 2: the check could not run (interpreter older than the backend's, a git
  failure, a config error, an analyzer error, nothing to check) or the
  report is incomplete (a diagnostic: a file could not be read, a doc or a
  backend file could not be decoded or parsed; a code file the docs check
  reads leniently is a limitation instead; or, for the full check of an app with ``source = "capture"``, the
  route table is missing or git does not track it), whether or not there are
  findings, because an incomplete report can hide findings.

No GitHub workflow commands (``::error``) are printed: messages quote doc
text, which a pull request controls, so every line is ``terminal.printable``.
"""

from __future__ import annotations

import argparse
import dataclasses
import os
import sys
import traceback
from collections.abc import Sequence
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING, TextIO, cast

from stack_intel import (
    analysis_runtime,
    doc_presenters,
    doc_queries,
    presenters,
    problems,
    repo_files,
    timings,
)
from stack_intel.analysis_runtime import AnalysisRuntime
from stack_intel.config import ConfigFile, NotConfigured, load_config
from stack_intel.doc_rules import matches_any
from stack_intel.terminal import printable

if TYPE_CHECKING:
    from stack_intel.cli import Context
    from stack_intel.config import Config
    from stack_intel.doc_refs import DocReport

EXIT_OK = 0
EXIT_FINDINGS = 1
EXIT_CANNOT_RUN = 2

PROG = "doc-check"


def add_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--json", action="store_true", help="print the result as one JSON document")
    scope = parser.add_mutually_exclusive_group()
    scope.add_argument(
        "--pushed",
        action="store_true",
        help="check what HEAD holds and fail only on what no remote branch had (the pre-push hook)",
    )
    scope.add_argument(
        "--base",
        metavar="REV",
        help="fail only on what the change brought since this branch forked from REV",
    )
    scope.add_argument(
        "--files",
        nargs="+",
        metavar="PATH",
        help="check only these docs and agent files (paths from the current directory, or absolute)",
    )
    parser.add_argument(
        "--timings", action="store_true", help="print the wall time of each phase to standard error at the end"
    )


def _count(number: int, noun: str) -> str:
    return f"{number} {noun}" + ("" if number == 1 else "s")


@dataclass(frozen=True)
class Checked:
    result: doc_queries.DocCheck
    skipped: tuple[str, ...] = ()


@dataclass(frozen=True)
class CannotRun:
    message: str
    exc: BaseException | None = None


# The references that are not checked, by status: one plain label each, in the order the breakdown lists them.
# An unchecked ``ok`` is a symbol the check found but whose verdict it does not rest on.
_UNCHECKED_LABELS = {
    "not_checked": ("could not be checked (reason in --json)",) * 2,
    "unresolved": (
        "mention not found in this repository (not proven missing)",
        "mentions not found in this repository (not proven missing)",
    ),
    "skipped": (
        "skipped by design (external links, placeholders, examples, commands for another directory or project)",
    )
    * 2,
    "historical": (
        "in history or proposal text (changelogs, records of past work, superseded ADRs, options an ADR considered)",
    )
    * 2,
    "ignored": ("ignored by config",) * 2,
    "ok": ("name found in the code", "names found in the code"),
}


_HOME_HINT = " (map one with [docs.home_paths])"


def references_text(result: doc_queries.DocCheck, *, breakdown: bool = False) -> str:
    """``8 references, 6 checked, 1 could not be checked``: the last clause counts the ``not_checked`` ones and is
    left out when there are none. ``breakdown``: every status of the references not checked, in plain words.
    """
    text = f"{_count(result.reference_count, 'reference')}, {result.checked_count} checked"
    if not breakdown:
        could_not = result.unchecked.get("not_checked", 0)
        return f"{text}, {could_not} could not be checked" if could_not else text
    rest = sorted(status for status in result.unchecked if status not in _UNCHECKED_LABELS)
    parts = []
    outside = result.home_outside
    for status in (*_UNCHECKED_LABELS, *rest):
        if number := result.unchecked.get(status):
            one, many = _UNCHECKED_LABELS.get(status, ((name := status.replace("_", " ")), name))
            parts.append(f"{number} {one if number == 1 else many}")
    if outside:
        parts.append(f"{outside} ~/ {'path' if outside == 1 else 'paths'} outside the repository{_HOME_HINT}")
    return f"{text}; the others: {', '.join(parts)}" if parts else text


def summary(result: doc_queries.DocCheck, *, compared: bool = False) -> str:
    """``compared``: a base was read, so the lines before this one already say what does not fail."""
    findings = _count(len(result.findings), "finding")
    if not compared and (passing := sum(not f.fails for f in result.findings)):
        findings += f" ({passing} {'does' if passing == 1 else 'do'} not fail the check)"
    references = references_text(result)
    covered = result.agent_files
    state = "" if result.complete else "; INCOMPLETE"
    if result.unread_routes:
        state += f"; {_count(result.unread_routes, 'route reference')} NOT CHECKED"
    defaults = f"; {_count(result.default_rule_docs, 'doc')} under default rules" if result.default_rule_docs else ""
    defaults += f"; {result.in_records} passed as records of past work" if result.in_records else ""
    defaults += f"; {_count(len(result.notes), 'note')}" if result.notes else ""
    if not result.docs_configured:
        files = _count(covered.files, "agent file")
        return f"{PROG}: {findings} in {files} ({references}){defaults}{state}; docs not configured"
    docs = _count(result.doc_count, "doc")
    agents = ""
    if covered.files:
        docs += f" and {_count(covered.files, 'agent file')}"
        agents = f"; in agent files: {_count(covered.references, 'reference')}, {_count(covered.findings, 'finding')}"
    return f"{PROG}: {findings} in {docs} ({references}){agents}{defaults}{state}"


def repo_relative(paths: Sequence[str], repo_root: Path, cwd: Path) -> list[str]:
    """``--files`` values as repo-relative POSIX paths. A relative one is
    taken from ``cwd``; one outside the repository becomes its absolute path,
    which names no doc (the check says so), whatever doc of the repository
    its relative spelling would have named.
    """
    root = Path(os.path.realpath(repo_root))
    found: list[str] = []
    for raw in paths:
        path = Path(os.path.abspath(cwd / raw))  # noqa: PTH100 -- `resolve` would follow links
        # The directory is resolved, the name is not: a symlinked doc is checked under its own path.
        resolved = Path(os.path.realpath(path.parent)) / path.name
        found.append(resolved.relative_to(root).as_posix() if resolved.is_relative_to(root) else str(path))
    return list(dict.fromkeys(found))


def _absent_route_table_fails(runtime: AnalysisRuntime, result: doc_queries.DocCheck) -> doc_queries.DocCheck:
    """``result`` with the limitation saying a captured app has no route table a checkout of the commit
    holds turned into a diagnostic, which makes it incomplete. Only the full check does this: ``--files``
    and the hooks run on uncommitted work, and a stale table stays a limitation because
    ``capture --check`` gates it in CI.
    """
    from stack_intel import app_routes

    backend = runtime.config().backend
    if backend is None or backend.source != "capture" or backend.capture is None:
        return result
    file = backend.capture.file
    absent = next((lim for lim in result.limitations if app_routes.is_absent_table(lim, file)), None)
    if absent is None:
        return result
    fix = cast("str", absent["fix"])
    diagnostic = problems.diagnostic(
        problems.ROUTES_CAPTURE_ABSENT,
        stage=cast("str", absent["stage"]),
        step="read route capture",
        file=None,
        message=f"{cast('str', absent['message']).removesuffix(f': {fix}')}, so no route mention was checked",
        fix=fix,
    )
    # The diagnostic says why, so the line about unread routes only names it; other reasons stay as they are.
    own = (absent["message"], problems.ROUTES_CAPTURE_STALE)
    reasons = ("the route capture is not in the commit" if r in own else r for r in result.unread_reasons)
    return dataclasses.replace(
        result,
        complete=False,
        diagnostics=[*result.diagnostics, dict(diagnostic.as_diagnostic())],
        unread_reasons=tuple(dict.fromkeys(reasons)),
        limitations=[lim for lim in result.limitations if lim is not absent],
    )


def empty_scope(runtime: AnalysisRuntime, config: Config, report: DocReport) -> tuple[str, str] | None:
    """What is wrong and the fix, when ``[docs] scope`` names files and matches none."""
    scope = () if config.docs is None else config.docs.scope
    # The report also lists the agent files, which are checked whatever the scope says.
    if not scope or any(matches_any(doc, scope) for doc in report.docs):
        return None
    fix = "correct [docs] scope"
    if runtime.analyzers.list_repo_files(runtime.repo_root).uninitialized_submodules:
        fix += ", or check the submodules out (git submodule update --init --recursive)"
    # Without agent files there is nothing left to check once the scope is gone.
    if report.docs:
        fix += "; to check the agent files alone, remove scope, route_prefixes and [docs.reachability]"
    return f"[docs] scope matches no file ({', '.join(scope)}), so no doc was checked", fix


def _empty_scope_fails(
    runtime: AnalysisRuntime, report: DocReport, result: doc_queries.DocCheck
) -> doc_queries.DocCheck:
    """``result``, incomplete when the scope matches no file; what the agent files were found to say stays."""
    if (empty := empty_scope(runtime, runtime.config(PROG), report)) is None:
        return result
    message, fix = empty
    diagnostic = problems.diagnostic(
        "docs_scope_empty", stage="docs check", step="list docs", file=None, message=message, fix=fix
    )
    return dataclasses.replace(
        result, complete=False, diagnostics=[*result.diagnostics, dict(diagnostic.as_diagnostic())]
    )


def _name_empty_patterns(
    runtime: AnalysisRuntime, config: Config, report: DocReport, result: doc_queries.DocCheck
) -> doc_queries.DocCheck:
    """``result`` with a note for each ``[docs] scope`` pattern that matches no file, unless they all match none, which
    ``_empty_scope_fails`` says. A note only: a pattern may be there for files to come.
    """
    scope = tuple(dict.fromkeys(() if config.docs is None else config.docs.scope))
    empty = [pattern for pattern in scope if not any(matches_any(doc, (pattern,)) for doc in report.docs)]
    if not empty or len(empty) == len(scope):
        return result
    absent = runtime.analyzers.list_repo_files(runtime.repo_root).uninitialized_submodules
    notes = []
    for pattern in empty:
        note = f"[docs] scope pattern matches no file git sees, so nothing is checked by it: {pattern}"
        if any(pattern.startswith(f"{sub}/") for sub in absent):
            note += " (its submodule is not checked out: git submodule update --init --recursive)"
        notes.append(note)
    return dataclasses.replace(result, notes=[*result.notes, *notes])


def evaluate(
    runtime: AnalysisRuntime, files: Sequence[str] | None = None, *, at_base: bool = False
) -> Checked | CannotRun:
    """Run the check and return its result as data, or why it could not run. ``at_base``: the checkout a change
    started from, whose findings are only compared with: no removal is searched for, and having nothing to check
    is no finding.
    """
    try:
        if not runtime.runtime_compatible():
            running, required = runtime.runtime_versions()
            return CannotRun(
                f"Python {running} is older than the backend's {required}; the backend's sources do not "
                f"parse on it, so routes and symbols would be missed. Run with Python >={required}."
            )
        config_path: str | None = None
        with repo_files.one_listing():
            try:
                # A check of named files prints findings only, which hold nothing of a removal hint.
                if at_base:
                    found = runtime.get_doc_report(hints=False, history_for=lambda _draft: False)
                elif files is None:
                    found = runtime.get_doc_report(never_held=True)
                else:
                    found = runtime.get_doc_report(files, hints=False, never_held=True)
                report = found.report
            except NotConfigured as exc:
                if exc.tables != ("docs",):
                    raise
                report, config_path = None, exc.config
            with timings.span("agent report"):
                agents = runtime.get_agent_report()
        skipped: tuple[str, ...] = ()
        if files is not None:
            named = set(files)
            agents = dataclasses.replace(
                agents,
                findings=[finding for finding in agents.findings if finding.file in named],
                files=tuple(file for file in agents.files if file in named),
            )
            skipped_names: list[str] = []
            for name in files:
                generated = () if report is None else [reference.doc for reference in report.file_references]
                if name not in agents.files and (report is None or name not in report.docs) and name not in generated:
                    skipped_names.append(name)
            skipped = tuple(skipped_names)
        elif report is None and not agents.files and not at_base:
            return CannotRun(f"{config_path} has no [docs] table and there are no agent files to check")
        result = doc_queries.doc_check(report, agents.findings, config_path=config_path, agent_files=agents.files)
        if files is None:
            result = _absent_route_table_fails(runtime, result)
            if report is not None:
                result = _empty_scope_fails(runtime, report, result)
                result = _name_empty_patterns(runtime, runtime.config(PROG), report, result)
        return Checked(result, skipped)
    except analysis_runtime.AnalysisFailed as exc:
        return CannotRun(exc.message)
    except Exception as exc:  # noqa: BLE001 -- a bug in the check, not drift: fail and name it
        return CannotRun(f"internal error: {type(exc).__name__}: {exc}", exc)


def check(
    runtime: AnalysisRuntime,
    out: TextIO,
    err: TextIO,
    *,
    as_json: bool = False,
    files: Sequence[str] | None = None,
    base: str | None = None,
    pushed: tuple[Path, str | None] | None = None,
) -> int:
    """Run the check on ``runtime``'s checkout and print it; returns the exit
    code. ``files``: the repo-relative docs and agent files to check, None for all.
    ``base``: the revision whose findings do not fail it (``doc_compare``). ``pushed``: with ``--pushed``, the
    repository whose remote branches hold what does not fail it, and its ``HEAD`` as read before the check, None
    where none was sure.
    """
    checked = evaluate(runtime, files)
    if isinstance(checked, CannotRun):
        print(printable(f"{PROG}: {checked.message}"), file=err)
        if checked.exc is not None:
            traceback.print_exception(checked.exc, file=err)
        return EXIT_CANNOT_RUN
    for name in checked.skipped:
        print(printable(f"{PROG}: {name} is not a checked doc or agent file; skipped"), file=err)
    result = checked.result
    compared = None
    # With no finding there is nothing a base could excuse, so none is looked up.
    if (base is not None or pushed is not None) and result.findings:
        from stack_intel import doc_compare

        with timings.span("base"):
            if pushed is not None:
                compared = doc_compare.against_pushed(result.findings, runtime, *pushed)
            elif base is not None:
                compared = doc_compare.against(result.findings, runtime, base)
    flag = "--base" if pushed is None else "--pushed"
    said = [] if compared is None else doc_presenters.compared_notes(compared, flag)
    if as_json:
        body = doc_presenters.doc_check(result, compared)
        print(presenters.envelope(body, "json", stale=False, analysis=result.analysis), file=out)
        for line in said:
            print(line, file=err)
    else:
        failing = result.findings if compared is None else list(compared.failing)
        findings, notes = doc_presenters.doc_check_lines(dataclasses.replace(result, findings=failing))
        if compared is not None:
            # What fails comes first, with or without a sign, so none of it is under the heading.
            findings += doc_presenters.passing_lines(compared)
        elif 0 < (evidenced := sum(f.evidence for f in failing)) < len(findings):
            findings.insert(evidenced, doc_presenters.UNSEEN_HEADING)
        if unread := doc_presenters.unread_routes_line(result):
            print(printable(f"{PROG}: {unread}"), file=err)
        for line in findings:
            print(line, file=out)
        for line in [*(printable(note) for note in result.notes), *notes, *said]:
            print(line, file=err)
    print(summary(result, compared=compared is not None and compared.base is not None), file=err)
    if not result.complete:
        return EXIT_CANNOT_RUN
    failing = [f for f in result.findings if f.fails] if compared is None else compared.failing
    return EXIT_FINDINGS if failing else EXIT_OK


def run(args: argparse.Namespace, context: Context) -> int:
    return _run_at(args, context.repo_root, args.config)


def run_pushed(args: argparse.Namespace, repo_root: Path) -> int:
    """``--pushed``: ``HEAD``'s config, docs and code. Raises ``ConfigError`` as a plain run does."""
    from stack_intel import pushed_copy

    def at(root: Path, config: Path | None, head: str | None) -> int:
        pushed_copy.link_interpreter(repo_root, root, load_config(root, config))
        return _run_at(args, root, config, pushed=(repo_root, head))

    return pushed_copy.run_on_head(repo_root, args.config, PROG, at)


def _run_at(
    args: argparse.Namespace, repo_root: Path, config: Path | None, pushed: tuple[Path, str | None] | None = None
) -> int:
    if args.base is not None and args.base.startswith("-"):
        sys.stderr.write(f"{PROG}: --base {args.base!r} is not a revision\n")
        return EXIT_CANNOT_RUN
    config_file = ConfigFile.locate(repo_root, config)
    runtime = AnalysisRuntime(repo_root, config_file, [])
    files = None if args.files is None else repo_relative(args.files, repo_root, Path.cwd())
    run_check = partial(
        check, runtime, sys.stdout, sys.stderr, as_json=args.json, files=files, base=args.base, pushed=pushed
    )
    if not args.timings:
        return run_check()
    timings.enable()
    try:
        return run_check()
    finally:
        timings.report(sys.stderr)
