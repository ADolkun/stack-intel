"""``doc-check --base``: which of a check's findings a change fails for.

A finding is the base's when the commit the branch forked from reports it too, by file, kind and text; the
line and the status are left out, so a moved line stays the same finding. That commit is checked out beside
the cache, with its history, and checked with this change's config and this release, so that neither a new
rule nor a wider scope is taken for something the change brought. An ignore entry that matches nothing is the
base's only where its text also stands in the base's own config file.

Of the others, a name (``doc_impact.NAME_KINDS``) fails only where ``doc-impact --base`` fails for it
(`doc_impact.Impact.fails`: broken, on a line the change did not write), and an ``applyTo`` glob that matches
no file does not fail. Everything else fails. Where the base cannot be read, every finding fails, with the reason.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from stack_intel import agent_files, doc_impact, pushed_copy, ts_bridge
from stack_intel.analysis_runtime import AnalysisRuntime
from stack_intel.config import ConfigFile
from stack_intel.doc_check import CannotRun, evaluate

if TYPE_CHECKING:
    from stack_intel.doc_report import Finding

# What stops ``doc-impact`` from saying which names the change broke.
_BLIND = frozenset({"history_unavailable", "analysis_unavailable"})


@dataclass(frozen=True)
class Compared:
    """``base``: the commit compared with, None when none could be read. ``failing`` and ``passing``: the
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
    held: frozenset[tuple[str, str, str]]
    config: str
    notes: tuple[str, ...]


class _Unread(Exception):
    """Why the base could not be read."""


def _key(found: Finding) -> tuple[str, str, str]:
    # The report names the config by where it lies from the checkout, which differs at the base; the message
    # of an ignore finding says which entry it is on both sides.
    return (found.message if found.kind == "ignore" else found.file), found.kind, found.text


def against(findings: Sequence[Finding], runtime: AnalysisRuntime, rev: str) -> Compared:
    """``findings``, those of ``runtime``'s checkout, against where its branch forked from ``rev``."""
    try:
        base = _read_base(runtime, rev)
        new = [f for f in findings if _key(f) not in base.held or (f.kind == "ignore" and f.text not in base.config)]
        broken, notes = _broken_names(runtime, base.commit, new)
    except _Unread as exc:
        return Compared(None, tuple(findings), notes=(f"every finding counts: {exc}",))

    def passes(found: Finding) -> bool:
        if found.kind in doc_impact.NAME_KINDS:
            return (found.file, found.line, found.kind, found.text) not in broken
        return agent_files.is_unmatched_apply_to(found)

    passing = tuple(filter(passes, new))
    failing = tuple(f for f in new if f not in passing)
    return Compared(base.commit, failing, passing, len(findings) - len(new), (*base.notes, *notes))


def _read_base(runtime: AnalysisRuntime, rev: str) -> _Base:
    """What the commit ``HEAD`` forked from ``rev`` is found to say."""
    repo_root, config_file = runtime.repo_root, runtime.config_file
    scope, missing = doc_impact.resolve_scope(repo_root, "base", rev)
    commit = None if scope is None else scope.base
    if commit is None:
        raise _Unread(missing["message"] if missing else f"no commit of {rev!r} was found")
    try:
        with pushed_copy.of_commit(repo_root, commit) as root:
            pushed_copy.link_interpreter(repo_root, root, runtime.config())
            shared = ConfigFile(config_file.path, config_file.display)
            # A version manager's pin is often ignored by git, so no copy holds it.
            with ts_bridge.probing_in(repo_root):
                checked = evaluate(AnalysisRuntime(root, shared, []), at_base=True)
            own = _own_config(root, repo_root, config_file.path)
    except pushed_copy.CopyFailed as exc:
        raise _Unread(str(exc)) from exc
    if isinstance(checked, CannotRun):
        raise _Unread(f"the check of {commit[:12]} could not run: {checked.message}")
    result = checked.result
    notes = ()
    if not result.complete:
        why = "; ".join(str(d.get("message")) for d in result.diagnostics)
        notes = (f"the base {commit[:12]} was read incomplete ({why}), so what it did not report counts as new",)
    return _Base(commit, frozenset(map(_key, result.findings)), own, notes)


def _own_config(root: Path, repo_root: Path, config: Path) -> str:
    """The config file as the checkout at ``root`` holds it, empty where it holds none."""
    inside = repo_root.resolve()
    if not config.is_relative_to(inside):
        return ""
    try:
        return (root / config.relative_to(inside)).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""


def _broken_names(
    runtime: AnalysisRuntime, base: str, new: Sequence[Finding]
) -> tuple[frozenset[tuple[str, int, str, str]], tuple[str, ...]]:
    """``(file, line, kind, text)`` of the names ``doc-impact --base`` fails for, and what it could not see."""
    if not any(f.kind in doc_impact.NAME_KINDS for f in new):
        return frozenset(), ()
    head = doc_impact.RuntimeHead(runtime.repo_root, None, whole_reads=True, runtime=runtime)
    report = doc_impact.analyze(runtime.repo_root, runtime.config(), "base", base, head, base_commit=base, focus=True)
    if blind := next((note for note in report.limitations if note["kind"] in _BLIND), None):
        raise _Unread(blind["message"])
    broken = frozenset((i.doc, i.line, i.kind, i.text) for i in report.impacts if i.fails)
    return broken, tuple(f"{note['kind']}: {note['message']}" for note in report.limitations)
