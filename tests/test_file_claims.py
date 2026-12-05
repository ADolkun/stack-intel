"""File claims: a doc saying a name is in a file. Only a node id (``path::name``) and "lives in" /
"defined in" / "declared in" can fail, and only on a proof read from the repository; every other
wording, every sentence that may not state where a name is now, and every file that is not exactly
one readable tracked source file is ``not_checked``."""

from __future__ import annotations

import dataclasses
import textwrap
from collections.abc import Iterable, Mapping
from pathlib import Path
from typing import Any

import pytest
from doc_config import doc_config
from fake_repo_files import repo_files_on_disk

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
) -> DocReport:
    for rel, content in files.items():
        path = tmp_path / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(textwrap.dedent(content), encoding="utf-8")
    config = dataclasses.replace(
        doc_config({**SCOPE, "ignore": list(ignore)}), agent_files=frozenset(agents), skill_roots=skill_roots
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
    assert claim.text == "Settings lives in app/config.py"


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
        "name not in the file the doc names: resolve_workspace lives in app/api/accounts.py "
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


def test_a_file_that_only_imports_or_uses_the_name_does_not_define_it(tmp_path: Path) -> None:
    files = {
        "app/api/views.py": "from app.core.workspace import resolve_workspace\n\n\ndef view():\n    return resolve_workspace()\n"
    }
    found = claims(tmp_path, "`resolve_workspace` lives in `app/api/views.py`.\n", files)
    assert found == [
        (
            "resolve_workspace lives in app/api/views.py",
            "wrong_file",
            "app/api/views.py imports or uses resolve_workspace but does not define it",
        )
    ]


def test_an_import_only_file_with_no_definition_anywhere_is_not_checked(tmp_path: Path) -> None:
    files = {"app/api/views.py": "from fastapi import Depends\n\nx = Depends\n"}
    (found,) = claims(tmp_path, "`Depends` lives in `app/api/views.py`.\n", files)
    assert found[1:] == (
        "not_checked",
        "app/api/views.py imports or uses Depends but does not define it, and no definition of it is indexed elsewhere",
    )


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
    ("doc", "why"),
    [
        ("docs/adr/0007-x.md", "adr directory"),
        ("docs/decisions/x.md", "decisions directory"),
        ("docs/archive/x.md", "archive directory"),
    ],
)
def test_a_decision_record_or_archive_is_not_checked(tmp_path: Path, doc: str, why: str) -> None:
    result = report(tmp_path, {doc: "`resolve_workspace` lives in `app/api/accounts.py`.\n", **SOURCES})
    (ref,) = [r for r in result.docs[doc].references if r.kind == "file_claim"]
    assert (ref.status, ref.detail) == ("not_checked", f"{why}: it may describe what was or what is planned")


@pytest.mark.parametrize(
    "heading", ["Context", "Background", "Changelog", "Migration guide", "Removed in 2.0", "History"]
)
def test_a_context_or_history_section_is_not_checked(tmp_path: Path, heading: str) -> None:
    doc = f"# Design\n\n## {heading}\n\n`resolve_workspace` lives in `app/api/accounts.py`.\n"
    (found,) = claims(tmp_path, doc)
    assert found[1] == "not_checked"
    assert heading in (found[2] or "")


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
            "TestB has a base class in tests/test_child.py, which may supply the name",
        ),
        ("tests/test_child.py::TestB::test_own", "ok", "tests/test_child.py mentions test_own"),
        (
            "tests/test_plain.py::TestC::test_inherited",
            "wrong_file",
            "tests/test_plain.py does not contain test_inherited",
        ),
        (
            "Box.grow lives in web/box.ts",
            "not_checked",
            "Box has a base class in web/box.ts, which may supply the name",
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


# ── Settling, ignoring and counting ──────────────────────────────────────


def test_an_ignore_entry_of_kind_file_claim_settles_a_wrong_file(tmp_path: Path) -> None:
    entry = {
        "file": "docs/a.md",
        "kind": "file_claim",
        "text": "resolve_workspace lives in app/api/accounts.py",
        "reason": "the doc is right: a wrapper there",
    }
    result = report(
        tmp_path, {"docs/a.md": "`resolve_workspace` lives in `app/api/accounts.py`.\n", **SOURCES}, ignore=[entry]
    )
    (ref,) = [r for r in result.docs["docs/a.md"].references if r.kind == "file_claim"]
    assert ref.status == "ignored"
    assert [f for f in result.findings() if f.kind in ("file_claim", "ignore")] == []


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
        ({}, "missing", "missing"),
        ({"CMakeLists.txt": "project(x)\n"}, "not_checked", "missing"),
        ({"Makefile.in": "all:\n"}, "not_checked", "missing"),
    ],
)
def test_a_bare_makefile_or_nvmrc_mention_is_found_anywhere_or_missing(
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
