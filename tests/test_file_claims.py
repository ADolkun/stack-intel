"""File claims: a doc saying a name is in a file. Only a node id (``path::name``) and "lives in" /
"defined in" / "declared in" can fail, and only on a proof read from the repository; every other
wording, every sentence that may not state where a name is now, and every file that is not exactly
one readable tracked source file is ``not_checked``.
"""

from __future__ import annotations

import dataclasses
import textwrap
from collections.abc import Iterable, Mapping
from pathlib import Path
from typing import Any

import pytest
from doc_config import doc_config
from fake_repo_files import repo_files_on_disk

from stack_intel import doc_queries
from stack_intel import markdown_facts as mf
from stack_intel.doc_refs import DocReport, build_report
from stack_intel.doc_rules import path_variants, split_path_token

SCOPE: dict[str, Any] = {"scope": ["**/*.md"], "reachability": None, "rules": [], "ignore": []}

SOURCES = {
    "app/api/accounts.py": "def list_accounts():\n    return 1\n",
    "app/core/workspace.py": "def resolve_workspace():\n    return 1\n\n\nclass Settings:\n    debug = True\n",
    "app/plugins/connections.py": "class Connections:\n    def sync(self):\n        return 1\n",
    "tests/test_x.py": "def test_y():\n    pass\n",
}
SYMBOLS = [
    {"name": "resolve_workspace", "kind": "function", "container": None, "file": "app/core/workspace.py", "line": 1},
    {"name": "Settings", "kind": "class", "container": None, "file": "app/core/workspace.py", "line": 5},
]


def facts(markdown: str) -> mf.DocFacts:
    return mf.parse_markdown(textwrap.dedent(markdown).lstrip("\n"))


def forms(markdown: str) -> list[tuple[str, str, str]]:
    return [(claim.form, claim.name, claim.path) for claim in facts(markdown).file_claims]


def report(
    tmp_path: Path,
    files: Mapping[str, str],
    *,
    symbols: Iterable[Mapping[str, Any]] = SYMBOLS,
    agents: Iterable[str] = (),
    skill_roots: tuple[str, ...] = (),
    untracked: Iterable[str] = (),
    ignored: Iterable[str] = (),
    ignore: Iterable[Mapping[str, str]] = (),
    rules: Iterable[Mapping[str, Any]] = (),
) -> DocReport:
    for rel, content in files.items():
        path = tmp_path / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(textwrap.dedent(content), encoding="utf-8")
    config = dataclasses.replace(
        doc_config({**SCOPE, "ignore": list(ignore), "rules": list(rules)}),
        agent_files=frozenset(agents),
        skill_roots=skill_roots,
    )
    repo = dataclasses.replace(repo_files_on_disk(tmp_path, untracked=untracked), ignored_paths=frozenset(ignored))
    result = build_report(repo, [], [], [], list(symbols), True, config)
    assert result.complete
    assert result.diagnostics == []
    return result


def claims(
    tmp_path: Path, doc: str, files: Mapping[str, str] | None = None, **kw: Any
) -> list[tuple[str, str, str | None]]:
    result = report(tmp_path, {"docs/a.md": doc, **SOURCES, **(files or {})}, **kw)
    return [(r.text, r.status, r.detail) for r in result.docs["docs/a.md"].references if r.kind == "file_claim"]


def statuses(tmp_path: Path, doc: str, files: Mapping[str, str] | None = None, **kw: Any) -> list[str]:
    return [status for _, status, _ in claims(tmp_path, doc, files, **kw)]


# ── What is read as a claim ──────────────────────────────────────────────


@pytest.mark.parametrize(
    ("markdown", "expected"),
    [
        ("`tests/test_x.py::test_gone`", [("node_id", "test_gone", "tests/test_x.py")]),
        ("`tests/test_x.py::TestB::test_y[case-1]`", [("node_id", "TestB::test_y", "tests/test_x.py")]),
        ("`app/config.py:Settings`", [("node_id", "Settings", "app/config.py")]),
        ("`app/config.py::Settings.debug`", [("node_id", "Settings.debug", "app/config.py")]),
        ("`Settings` lives in `app/config.py`.", [("lives_in", "Settings", "app/config.py")]),
        ("`Settings` lives in **`app/config.py`**.", [("lives_in", "Settings", "app/config.py")]),
        ("`Settings` is defined in `app/config.py`.", [("lives_in", "Settings", "app/config.py")]),
        ("`Settings` declared in `app/config.py`.", [("lives_in", "Settings", "app/config.py")]),
        ("`Settings` (defined in `app/config.py`).", [("lives_in", "Settings", "app/config.py")]),
        ("`Settings`: defined in `./app/config.py`.", [("lives_in", "Settings", "app/config.py")]),
        ("`Settings()` lives in `app/config.py`.", [("lives_in", "Settings", "app/config.py")]),
        ("`a` and `b` live in `app/config.py`.", [("lives_in", "b", "app/config.py")]),
        ("`Settings` in `app/config.py`.", [("in", "Settings", "app/config.py")]),
        ("`Settings` (`app/config.py`)", [("parens", "Settings", "app/config.py")]),
        ("`app/config.py`: `Settings`", [("colon", "Settings", "app/config.py")]),
        ("`app/` holds it: `Settings` lives in `app/`.", [("lives_in", "Settings", "app/")]),
    ],
)
def test_the_wordings_that_are_a_claim(markdown: str, expected: list[tuple[str, str, str]]) -> None:
    assert forms(markdown) == expected


