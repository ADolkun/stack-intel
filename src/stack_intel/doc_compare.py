"""``doc-check --base`` and ``--pushed``: which of a check's findings a change fails for.

A finding is the base's when the commit the branch forked from reports it too, by file, kind and text, and
for an agent file, a region and a command by its message; the line and the status are left out, so a moved line
stays the same finding. Where the branch and ``REV`` merged each other there are several such commits, and what
any of them reports is old. Each is checked out beside the cache, with its history, and checked with this
change's config and this release, so that neither a new rule nor a wider scope is taken for something the
change brought. An ignore entry that matches nothing is the base's only where the base's own config file holds
the entry.

``--pushed`` compares in the same way with the newest commits under ``HEAD`` that a remote branch holds, one per
merged side. The repository pushed from knows its remotes, and the copy the check may have read does not.

Of the others, a name (``doc_impact.NAME_KINDS``) fails only where ``doc-impact --base`` fails for it
(`doc_impact.Impact.fails`), and an ``applyTo`` glob that matches
no file does not fail. Everything else fails. Where the base cannot be read, every finding counts, with the reason.
A finding whose own ``fails`` is false never fails.
"""

from __future__ import annotations

import os
import re
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from stack_intel import agent_files, doc_impact, git_history, pushed_copy, ts_bridge
from stack_intel.analysis_runtime import AnalysisRuntime
from stack_intel.config import ConfigError, ConfigFile, parse_config
from stack_intel.doc_check import CannotRun, evaluate
from stack_intel.doc_refs import unused_ignore_message

if TYPE_CHECKING:
    from stack_intel.doc_report import Finding

# What stops ``doc-impact`` from saying which names the change broke.
_BLIND = frozenset({"history_unavailable", "analysis_unavailable"})
# An agent file's or a region's text is a label many faults share, and a command's leaves out where it runs.
_TOLD_BY_MESSAGE = frozenset({"agent", "region", "command"})
_PLACE = re.compile(r"\b(line|column) \d+|\d+(?= characters)")


@dataclass(frozen=True)
class Compared:
    """``base``: the commit compared with, the first of several, None when none could be read. ``failing`` and ``passing``: the
    findings the base did not have; ``older``: how many it had. ``notes``: what the comparison could not see.
    """

    base: str | None
    failing: tuple[Finding, ...]
    passing: tuple[Finding, ...] = ()
    older: int = 0
    notes: tuple[str, ...] = ()

    @property
    def new(self) -> list[Finding]:
        return sorted((*self.failing, *self.passing), key=lambda f: (f.file, f.line, f.kind, f.text))


@dataclass(frozen=True)
class _Base:
    commit: str
    held: frozenset[tuple[str, ...]]
    notes: tuple[str, ...]


class _Unread(Exception):
    """Why the base could not be read."""


def _key(found: Finding) -> tuple[str, ...]:
    # The report names the config by where it lies from the checkout, which differs at the base; the message
    # of an ignore finding says which entry it is on both sides.
    if found.kind == "ignore":
        return found.message, found.kind, found.text
    # A line or a length a message names changes while the fault stays.
    said = _PLACE.sub(r"\1", found.message) if found.kind in _TOLD_BY_MESSAGE else ""
    return found.file, found.kind, found.text, said


def against(findings: Sequence[Finding], runtime: AnalysisRuntime, rev: str) -> Compared:
    """``findings``, those of ``runtime``'s checkout, against where its branch forked from ``rev``."""
    try:
        return _compare(findings, runtime, runtime.repo_root, _forks(runtime.repo_root, rev))
    except _Unread as exc:
        return _every(findings, exc)


def against_pushed(findings: Sequence[Finding], runtime: AnalysisRuntime, source: Path, head: str | None) -> Compared:
    """``findings``, those of ``runtime``'s checkout of ``source``, against what the remote branches of ``source``
    hold of ``head``, the commit read before the check; None where no ``HEAD`` was sure.
    """
    try:
        with pushed_copy.at_head(source) as now:
            compared = _against_held(findings, runtime, source, head or now)
            # The work tree checked in place follows HEAD, so the findings and the bases read from it are another
            # commit's once it moved. A copy keeps the commit it was made of.
            if runtime.repo_root == source and git_history.head_commit(source) != head:
                return _every(findings, "HEAD moved while the check ran")
            return compared
    except (_Unread, pushed_copy.CopyFailed) as exc:
        return _every(findings, exc)


def _against_held(findings: Sequence[Finding], runtime: AnalysisRuntime, source: Path, head: str) -> Compared:
    commits = git_history.pushed_bases(source, head)
    if not commits:
        why = git_history.PUSHED_UNLISTED if commits is None else "no remote branch to compare the push with"
        return _every(findings, why)
    # A copy holds `head`, and so does a clean work tree; where it was checked with work beside it, the work is
    # new against `head` too.
    if commits == [head] and (runtime.repo_root != source or pushed_copy.work_tree_is_head(source)):
        return Compared(head, (), older=len(findings))
    return _compare(findings, runtime, source, commits)


def _never_fails(found: Finding) -> bool:
    """A finding may say that it fails no check, and then no comparison makes it fail one."""
    return not getattr(found, "fails", True)


def _every(findings: Sequence[Finding], why: Exception | str) -> Compared:
    passing = tuple(filter(_never_fails, findings))
    failing = tuple(f for f in findings if f not in passing)
    return Compared(None, failing, passing, notes=(f"every finding counts: {why}",))


