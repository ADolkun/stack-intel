"""History roles over a real git repository: a history or proposal section
passes what fails or resolves nowhere as ``historical``, and a name git shows
removed gets the removing commit as a hint, never a failing status.
"""

from __future__ import annotations

import dataclasses
import subprocess
import textwrap
from pathlib import Path
from typing import Any

import pytest
from doc_config import doc_config
from fixture_repo import git_init, hermetic_git
from test_doc_refs import PAGES, ROUTES, UNMOUNTED

from stack_intel import doc_fixes, doc_refs, git_history
from stack_intel.doc_refs import DocIndex
from stack_intel.doc_rules import BROKEN_STATUSES
from stack_intel.repo_files import list_repo_files


def _git(root: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=root, check=True, capture_output=True, text=True).stdout.strip()


def _write(root: Path, files: dict[str, str]) -> None:
    for rel, text in files.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(textwrap.dedent(text).lstrip("\n"), encoding="utf-8")


def _commit(root: Path, message: str) -> str:
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", message)
    return _git(root, "log", "-1", "--format=%h")


@dataclasses.dataclass
class Repo:
    root: Path
    removal: str


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Repo:
    """``widgetly``: a first commit defines ``fetch_report_rows`` and
    ``app/legacy.py``; a second removes the function and deletes the file.
    """
    hermetic_git(monkeypatch, tmp_path / "home")
    root = git_init(tmp_path / "widgetly")
    reports = "def fetch_report_rows(day):\n    return [day]\n\n\ndef kept_report(day):\n    return [day]\n"
    _write(
        root,
        {
            "app/__init__.py": "",
            "app/reports.py": reports,
            "app/legacy.py": "OLD = 1\n",
            "Makefile": "run:\n\tpython -m app\n",
        },
    )
    _commit(root, "first")
    _write(root, {"app/reports.py": "def kept_report(day):\n    return [day]\n"})
    (root / "app" / "legacy.py").unlink()
    return Repo(root, _commit(root, "remove helpers"))


def _report(root: Path, docs: dict[str, str], **kw: Any) -> doc_refs.DocReport:
    _write(root, docs)
    config = doc_config({"reachability": None, "rules": kw.pop("rules", [])})
    if agent_files := kw.pop("agent_files", None):
        config = dataclasses.replace(config, agent_files=frozenset(agent_files))
    return DocIndex(root).report(
        list_repo_files(root), ROUTES, UNMOUNTED, [], [], frontend_available=True, config=config, pages=PAGES
    )


def _refs(report: doc_refs.DocReport, doc: str) -> dict[str, tuple[str, str | None, str | None]]:
    return {ref.text: (ref.status, ref.detail, ref.fix) for ref in report.docs[doc].references}


HOWTO = "docs/howto.md"
SHOWN = "git shows a definition of fetch_report_rows removed in "
MENTION = "Call `fetch_report_rows` for a day.\n"


def test_a_removed_name_in_a_how_to_stays_unresolved_with_the_removing_commit_as_a_hint(repo: Repo) -> None:
    status, _, fix = _refs(_report(repo.root, {HOWTO: MENTION}), HOWTO)["fetch_report_rows"]
    assert status == "unresolved"
    assert fix == f"git shows a definition of fetch_report_rows removed in {repo.removal}"


def test_the_same_mention_in_a_superseded_adr_is_historical_with_the_removing_commit(repo: Repo) -> None:
    doc = "docs/adr/0001-reports.md"
    text = f"# 0001. Reports\n\n- Status: Superseded by 0002\n\n{MENTION}"
    status, detail, _ = _refs(_report(repo.root, {doc: text}), doc)["fetch_report_rows"]
    assert (status, detail) == ("historical", f"{SHOWN}{repo.removal}; an ADR whose status is superseded")


def test_a_never_defined_name_gets_no_hint(repo: Repo) -> None:
    status, _, fix = _refs(_report(repo.root, {HOWTO: "Call `never_defined_rows` first.\n"}), HOWTO)[
        "never_defined_rows"
    ]
    assert (status, fix) == ("unresolved", None)


def test_a_removed_name_in_an_agent_file_stays_unresolved(repo: Repo) -> None:
    report = _report(repo.root, {"AGENTS.md": MENTION}, agent_files={"AGENTS.md"})
    assert _refs(report, "AGENTS.md")["fetch_report_rows"][0] == "unresolved"


ACCEPTED = """
# 0002. Reports are computed on read

- Status: Accepted

## Context

Reports were cached by `fetch_report_rows`. `NeverDefinedHelper` was proposed once.

## Considered options

A `NeverWrittenStore` class, or `old_cache_rows()`.

## Decision

Nothing calls `fetch_report_rows` or `NeverDefinedHelper` any more.
"""