@pytest.mark.parametrize(
    "markdown",
    [
        "`app.main:app`",
        "`app/config.py:12`",
        "`app/config.py:12:5`",
        "`docker.io/app:latest`",
        "`pytest tests/test_x.py::test_gone`",
        "`Settings` is not defined in `app/config.py`.",
        "`Settings` is no longer defined in `app/config.py`.",
        "`Settings` used to live in `app/config.py`.",
        "`Settings` is also defined in `app/config.py`.",
        "`Settings` should live in `app/config.py`.",
        "See `app/config.py` for `Settings`.",
        "[`Settings`](x.md) lives in `app/config.py`.",
        "`Settings` lives in [`app/config.py`](app/config.py).",
        "| `Settings` | `app/config.py` |\n| --- | --- |\n| `A` | `b.py` |",
        "`config.py` lives in `app/config.py`.",
        "`Settings` lives in `app/*.py`.",
        "`Settings` lives in `<path>.py`.",
        "`Settings` lives in `~/app/config.py`.",
        "`Settings` lives in `/app/config.py`.",
        "`my settings` lives in `app/config.py`.",
        "```\n`Settings` lives in `app/config.py`\n```",
    ],
)
def test_the_wordings_that_are_no_claim(markdown: str) -> None:
    assert forms(markdown) == []


def test_a_claim_carries_the_line_of_its_path_and_its_sentence_and_headings() -> None:
    (claim,) = facts(
        "# Guide\n\n## Layout\n\nFirst sentence.\nThe class `Settings` lives in `app/config.py`.\n"
    ).file_claims
    assert (claim.line, claim.headings, claim.context) == (6, ("Guide", "Layout"), "prose")
    assert claim.sentence == "First sentence. The class `Settings` lives in `app/config.py`."[len("First sentence. ") :]
    assert claim.text == "`Settings` lives in `app/config.py`"


# ── Failing claims ───────────────────────────────────────────────────────


def test_a_name_pointed_at_the_wrong_file_fails_with_where_it_is(tmp_path: Path) -> None:
    result = report(
        tmp_path, {"docs/a.md": "`resolve_workspace` lives in `app/api/accounts.py`.\n", **SOURCES}, symbols=SYMBOLS
    )
    (ref,) = [r for r in result.docs["docs/a.md"].references if r.kind == "file_claim"]
    assert (ref.status, ref.detail, ref.checked) == (
        "wrong_file",
        "app/api/accounts.py does not contain resolve_workspace",
        True,
    )
    assert ref.fix == "resolve_workspace is defined in app/core/workspace.py:1; point the mention there"
    assert ref.defined_in == ("app/core/workspace.py:1",)
    (finding,) = [f for f in result.findings() if f.kind == "file_claim"]
    assert finding.message == (
        "name not in the file the doc names: `resolve_workspace` lives in `app/api/accounts.py` "
        "(app/api/accounts.py does not contain resolve_workspace)"
    )


def test_a_node_id_for_a_test_that_is_gone_fails(tmp_path: Path) -> None:
    result = report(tmp_path, {"docs/a.md": "`tests/test_x.py::test_gone` and `tests/test_x.py::test_y`.\n", **SOURCES})
    refs = {r.text: r for r in result.docs["docs/a.md"].references if r.kind == "file_claim"}
    assert refs["tests/test_x.py::test_gone"].status == "wrong_file"
    assert refs["tests/test_x.py::test_gone"].fix == (
        "tests/test_x.py does not contain test_gone; name the file that holds it, or remove the mention"
    )
    assert refs["tests/test_x.py::test_y"].status == "ok"


def test_a_file_that_imports_or_uses_the_name_is_ok_since_the_doc_may_mean_what_it_exposes(tmp_path: Path) -> None:
    files = {
        "app/api/views.py": "from app.core.workspace import resolve_workspace\n\n\ndef view():\n    return resolve_workspace()\n",
        "app/api/deps.py": "from fastapi import Depends\n\nx = Depends(resolve_workspace)\n",
        "tests/test_imported.py": "from tests.helpers import test_login\n",
    }
    doc = """\
    Import `app/api/views.py:resolve_workspace`.

    `resolve_workspace` is declared in `app/api/deps.py` as a dependency.

    `tests/test_imported.py::test_login` is collected by pytest.
    """
    assert statuses(tmp_path, doc, files) == ["ok", "ok", "ok"]


@pytest.mark.parametrize(
    ("claim", "source"),
    [
        ("`Settings` is defined in `app/x.py`.", "class Settings:\n    pass\n"),
        ("`Settings` is declared in `app/x.py`.", "Settings = dict\n"),
        ("`Settings` lives in `app/x.py`.", "Settings: int = 1\n"),
        ("`Settings` lives in `app/x.py`.", "def f(Settings):\n    return Settings\n"),
        ("`Settings` lives in `app/x.py`.", "for Settings in range(3):\n    pass\n"),
        ("`Settings` lives in `app/x.py`.", "type Settings = int\n"),
        ("`Settings.debug` lives in `app/x.py`.", "class Box:\n    def f(self):\n        self.debug = 1\n"),
        ("`Settings.debug` lives in `app/x.py`.", "class Settings:\n    debug = 1\n"),
        ("`connections.sync` lives in `app/x.py`.", "def sync():\n    pass\n"),
        ("`Settings` lives in `app/x.py`.", "def f():\n    class Settings:\n        pass\n"),
        (
            "`Settings` lives in `app/x.py`.",
            "try:\n    from a import Settings\nexcept ImportError:\n    Settings = None\n",
        ),
    ],
)
def test_a_file_that_defines_the_name_passes(tmp_path: Path, claim: str, source: str) -> None:
    assert statuses(tmp_path, claim + "\n", {"app/x.py": source}) == ["ok"]


def test_only_the_last_identifier_is_looked_up(tmp_path: Path) -> None:
    doc = """\
    `Connections.sync` lives in `app/plugins/connections.py`.

    `connections.sync` lives in `app/plugins/connections.py`.

    `AccountData.reserved_balances` is defined in `app/providers/base.py`.

    `IndexEntry.icon_name` is declared in `app/plugins/index.py`.
    """
    files = {
        "app/providers/base.py": "from dataclasses import dataclass\n\n\n@dataclass\nclass AccountData:\n    reserved_balances: list = None\n",
        "app/plugins/index.py": "class IndexEntry:\n    icon_name: str = ''\n",
    }
    assert statuses(tmp_path, doc, files) == ["ok"] * 4