def _compare(findings: Sequence[Finding], runtime: AnalysisRuntime, source: Path, commits: Sequence[str]) -> Compared:
    """``findings`` against ``commits``, the bases, checked out from the repository ``source``."""
    bases = _read_bases(runtime, source, commits, findings)
    new = [f for f in findings if all(_key(f) not in base.held for base in bases)]
    broken, notes = _broken_names(runtime, [base.commit for base in bases], new)

    def passes(found: Finding) -> bool:
        if _never_fails(found):
            return True
        if found.kind in doc_impact.NAME_KINDS:
            return (found.file, found.line, found.kind, found.text) not in broken
        return agent_files.is_unmatched_apply_to(found)

    passing = tuple(filter(passes, new))
    failing = tuple(f for f in new if f not in passing)
    said = (*(note for base in bases for note in base.notes), *notes)
    return Compared(bases[0].commit, failing, passing, len(findings) - len(new), said)


def _forks(repo_root: Path, rev: str) -> list[str]:
    """The merge bases of ``rev`` and ``HEAD``, the one ``git merge-base`` gives first."""
    scope, missing = doc_impact.resolve_scope(repo_root, "base", rev)
    first = None if scope is None else scope.base
    if first is None:
        raise _Unread(missing["message"] if missing else f"no commit of {rev!r} was found")
    return [first, *(commit for commit in git_history.merge_bases(repo_root, rev) if commit != first)]


def _read_bases(
    runtime: AnalysisRuntime, source: Path, commits: Sequence[str], findings: Sequence[Finding]
) -> list[_Base]:
    """As many of ``commits`` as it takes to tell which ``findings`` are old."""
    left = set(map(_key, findings))
    bases: list[_Base] = []
    for commit in commits:
        bases.append(_read_base(runtime, source, commit))
        left -= bases[-1].held
        if not left:
            break
    return bases


def _read_base(runtime: AnalysisRuntime, source: Path, commit: str) -> _Base:
    """What ``commit`` is found to say."""
    config_file = runtime.config_file
    try:
        with pushed_copy.of_commit(source, commit) as root:
            pushed_copy.link_interpreter(source, root, runtime.config())
            shared = ConfigFile(config_file.path, config_file.display)
            # A version manager's pin is often ignored by git, so no copy holds it.
            with ts_bridge.probing_in(source):
                checked = evaluate(AnalysisRuntime(root, shared, []), at_base=True)
            own = _own_ignores(root, (runtime.repo_root, source), config_file.path)
    except pushed_copy.CopyFailed as exc:
        raise _Unread(str(exc)) from exc
    if isinstance(checked, CannotRun):
        raise _Unread(f"the check of {commit[:12]} could not run: {checked.message}")
    result = checked.result
    notes = ()
    if not result.complete:
        why = "; ".join(str(d.get("message")) for d in result.diagnostics)
        notes = (f"the base {commit[:12]} was read incomplete ({why}), so what it did not report counts as new",)
    held = frozenset(_key(f) for f in result.findings if f.kind != "ignore" or f.message in own)
    return _Base(commit, held, notes)


def _own_ignores(root: Path, folders: Sequence[Path], config: Path) -> frozenset[str]:
    """The messages the ignore entries of the base's own config would give, unused: the file as the checkout
    at ``root`` holds it, none where the repository holds no config there. ``folders``: what is ``root`` in the
    checkout that was checked and in the repository itself; a config outside the project's folder is read from the
    second where a copy was checked.
    """
    for folder in folders:
        top = git_history.run_git(folder, "rev-parse", "--show-toplevel")
        if top is None or not config.is_relative_to(Path(top.removesuffix("\n")).resolve()):
            continue
        try:
            text = (root / os.path.relpath(config, folder.resolve())).read_text(encoding="utf-8-sig", errors="replace")
            docs = parse_config(text).docs
        except OSError, ConfigError:
            break
        return frozenset(map(unused_ignore_message, docs.ignore if docs is not None else ()))
    return frozenset()


def _broken_names(
    runtime: AnalysisRuntime, bases: Sequence[str], new: Sequence[Finding]
) -> tuple[frozenset[tuple[str, int, str, str]], tuple[str, ...]]:
    """``(file, line, kind, text)`` of the names ``doc-impact --base`` fails for, and what it could not see. A line
    one side brought looks written against a merge base that lacks it, so a name fails where any base says so.
    """
    if not any(f.kind in doc_impact.NAME_KINDS for f in new):
        return frozenset(), ()
    broken: set[tuple[str, int, str, str]] = set()
    notes: dict[str, None] = {}
    for base in bases:
        head = doc_impact.RuntimeHead(runtime.repo_root, None, whole_reads=True, runtime=runtime)
        report = doc_impact.analyze(
            runtime.repo_root, runtime.config(), "base", base, head, base_commit=base, focus=True, gate=True
        )
        if blind := next((note for note in report.limitations if note["kind"] in _BLIND), None):
            raise _Unread(blind["message"])
        broken.update((i.doc, i.line, i.kind, i.text) for i in report.impacts if i.fails)
        notes.update(dict.fromkeys(f"{note['kind']}: {note['message']}" for note in report.limitations))
    return frozenset(broken), tuple(notes)