def test_an_accepted_adr_is_history_in_its_context_and_options_and_current_in_its_decision(repo: Repo) -> None:
    doc = "docs/adr/0002-reports.md"
    rows = [
        (ref.line, ref.text, ref.status, ref.detail) for ref in _report(repo.root, {doc: ACCEPTED}).docs[doc].references
    ]
    context = {row[1]: row[2:] for row in rows if row[0] == 7}
    options = {row[1]: row[2:] for row in rows if row[0] == 11}
    decision = {row[1]: row[2] for row in rows if row[0] == 15}
    assert context["fetch_report_rows"] == ("historical", f"{SHOWN}{repo.removal}; a history section")
    assert context["NeverDefinedHelper"] == ("historical", "a history section")
    assert options["NeverWrittenStore"] == ("historical", "an option the ADR considered")
    assert options["old_cache_rows()"][0] == "historical"
    assert decision == {"fetch_report_rows": "unresolved", "NeverDefinedHelper": "missing"}


SUPERSEDED = """
# 0001. Legacy module

- Status: Superseded by 0002

The code lives in `app/legacy.py`, documented in [the guide](missing-guide.md).

Route `GET /health/legacy-check` and `make old-target` ran it.
"""


def test_a_superseded_adr_is_history_except_for_its_links(repo: Repo) -> None:
    doc = "docs/adr/0001-legacy.md"
    found = _refs(_report(repo.root, {doc: SUPERSEDED}), doc)
    assert found["app/legacy.py"][:2] == ("historical", "an ADR whose status is superseded")
    assert found["missing-guide.md"][0] == "missing"
    assert found["GET /health/legacy-check"][0] == "historical"
    assert found["make old-target"][0] == "historical"


def test_no_history_role_makes_a_current_reference_fail_that_did_not(repo: Repo) -> None:
    doc = "docs/adr/0003-x.md"
    text = "# 0003\n\n- Status: Accepted\n\n## Decision\n\nCall `kept_report` from `app/reports.py`.\n"
    report = _report(repo.root, {doc: text})
    assert not [ref for ref in report.docs[doc].references if ref.status in BROKEN_STATUSES]


BODY = "Run `make migrate-db`, edit `app/env.py`, call `ApplyPending()`.\n"


@pytest.mark.parametrize(
    "text",
    [
        "# Guide\n\n## Database migrations\n\n" + BODY,
        "# Migrating to v3\n\n## The new API\n\n" + BODY,
        "# Guide\n\n## Upgrading dependencies\n\n" + BODY,
        "# Guide\n\n## Deprecation policy\n\n" + BODY,
        "# Contributing\n\n## Updating the changelog\n\n" + BODY,
        "---\nstatus: new\n---\n\n# CLI\n\n## Options\n\n" + BODY,
        "# Widgetly\n\n**Status:** beta\n\n## Background\n\n" + BODY,
        "# Ops\n\n## Cleaning up removed workers\n\n" + BODY,
    ],
)
def test_a_heading_that_only_mentions_history_keeps_its_section_current(repo: Repo, text: str) -> None:
    doc = "docs/guide.md"
    statuses = {ref.text: ref.status for ref in _report(repo.root, {doc: text}).docs[doc].references}
    assert statuses == dict.fromkeys(("make migrate-db", "app/env.py", "ApplyPending()"), "missing")


HISTORY_DOC = "# Guide\n\n## Breaking changes\n\n### 0.1.0\n\n" + BODY


def test_a_rule_covering_a_doc_restores_full_checks_in_its_history_sections(repo: Repo) -> None:
    doc = "docs/guide.md"
    unruled = {ref.text: ref.status for ref in _report(repo.root, {doc: HISTORY_DOC}).docs[doc].references}
    assert set(unruled.values()) == {"historical"}
    rule = {"paths": [doc], "checks": ["links", "paths", "symbols", "commands", "routes"], "reason": "check in full"}
    ruled = {ref.text: ref.status for ref in _report(repo.root, {doc: HISTORY_DOC}, rules=[rule]).docs[doc].references}
    assert set(ruled.values()) == {"missing"}


def test_an_agent_file_has_no_history_sections(repo: Repo) -> None:
    report = _report(repo.root, {"AGENTS.md": HISTORY_DOC}, agent_files={"AGENTS.md"})
    statuses = {ref.text: ref.status for ref in report.docs["AGENTS.md"].references}
    assert statuses["make migrate-db"] == "missing"
    assert statuses["app/env.py"] == "missing"


def test_a_failing_name_after_a_cut_short_hint_at_the_same_head_gets_the_cold_fix(
    repo: Repo, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The hint search runs out before it starts and marks every group; a fix
    for a name that fails later at the same HEAD still searches them.
    """
    failing = {HOWTO: "Call `fetch_report_rows()` for a day.\n"}
    monkeypatch.setattr(git_history, "history_cache_dir", lambda root: tmp_path / "cold")
    cold = _refs(_report(repo.root, failing), HOWTO)["fetch_report_rows()"]
    monkeypatch.setattr(git_history, "history_cache_dir", lambda root: tmp_path / "warm")
    with monkeypatch.context() as patch:
        patch.setattr(doc_fixes, "_HINT_SECONDS", 0.0)
        assert _refs(_report(repo.root, {HOWTO: MENTION}), HOWTO)["fetch_report_rows"][2] is None
    warm = _refs(_report(repo.root, failing), HOWTO)["fetch_report_rows()"]
    assert warm == cold
    assert cold[0] == "missing"
    assert str(cold[2]).startswith(f"removed in {repo.removal}")