# ── Wordings that cannot fail ────────────────────────────────────────────


@pytest.mark.parametrize(
    "claim",
    [
        "`resolve_workspace` in `app/api/accounts.py`",
        "`resolve_workspace` (`app/api/accounts.py`)",
        "`app/api/accounts.py`: `resolve_workspace`",
        "Never call `os.system` in `app/api/accounts.py`.",
    ],
)
def test_a_weak_wording_is_not_checked(tmp_path: Path, claim: str) -> None:
    (found,) = claims(tmp_path, claim + "\n")
    assert found[1] == "not_checked"
    assert found[2] is not None
    assert found[2].startswith("only a node id")


def test_see_for_is_no_claim_whether_or_not_the_file_has_the_name(tmp_path: Path) -> None:
    files = {"app/config.py": "from app.core.workspace import Settings\n"}
    assert (
        claims(tmp_path, "See `app/config.py` for `Settings`; see `app/api/accounts.py` for `Settings`.\n", files) == []
    )


# ── Prose that is not a plain statement of where a name is now ───────────


@pytest.mark.parametrize(
    "sentence",
    [
        "`resolve_workspace` lives in `app/api/accounts.py`, not in `app/core/workspace.py`.",
        "Today `resolve_workspace` lives in `app/api/accounts.py`, but nothing says it will.",
        "`resolve_workspace` lives in `app/api/accounts.py` unless the flag is set.",
        "Formerly `resolve_workspace` lives in `app/api/accounts.py`.",
        "In v1 `resolve_workspace` lives in `app/api/accounts.py`; it was moved in v2.",
        "If `resolve_workspace` lives in `app/api/accounts.py`, call it.",
        "Does `resolve_workspace` live in `app/api/accounts.py`?",
        "`resolve_workspace` lives in `app/api/accounts.py` of the upstream repo.",
        "`resolve_workspace` lives in `app/api/accounts.py` (the fork keeps its own).",
        "`resolve_workspace` lives in `app/api/accounts.py` (e.g. a wrapper).",
        "`resolve_workspace` isn't defined in `app/api/accounts.py`, it is only called there.",
    ],
)
def test_a_sentence_that_denies_dates_or_conditions_the_claim_is_not_checked(tmp_path: Path, sentence: str) -> None:
    assert "wrong_file" not in statuses(tmp_path, sentence + "\n")


def test_the_same_sentence_without_the_cue_fails(tmp_path: Path) -> None:
    assert statuses(tmp_path, "`resolve_workspace` lives in `app/api/accounts.py`.\n") == ["wrong_file"]


def test_a_denial_that_the_connective_already_excludes_is_no_claim_at_all(tmp_path: Path) -> None:
    assert claims(tmp_path, "`resolve_workspace` is not defined in `app/api/accounts.py`.\n") == []


def test_a_claim_after_a_link_to_another_repository_is_not_checked(tmp_path: Path) -> None:
    doc = "[the SDK](https://github.com/other/sdk) `resolve_workspace` lives in `app/api/accounts.py`.\n"
    (found,) = claims(tmp_path, doc)
    assert found[1:] == ("not_checked", "the sentence links to another repository")


def test_a_claim_in_a_section_about_another_host_is_not_checked(tmp_path: Path) -> None:
    doc = (
        "## Remote API\n\n```sh\ncurl https://api.other.example/v1/items\n```\n\n"
        "`resolve_workspace` lives in `app/api/accounts.py`.\n"
    )
    (found,) = claims(tmp_path, doc)
    assert found[1:] == ("not_checked", "the section shows requests to api.other.example")


@pytest.mark.parametrize(
    "doc",
    [
        "docs/adr/0007-x.md",
        "docs/decisions/x.md",
        "docs/archive/x.md",
        "docs/plans/x.md",
        "docs/rfcs/x.md",
    ],
)
def test_a_decision_record_or_archive_is_not_checked(tmp_path: Path, doc: str) -> None:
    result = report(tmp_path, {doc: "`resolve_workspace` lives in `app/api/accounts.py`.\n", **SOURCES})
    (ref,) = [r for r in result.docs[doc].references if r.kind == "file_claim"]
    assert ref.status == "not_checked"
    assert "it may describe what was or what is planned" in (ref.detail or "")


SUPERSEDED_ADR = """\
# 1. Workspaces

Status: Superseded by 0002

## Context

We needed a workspace.

## Decision

`resolve_workspace` lives in `app/api/accounts.py`.
"""


def test_a_claim_in_a_superseded_adr_outside_an_adr_directory_is_not_checked(tmp_path: Path) -> None:
    result = report(tmp_path, {"notes/0001-workspaces.md": SUPERSEDED_ADR, **SOURCES})
    (ref,) = [r for r in result.docs["notes/0001-workspaces.md"].references if r.kind == "file_claim"]
    assert (ref.status, ref.detail) == ("not_checked", "an ADR: it may describe what was or what is planned")


def test_a_claim_in_an_accepted_structured_adr_is_not_checked_whatever_its_status(tmp_path: Path) -> None:
    doc = SUPERSEDED_ADR.replace("Superseded by 0002", "Accepted")
    result = report(tmp_path, {"notes/0001-workspaces.md": doc, **SOURCES})
    (ref,) = [r for r in result.docs["notes/0001-workspaces.md"].references if r.kind == "file_claim"]
    assert ref.status == "not_checked"
    assert ref.detail is not None
    assert ref.detail.startswith("an ADR")


PAST_HEADINGS = [
    *("Removed in 2.0", "Deprecated APIs", "Legacy layout"),
    *("Upgrading to 2.0", "Migration notes", "Migration guide"),
    *("Alternatives considered", "Design options"),
    *("Context", "Background", "Problem", "Status"),
    *("Old architecture", "Before the refactor", "Previous design"),
    *("What changed in 2.0", "Version 1 layout", "Prior art", "How it worked in v1"),
    *("Breaking changes", "History", "Changelog", "Roadmap", "Planned work", "Motivation", "Draft", "Examples"),
]
CLAIM = "`resolve_workspace` lives in `app/api/accounts.py`."


@pytest.mark.parametrize("heading", PAST_HEADINGS)
def test_a_section_about_the_past_a_plan_or_an_option_is_not_checked(tmp_path: Path, heading: str) -> None:
    (found,) = claims(tmp_path, f"# Design\n\n## {heading}\n\n{CLAIM}\n")
    assert found[1] == "not_checked"


@pytest.mark.parametrize("level", [1, 2, 3, 4])
def test_a_heading_at_any_level_of_the_ancestry_counts(tmp_path: Path, level: int) -> None:
    headings = ["Guide", "Setup", "Usage", "Details"]
    headings[level - 1] = "Legacy notes"
    doc = "".join(f"{'#' * (i + 1)} {h}\n\n" for i, h in enumerate(headings)) + CLAIM + "\n"
    (found,) = claims(tmp_path, doc)
    assert found[1] == "not_checked"


@pytest.mark.parametrize(
    "doc",
    [
        "# Configuration\n\n",
        "# Guide\n\n## API\n\n",
        "# Guide\n\n## Usage\n\n### Project layout\n\n",
        "# Optional settings\n\n",
    ],
)
def test_a_normal_heading_at_any_level_is_checked(tmp_path: Path, doc: str) -> None:
    (found,) = claims(tmp_path, doc + CLAIM + "\n")
    assert found[1] == "wrong_file"


def test_the_adr_directories_hold_for_a_doc_under_a_rule_and_for_an_agent_file(tmp_path: Path) -> None:
    rule = {"paths": ["docs/adr/**"], "checks": ["paths", "symbols"], "reason": "r"}
    result = report(
        tmp_path,
        {"docs/adr/0003-x.md": CLAIM + "\n", "docs/adr/AGENTS.md": CLAIM + "\n", **SOURCES},
        agents=["docs/adr/AGENTS.md"],
        rules=[rule],
    )
    for doc in ("docs/adr/0003-x.md", "docs/adr/AGENTS.md"):
        (ref,) = [r for r in result.docs[doc].references if r.kind == "file_claim"]
        assert ref.status == "not_checked", doc
        assert "adr directory" in (ref.detail or "")


def test_a_context_section_of_an_agent_file_is_not_checked(tmp_path: Path) -> None:
    result = report(tmp_path, {"AGENTS.md": f"# Agents\n\n## Context\n\n{CLAIM}\n", **SOURCES}, agents=["AGENTS.md"])
    (ref,) = [r for r in result.docs["AGENTS.md"].references if r.kind == "file_claim"]
    assert ref.status == "not_checked"
    assert 'the "Context" section' in (ref.detail or "")


def test_a_claim_in_a_skill_file_may_describe_another_project(tmp_path: Path) -> None:
    skill = ".claude/skills/x/SKILL.md"
    result = report(
        tmp_path,
        {skill: "`resolve_workspace` lives in `app/api/accounts.py`.\n", **SOURCES},
        agents=[skill],
        skill_roots=(".claude/skills",),
    )
    (ref,) = [r for r in result.docs[skill].references if r.kind == "file_claim"]
    assert (ref.status, ref.detail) == ("not_checked", "a skill may describe another project")


def test_a_claim_in_an_agent_file_outside_a_skill_fails(tmp_path: Path) -> None:
    result = report(
        tmp_path,
        {"AGENTS.md": "`resolve_workspace` lives in `app/api/accounts.py`.\n", **SOURCES},
        agents=["AGENTS.md"],
    )
    (ref,) = [r for r in result.docs["AGENTS.md"].references if r.kind == "file_claim"]
    assert ref.status == "wrong_file"


# ── Files that may hold the name without spelling it ─────────────────────


@pytest.mark.parametrize(
    ("rel", "source"),
    [
        ("app/pkg/__init__.py", "from .core import *\n"),
        ("app/pkg/__init__.py", "from app.core.workspace import *\n"),
        ("app/mod.py", "def __getattr__(name):\n    return 1\n"),
        ("app/mod.py", "for n in ('a', 'b'):\n    globals()[n] = 1\n"),
        ("app/mod.py", "setattr(sys.modules[__name__], 'x', 1)\n"),
        ("app/mod.py", "import sys\nvars(sys.modules[__name__]).update(x=1)\n"),
        ("app/mod.py", "exec('def x(): pass')\n"),
        ("web/index.ts", "export * from './other';\n"),
        ("web/index.ts", "export * as ns from './other';\n"),
        ("web/index.js", "module.exports = require('./other');\n"),
        ("web/index.js", "Object.assign(module.exports, require('./other'));\n"),
    ],
)
def test_a_file_that_may_bind_names_it_does_not_spell_out_is_not_checked(tmp_path: Path, rel: str, source: str) -> None:
    (found,) = claims(tmp_path, f"`resolve_workspace` lives in `{rel}`.\n", {rel: source})
    assert found[1] == "not_checked"
    assert "may bind names it does not spell out" in (found[2] or "")


def test_an_inherited_test_method_is_not_checked_but_a_class_without_a_base_is(tmp_path: Path) -> None:
    files = {
        "tests/test_base.py": "class TestA:\n    def test_inherited(self):\n        pass\n",
        "tests/test_child.py": "from tests.test_base import TestA\n\n\nclass TestB(TestA):\n    def test_own(self):\n        pass\n",
        "tests/test_plain.py": "class TestC:\n    def test_own(self):\n        pass\n",
        "web/box.ts": "class Box extends Base {\n  size() {}\n}\n",
    }
    doc = """\
    `tests/test_child.py::TestB::test_inherited`

    `tests/test_child.py::TestB::test_own`

    `tests/test_plain.py::TestC::test_inherited`

    `Box.grow` lives in `web/box.ts`.
    """
    assert claims(tmp_path, doc, files) == [
        (
            "tests/test_child.py::TestB::test_inherited",
            "not_checked",
            "TestB in tests/test_child.py is not a plain class it defines, so it may supply the name",
        ),
        ("tests/test_child.py::TestB::test_own", "ok", "tests/test_child.py mentions test_own"),
        (
            "tests/test_plain.py::TestC::test_inherited",
            "wrong_file",
            "tests/test_plain.py does not contain test_inherited",
        ),
        (
            "`Box.grow` lives in `web/box.ts`",
            "not_checked",
            "Box in web/box.ts is not a plain class it defines, so it may supply the name",
        ),
    ]


@pytest.mark.parametrize(
    ("rel", "source"),
    [
        ("app/pkg/__init__.py", "from .core import resolve_workspace\n"),
        ("app/reexport.py", "from .core import resolve_workspace as resolve_workspace\n"),
        ("app/reexport.py", "from .core import resolve_workspace\n\n__all__ = ['resolve_workspace']\n"),
        ("app/reexport.py", "import importlib\n\nname = 'resolve_workspace'\n"),
        ("web/barrel.ts", "export { resolve_workspace } from './core';\n"),
        ("web/barrel.ts", "import { resolve_workspace } from './core';\nexport default resolve_workspace;\n"),
    ],
)
def test_a_re_export_is_never_a_wrong_file(tmp_path: Path, rel: str, source: str) -> None:
    (found,) = claims(tmp_path, f"`resolve_workspace` lives in `{rel}`.\n", {rel: source})
    assert found[1] in ("ok", "not_checked")


def test_a_name_in_a_comment_or_a_string_of_a_typescript_file_passes(tmp_path: Path) -> None:
    files = {"web/api.ts": "// resolveWorkspace moved\nexport const x = 'resolveWorkspace';\n"}
    assert statuses(tmp_path, "`resolveWorkspace` lives in `web/api.ts`.\n", files) == ["ok"]


def test_an_absent_typescript_name_fails_like_a_python_one(tmp_path: Path) -> None:
    files = {"web/api.ts": "export const x = 1;\n"}
    (found,) = claims(tmp_path, "`resolveWorkspace` lives in `web/api.ts`.\n", files)
    assert found[1:] == ("wrong_file", "web/api.ts does not contain resolveWorkspace")


# ── A path that is not exactly one tracked source file ───────────────────


def test_a_file_name_that_appears_twice_is_not_checked(tmp_path: Path) -> None:
    files = {"a/config.py": "x = 1\n", "b/config.py": "y = 1\n", "a/app/util.py": "x = 1\n", "b/app/util.py": "y = 1\n"}
    doc = "`Gone` lives in `config.py`. `Gone` lives in `app/util.py`.\n"
    found = claims(tmp_path, doc, files)
    assert [status for _, status, _ in found] == ["not_checked", "not_checked"]
    assert sorted((detail or "").split(" (")[0] for _, _, detail in found) == [
        "2 files fit app/util.py",
        "2 files fit config.py",
    ]


def test_one_file_of_that_name_is_the_one(tmp_path: Path) -> None:
    files = {"deep/in/the/tree/config.py": "x = 1\n"}
    assert statuses(tmp_path, "`Gone` lives in `config.py`.\n", files) == ["wrong_file"]


@pytest.mark.parametrize(
    ("claim", "files", "detail"),
    [
        ("`Gone` lives in `app/missing.py`.", {}, "no file app/missing.py (the path check reports it)"),
        ("`Gone` lives in `other-repo/src/x.py`.", {}, "no file other-repo/src/x.py (the path check reports it)"),
        ("`Gone` lives in `app/api/`.", {}, "app/api/ is a directory"),
        ("`Gone` lives in `app/api`.", {}, "app/api is a directory"),
        ("`gone` lives in `app/gone.py`.", {"app/gone.py": "x = 1\n"}, "gone is a module or package name"),
        (
            "`gone` lives in `app/gone/__init__.py`.",
            {"app/gone/__init__.py": "x = 1\n"},
            "gone is a module or package name",
        ),
        (
            "`Gone` lives in `app/data.json`.",
            {"app/data.json": "{}\n"},
            "only the names in a Python, TypeScript or JavaScript file",
        ),
        (
            "`Gone` lives in `ci.yml`.",
            {"ci.yml": "a: 1\n"},
            "only the names in a Python, TypeScript or JavaScript file",
        ),
    ],
)
def test_a_path_that_is_not_one_readable_source_file_is_not_checked(
    tmp_path: Path, claim: str, files: Mapping[str, str], detail: str
) -> None:
    (found,) = claims(tmp_path, claim + "\n", files)
    assert found[1] == "not_checked"
    assert (found[2] or "").startswith(detail)


def test_an_untracked_file_is_not_checked(tmp_path: Path) -> None:
    (found,) = claims(tmp_path, "`Gone` lives in `app/new.py`.\n", {"app/new.py": "x = 1\n"}, untracked=["app/new.py"])
    assert found[1:] == ("not_checked", "app/new.py is not tracked")


def test_a_file_that_is_not_utf8_is_not_checked(tmp_path: Path) -> None:
    (tmp_path / "web").mkdir()
    (tmp_path / "web/bin.ts").write_bytes(b"const x = '\xff\xfe';\n")
    result = report(tmp_path, {"docs/a.md": "`Gone` lives in `web/bin.ts`.\n", **SOURCES})
    (ref,) = [r for r in result.docs["docs/a.md"].references if r.kind == "file_claim"]
    assert (ref.status, ref.detail) == ("not_checked", "web/bin.ts cannot be read as text")


@pytest.mark.parametrize(
    "claim",
    [
        "`foo` lives in `app/<name>.py`.",
        "`foo` lives in `path/to/{file}.py`.",
        "`foo` lives in `app/example.py`.",
        "`my_func` lives in `app/api/accounts.py`.",
        "`Example` lives in `app/api/accounts.py`.",
    ],
)
def test_a_placeholder_or_an_example_is_never_a_finding(tmp_path: Path, claim: str) -> None:
    assert "wrong_file" not in statuses(tmp_path, claim + "\n", {"app/example.py": "x = 1\n"})


# ── Closed files: a name's absence proves nothing in a file that can expose names it does not spell ──


def _only_status(tmp_path: Path, doc: str, files: Mapping[str, str]) -> tuple[str, str | None]:
    ((_, status, detail),) = claims(tmp_path, doc, files)
    return status, detail


@pytest.mark.parametrize(
    "source",
    [
        'from pytest_bdd import scenarios\n\nscenarios("features/login.feature")\n',
        'import pytest_bdd\n\nif True:\n    pytest_bdd.scenarios("features/login.feature")\n',
        "try:\n    register()\nexcept ImportError:\n    pass\n",
        "this is not python (\n",
    ],
)
def test_a_node_id_in_a_module_that_calls_something_at_import_is_not_checked(tmp_path: Path, source: str) -> None:
    status, detail = _only_status(
        tmp_path, "`tests/test_login.py::test_successful_login`\n", {"tests/test_login.py": source}
    )
    assert status == "not_checked"
    assert "at import" in (detail or "") or "cannot be parsed" in (detail or "")


def test_a_node_id_in_a_module_with_no_call_at_import_still_fails(tmp_path: Path) -> None:
    source = "import pytest\n\nX = make()\n\n\ndef test_a():\n    scenarios()\n"
    assert (
        _only_status(tmp_path, "`tests/test_login.py::test_gone`\n", {"tests/test_login.py": source})[0] == "wrong_file"
    )


@pytest.mark.parametrize(
    "source",
    [
        "export default function Page() {\n  return null\n}\n",
        "export default () => null\n",
        "function Page() {}\nexport { Page as default }\n",
        "export { default } from './page'\n",
        "const Page = 1\nexport = Page\n",
        "exports.default = Page\n",
    ],
)
def test_a_default_export_may_be_the_name_the_doc_gives_it(tmp_path: Path, source: str) -> None:
    status, detail = _only_status(
        tmp_path, "`Dashboard` is defined in `web/pages/dashboard.tsx`.\n", {"web/pages/dashboard.tsx": source}
    )
    assert status == "not_checked"
    assert "may bind names it does not spell out" in (detail or "")


@pytest.mark.parametrize(
    "source",
    [
        "module.exports = { ...require('./parser') }\n",
        "const users = require('./users');\nmodule.exports = users;\n",
        "Object.assign(module.exports, require('./parser'))\n",
        "Object.assign(exports, require('./parser'))\n",
        "for (const k of keys) exports[k] = 1\n",
        "module.exports = { [name]: 1 }\n",
        "exports = module.exports = fn\n",
        "Object.defineProperty(exports, key, { value: 1 })\n",
        "__exportStar(require('./parser'), exports)\n",
        "window[name] = 1\n",
        "class A { constructor() { this[key] = 1 } }\n",
        "module.exports = new Proxy({}, {})\n",
    ],
)
def test_a_commonjs_module_that_may_export_unspelled_names_is_not_checked(tmp_path: Path, source: str) -> None:
    status, detail = _only_status(tmp_path, "`parseFile` is defined in `lib/index.js`.\n", {"lib/index.js": source})
    assert status == "not_checked"
    assert "may bind names it does not spell out" in (detail or "")


@pytest.mark.parametrize(
    "source",
    [
        "module.exports = { a, b: 2, c() {} }\n",
        "exports.a = 1\nexports.b = 2\n",
        "module.exports = {\n  a: require('./a'),\n}\n",
        "export const a = 1\nexport function b() {}\n",
    ],
)
def test_a_commonjs_or_es_module_that_names_its_exports_one_by_one_is_closed(tmp_path: Path, source: str) -> None:
    assert (
        _only_status(tmp_path, "`parseFile` is defined in `lib/index.js`.\n", {"lib/index.js": source})[0]
        == "wrong_file"
    )


@pytest.mark.parametrize(
    ("doc", "rel", "source"),
    [
        (
            "`api.listAll` is defined in `web/api.ts`.",
            "web/api.ts",
            "import * as client from './client'\nexport const api = client\n",
        ),
        ("`utils.helper` is defined in `app/main.py`.", "app/main.py", "from app import utils\n\nx = 1\n"),
        ("`api.helper` is defined in `app/main.py`.", "app/main.py", "import app.api as api\n\nx = 1\n"),
        ("`Box.grow` is defined in `app/main.py`.", "app/main.py", "class Box(Base):\n    pass\n"),
        ("`Box.grow` is defined in `web/box.ts`.", "web/box.ts", "@Component()\nclass Box {\n  size() {}\n}\n"),
        ("`Box.grow` is defined in `app/main.py`.", "app/main.py", "Box = make_box()\n"),
    ],
)
def test_a_qualifier_that_is_not_a_plain_class_of_the_file_may_supply_the_name(
    tmp_path: Path, doc: str, rel: str, source: str
) -> None:
    status, detail = _only_status(tmp_path, doc + "\n", {rel: source})
    assert status == "not_checked"
    assert "is not a plain class it defines" in (detail or "")


def test_a_qualifier_that_is_a_plain_class_of_the_file_is_closed_and_one_that_is_absent_too(tmp_path: Path) -> None:
    doc = "`Box.grow` is defined in `app/main.py`.\n\n`Cart.grow` is defined in `app/main.py`.\n"
    files = {"app/main.py": "class Box:\n    def size(self):\n        pass\n"}
    assert [status for _, status, _ in claims(tmp_path, doc, files)] == ["wrong_file", "wrong_file"]


@pytest.mark.parametrize(
    ("doc", "rel", "source"),
    [
        (
            "`Version.__le__` is defined in `app/v.py`.",
            "app/v.py",
            "import functools\n\n\n@functools.total_ordering\nclass Version:\n    def __lt__(self, o):\n        return 1\n",
        ),
        (
            "`Point.__init__` is defined in `app/p.py`.",
            "app/p.py",
            "from dataclasses import dataclass\n\n\n@dataclass\nclass Point:\n    x: int\n",
        ),
        ("`Point.size` is defined in `app/p.py`.", "app/p.py", "@dataclass\nclass Point:\n    x: int\n"),
        ("`Plain.__len__` is defined in `app/p.py`.", "app/p.py", "class Plain:\n    pass\n"),
        ("`__repr__` is defined in `app/p.py`.", "app/p.py", "class Plain:\n    pass\n"),
        ("`Box.constructor` is defined in `web/box.ts`.", "web/box.ts", "class Box {\n  size() {}\n}\n"),
    ],
)
def test_a_decorated_class_and_the_members_every_class_has_are_not_checked(
    tmp_path: Path, doc: str, rel: str, source: str
) -> None:
    assert _only_status(tmp_path, doc + "\n", {rel: source})[0] == "not_checked"


@pytest.mark.parametrize(
    "doc",
    [
        "See `app/api/accounts.py:L1`.",
        "See `app/api/accounts.py:L12C3`.",
        "See `app/api/accounts.py:L1-L5`.",
        "See `app/api/accounts.py#L1`.",
    ],
)
def test_a_line_anchor_is_no_name(doc: str) -> None:
    assert forms(doc) == []


def test_a_name_that_is_an_import_is_still_a_name_for_a_line_that_is_not_an_anchor() -> None:
    assert forms("See `app/api/accounts.py:Lx`.") == [("node_id", "Lx", "app/api/accounts.py")]


@pytest.mark.parametrize(
    "doc",
    [
        "`resolve_workspace` lives in `app/api/accounts.py` or `app/core/workspace.py`, depending on the version.",
        "`resolve_workspace` lives in `app/api/accounts.py`, next to `app/core/workspace.py`.",
        "`resolve_workspace` is defined in `app/api/accounts.py`; where exactly depends on the app.",
    ],
)
def test_a_sentence_with_alternatives_is_not_checked(tmp_path: Path, doc: str) -> None:
    status, detail = _only_status(tmp_path, doc + "\n", {})
    assert status == "not_checked"
    assert "may not mean this file alone" in (detail or "")


@pytest.mark.parametrize(
    "doc",
    [
        "It differs per app, e.g. `resolve_workspace` lives in `app/api/accounts.py`.",
        "Some projects (i.e. `resolve_workspace` is defined in `app/api/accounts.py`) do it.",
    ],
)
def test_an_abbreviation_does_not_end_the_sentence_that_hedges_the_claim(tmp_path: Path, doc: str) -> None:
    assert _only_status(tmp_path, doc + "\n", {})[0] == "not_checked"


def test_a_node_id_beside_another_node_id_is_still_checked(tmp_path: Path) -> None:
    doc = "`tests/test_x.py::test_gone` and `tests/test_x.py::test_other`.\n"
    assert statuses(tmp_path, doc) == ["wrong_file", "wrong_file"]


# ── Settling, ignoring and counting ──────────────────────────────────────


def test_an_ignore_entry_of_kind_file_claim_settles_a_wrong_file(tmp_path: Path) -> None:
    entry = {
        "file": "docs/a.md",
        "kind": "file_claim",
        "text": "`resolve_workspace` lives in `app/api/accounts.py`",
        "reason": "the doc is right: a wrapper there",
    }
    result = report(
        tmp_path, {"docs/a.md": "`resolve_workspace` lives in `app/api/accounts.py`.\n", **SOURCES}, ignore=[entry]
    )
    (ref,) = [r for r in result.docs["docs/a.md"].references if r.kind == "file_claim"]
    assert ref.status == "ignored"
    assert [f for f in result.findings() if f.kind in ("file_claim", "ignore")] == []


def test_a_claim_text_is_the_docs_own_slice_from_backtick_to_backtick(tmp_path: Path) -> None:
    doc = "The class `resolve_workspace`  is   defined in `./app/api/accounts.py` today.\n\n`tests/test_x.py::test_gone`.\n"
    found = claims(tmp_path, doc)
    assert [text for text, _, _ in found] == [
        "`resolve_workspace` is defined in `./app/api/accounts.py`",
        "tests/test_x.py::test_gone",
    ]


def test_an_ignore_entry_copied_from_the_doc_line_settles_the_claim_whatever_its_spacing(tmp_path: Path) -> None:
    doc = "`resolve_workspace`  is defined in `./app/api/accounts.py`.\n"
    entries = [
        {"file": "docs/a.md", "kind": "file_claim", "reason": "r", "text": text}
        for text in (
            "`resolve_workspace`  is defined in `./app/api/accounts.py`",
            "`resolve_workspace` is defined in `./app/api/accounts.py`",
        )
    ]
    for entry in entries:
        result = report(tmp_path, {"docs/a.md": doc, **SOURCES}, ignore=[entry])
        (ref,) = [r for r in result.docs["docs/a.md"].references if r.kind == "file_claim"]
        assert ref.status == "ignored"
        assert [f for f in result.findings() if f.kind in ("file_claim", "ignore")] == []


def test_a_file_query_lists_a_claim_under_the_file_it_names(tmp_path: Path) -> None:
    result = report(tmp_path, {"docs/a.md": "`resolve_workspace` lives in `app/api/accounts.py`.\n", **SOURCES})
    found = doc_queries.doc_refs_lookup(result, file="app/api/accounts.py", limit=None)
    assert found.mentions is not None
    assert [(r["kind"], r["text"]) for r in found.mentions.items] == [
        ("file_claim", "`resolve_workspace` lives in `app/api/accounts.py`"),
        ("path", "app/api/accounts.py"),
    ]
    other = doc_queries.doc_refs_lookup(result, file="app/core/workspace.py", limit=None)
    assert other.mentions is not None
    assert "file_claim" not in {r["kind"] for r in other.mentions.items}


def test_a_claim_adds_no_symbol_or_path_reference_of_its_own(tmp_path: Path) -> None:
    result = report(tmp_path, {"docs/a.md": "`resolve_workspace` lives in `app/api/accounts.py`.\n", **SOURCES})
    counts = result.reference_counts()
    assert counts["file_claim"] == {"wrong_file": 1}
    assert counts["path"] == {"ok": 1}
    assert counts["symbol"] == {"ok": 1}


def test_a_doc_whose_rule_checks_no_symbols_gets_no_claims(tmp_path: Path) -> None:
    rule = {"paths": ["docs/a.md"], "checks": ["links", "paths"], "reason": "paths only"}
    config = dataclasses.replace(doc_config({**SCOPE, "rules": [rule]}))
    for rel, content in {"docs/a.md": "`resolve_workspace` lives in `app/api/accounts.py`.\n", **SOURCES}.items():
        (tmp_path / rel).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / rel).write_text(content, encoding="utf-8")
    result = build_report(repo_files_on_disk(tmp_path), [], [], [], SYMBOLS, True, config)
    assert [r for r in result.docs["docs/a.md"].references if r.kind == "file_claim"] == []


# ── Paths: the other files-related changes of this unit ──────────────────


@pytest.mark.parametrize("extension", [".mjs", ".cjs", ".json"])
def test_an_extension_less_path_may_name_a_module_or_a_json_file(extension: str) -> None:
    assert f"scripts/build{extension}" in path_variants("scripts/build")


@pytest.mark.parametrize("extension", [".mjs", ".cjs", ".json"])
def test_an_extension_less_path_mention_finds_such_a_file(tmp_path: Path, extension: str) -> None:
    result = report(tmp_path, {"docs/a.md": "Run `scripts/build`.\n", f"scripts/build{extension}": "x\n"})
    assert [(r.text, r.status) for r in result.docs["docs/a.md"].references if r.kind == "path"] == [
        ("scripts/build", "ok")
    ]


@pytest.mark.parametrize("name", ["Makefile", "GNUmakefile", "bunfig.toml", ".nvmrc", ".node-version", "mise.toml"])
def test_a_known_file_name_is_a_path_even_without_a_slash(name: str) -> None:
    token = split_path_token(name)
    assert token is not None
    assert token.path == name


@pytest.mark.parametrize(
    ("files", "makefile", "nvmrc"),
    [
        ({"Makefile": "all:\n", ".nvmrc": "24\n"}, "ok", "ok"),
        ({"tools/Makefile": "all:\n", "web/.nvmrc": "24\n"}, "ok", "ok"),
        # A version file another tool reads may be the reader's project's: one the repository lacks is not checked.
        ({}, "missing", "not_checked"),
        ({"CMakeLists.txt": "project(x)\n"}, "not_checked", "not_checked"),
        ({"Makefile.in": "all:\n"}, "not_checked", "not_checked"),
    ],
)
def test_a_bare_makefile_or_nvmrc_mention_is_found_anywhere(
    tmp_path: Path, files: Mapping[str, str], makefile: str, nvmrc: str
) -> None:
    result = report(tmp_path, {"docs/a.md": "Edit the `Makefile` and `.nvmrc`.\n", **files})
    found = {r.text: r.status for r in result.docs["docs/a.md"].references if r.kind == "path"}
    assert (found["Makefile"], found[".nvmrc"]) == (makefile, nvmrc)


def test_a_makefile_in_a_command_or_a_fence_is_not_a_path_mention(tmp_path: Path) -> None:
    files = {"docs/a.md": "Edit the `Makefile`; run `cat Makefile`.\n\n```sh\ncat Makefile\n```\n"}
    result = report(tmp_path, files)
    found = [(r.text, r.status) for r in result.docs["docs/a.md"].references if r.kind == "path"]
    assert found == [("Makefile", "missing")]


def test_a_makefile_that_git_ignores_is_local_only(tmp_path: Path) -> None:
    result = report(tmp_path, {"docs/a.md": "Edit the `Makefile`.\n"}, ignored=["Makefile"])
    assert [(r.status, r.detail) for r in result.docs["docs/a.md"].references if r.kind == "path"] == [
        ("local_only", "ignored by git, so it exists only locally")
    ]


def test_a_missing_dot_slash_path_says_every_base_it_tried(tmp_path: Path) -> None:
    result = report(tmp_path, {"docs/a.md": "Run `./scripts/gone.sh`.\n", "scripts/run.sh": "x\n"})
    (ref,) = [r for r in result.docs["docs/a.md"].references if r.kind == "path"]
    assert ref.status == "missing"
    assert ref.fix == "remove the mention, or restore docs/scripts/gone.sh (the check also tried scripts/gone.sh)"


def test_a_missing_path_with_one_base_keeps_its_plain_fix(tmp_path: Path) -> None:
    result = report(tmp_path, {"docs/a.md": "Run `scripts/gone.sh`.\n", "scripts/run.sh": "x\n"})
    (ref,) = [r for r in result.docs["docs/a.md"].references if r.kind == "path"]
    assert ref.fix == "remove the mention, or restore scripts/gone.sh"
