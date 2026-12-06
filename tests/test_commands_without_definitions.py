"""Commands in a repository that has no definition file for their runner. A runner with no file at all
is ``not_checked``, as a doc may describe another project. The one exception is ``make X`` in an agent
instruction file, which tells the agent what to run in this repository: with no makefile anywhere
(make reads none above the directory it runs in), nothing a file or a rule could satisfy the goal and
nothing the doc may generate, it is ``missing``."""

from __future__ import annotations

import dataclasses
import textwrap
from collections.abc import Iterable, Mapping
from pathlib import Path
from typing import Any

import pytest
from doc_config import doc_config
from fake_repo_files import repo_files_on_disk

from stack_intel.doc_refs import DocReport, build_report

SCOPE: dict[str, Any] = {"scope": ["**/*.md"], "reachability": None, "rules": [], "ignore": []}
NO_MAKEFILE_FIX = "the repository has no Makefile; write the command this repository uses"


def report(
    tmp_path: Path,
    files: Mapping[str, str],
    *,
    agents: Iterable[str] = ("AGENTS.md",),
    untracked: Iterable[str] = (),
    ignored: Iterable[str] = (),
) -> DocReport:
    for rel, content in files.items():
        path = tmp_path / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(textwrap.dedent(content), encoding="utf-8")
    config = dataclasses.replace(doc_config(SCOPE), agent_files=frozenset(agents))
    repo = dataclasses.replace(repo_files_on_disk(tmp_path, untracked=untracked), ignored_paths=frozenset(ignored))
    result = build_report(repo, [], [], [], [], True, config)
    assert result.complete
    assert result.diagnostics == []
    return result


def commands(
    tmp_path: Path, doc: str, files: Mapping[str, str] | None = None, **kw: Any
) -> list[tuple[str, str, str | None]]:
    result = report(tmp_path, {"AGENTS.md": doc, **(files or {})}, **kw)
    return [(r.text, r.status, r.detail) for r in result.docs["AGENTS.md"].references if r.kind == "command"]


def only(tmp_path: Path, doc: str, files: Mapping[str, str] | None = None, **kw: Any) -> tuple[str, str | None]:
    ((_, status, detail),) = commands(tmp_path, doc, files, **kw)
    return status, detail


# ── make without a makefile ──────────────────────────────────────────────


def test_make_without_a_makefile_in_an_agent_file_is_missing_with_a_fix(tmp_path: Path) -> None:
    result = report(tmp_path, {"AGENTS.md": "Run `make lint` and push.\n", "src/app.py": "x = 1\n"})
    (ref,) = [r for r in result.docs["AGENTS.md"].references if r.kind == "command"]
    assert (ref.status, ref.detail, ref.checked, ref.fix) == (
        "missing",
        "the repository has no makefile",
        True,
        NO_MAKEFILE_FIX,
    )
    (finding,) = result.findings()
    assert finding.message == "command not found: make lint (the repository has no makefile)"


def test_make_without_a_makefile_in_a_plain_doc_is_not_checked(tmp_path: Path) -> None:
    result = report(tmp_path, {"docs/x.md": "Run `make lint`.\n", "AGENTS.md": "Hello.\n"})
    (ref,) = [r for r in result.docs["docs/x.md"].references if r.kind == "command"]
    assert (ref.status, ref.detail, ref.checked) == ("not_checked", "the repository has no makefile", False)


def test_make_in_a_fence_of_an_agent_file_is_missing_too(tmp_path: Path) -> None:
    assert only(tmp_path, "```sh\nmake lint\n```\n") == ("missing", "the repository has no makefile")


@pytest.mark.parametrize(
    "files",
    [
        {"lint.c": "int main(void) { return 0; }\n"},
        {"src/lint.c": "int main(void) { return 0; }\n"},
        {"lint.sh": "echo\n"},
        {"lint": "x\n"},
        {"lint/run.py": "x = 1\n"},
        {"LINT.md": "x\n"},
        {"lint,v": "x\n"},
        {"s.lint": "x\n"},
    ],
)
def test_a_goal_a_file_or_a_built_in_rule_may_satisfy_is_not_checked(tmp_path: Path, files: Mapping[str, str]) -> None:
    status, detail = only(tmp_path, "Run `make lint`.\n", files)
    assert status == "not_checked"
    assert detail is not None
    assert detail.endswith("so make may build or skip lint without a makefile")


@pytest.mark.parametrize(
    "files",
    [
        {"CMakeLists.txt": "project(x)\n"},
        {"configure.ac": "AC_INIT\n"},
        {"configure": "#!/bin/sh\n"},
        {"Makefile.in": "all:\n"},
        {"Makefile.am": "bin_PROGRAMS = x\n"},
        {"build/rules.mk": "all:\n"},
        {"x.pro": "TEMPLATE = app\n"},
        {"ext/extconf.rb": "require 'mkmf'\n"},
        {"meson.build": "project('x')\n"},
    ],
)
def test_a_tracked_source_of_a_makefile_means_it_may_be_generated(tmp_path: Path, files: Mapping[str, str]) -> None:
    status, detail = only(tmp_path, "Run `make lint`.\n", files)
    assert status == "not_checked"
    assert detail is not None
    assert detail.endswith("may generate the makefile")


@pytest.mark.parametrize(
    "doc",
    [
        "```sh\n./configure && make lint\n```\n",
        "```sh\ncmake -B build\nmake lint\n```\n",
        "Run `cmake .` then `make lint`.\n",
        "```sh\nqmake .\nmake lint\n```\n",
        "```sh\ncp Makefile.example Makefile\nmake lint\n```\n",
        "```sh\ncat > Makefile <<'EOF'\nlint:\nEOF\nmake lint\n```\n",
        "Create `Makefile`, then run `make lint`.\n",
        "```sh\nautoreconf -i\nmake lint\n```\n",
    ],
)
def test_a_doc_that_may_generate_the_makefile_first_is_not_checked(tmp_path: Path, doc: str) -> None:
    ((_, status, detail),) = [c for c in commands(tmp_path, doc) if c[0] == "make lint"]
    assert (status, detail) == ("not_checked", "an earlier command of the doc may generate the makefile")


def test_a_make_goal_that_is_a_scaffold_word_is_still_missing(tmp_path: Path) -> None:
    out = commands(tmp_path, "Run `make bootstrap` and `make setup`.\n")
    assert [(text, status) for text, status, _ in out] == [("make bootstrap", "missing"), ("make setup", "missing")]


def test_an_untracked_but_visible_makefile_is_not_checked(tmp_path: Path) -> None:
    status, detail = only(tmp_path, "Run `make lint`.\n", {"Makefile": "lint:\n"}, untracked=["Makefile"])
    assert (status, detail) == ("not_checked", "Makefile is not tracked, but make would read it")


def test_a_makefile_that_git_ignores_is_local_only(tmp_path: Path) -> None:
    status, detail = only(tmp_path, "Run `make lint`.\n", ignored=["Makefile"])
    assert (status, detail) == ("local_only", "ignored by git, so it exists only locally")


def test_with_a_tracked_makefile_the_target_is_checked_as_before(tmp_path: Path) -> None:
    out = commands(tmp_path, "Run `make lint` and `make nope`.\n", {"Makefile": "lint:\n\ttrue\n"})
    assert [(text, status) for text, status, _ in out] == [("make lint", "ok"), ("make nope", "missing")]


@pytest.mark.parametrize(
    ("doc", "expected"),
    [
        ("Run `make -C tools lint`.", ("missing", "the repository has no makefile")),
        ("Run `cd tools && make lint`.", ("missing", "the repository has no makefile")),
        ("Run `make -C nowhere lint`.", ("skipped", "no directory nowhere in the repository")),
        ("Run `make -f build.mk lint`.", ("not_checked", "-f names makefiles or files the docs check cannot read")),
        (
            "Run `make -C ../other lint`.",
            ("not_checked", "runs in a directory outside the repository or not written literally"),
        ),
        (
            "Run `cd ../other && make lint`.",
            ("not_checked", "runs in a directory outside the repository or not written literally"),
        ),
        ("Run `make TARGET`.", ("skipped", "an ALL-CAPS placeholder")),
        ("Run `make <target>`.", ("skipped", "a placeholder or a wildcard, not a name")),
        ("Run `make example-target`.", ("skipped", "an example name")),
        ("Run `make CC=gcc lint`.", ("missing", "the repository has no makefile")),
    ],
)
def test_what_the_command_line_says_still_decides(tmp_path: Path, doc: str, expected: tuple[str, str]) -> None:
    assert only(tmp_path, doc + "\n", {"tools/run.sh": "x\n"}) == expected


def test_an_unprompted_fence_line_with_several_goals_may_be_a_listing(tmp_path: Path) -> None:
    out = commands(tmp_path, "```\nmake lint test build\n```\n")
    assert {status for _, status, _ in out} == {"not_checked"}


def test_a_uninitialized_submodule_may_hold_the_makefile(tmp_path: Path) -> None:
    from fake_repo_files import FakeRepoFiles

    (tmp_path / "AGENTS.md").write_text("Run `make -C vendor/lib lint`.\n", encoding="utf-8")
    config = dataclasses.replace(doc_config(SCOPE), agent_files=frozenset({"AGENTS.md"}))
    repo = FakeRepoFiles(
        repo_root=tmp_path,
        files=frozenset({"AGENTS.md"}),
        tracked=frozenset({"AGENTS.md"}),
        dirs=frozenset({"vendor", "vendor/lib"}),
        submodules=frozenset({"vendor/lib"}),
        uninitialized_submodules=frozenset({"vendor/lib"}),
    )
    result = build_report(repo, [], [], [], [], True, config)
    (ref,) = [r for r in result.docs["AGENTS.md"].references if r.kind == "command"]
    assert (ref.status, ref.detail) == ("not_checked", "submodule vendor/lib is not checked out")


@pytest.mark.parametrize(
    "doc",
    [
        "If the project has a Makefile, run `make lint` before committing.",
        "In the sibling infra repository, run `make deploy`.",
        "For example, `make lint` runs the linters.",
        "Run the checks (e.g. `make lint`).",
        "Targets such as `make lint` exist in some projects.",
        "When there is a Makefile run `make lint`.",
        "Unless there is a Makefile, use `make lint`.",
        "There is no Makefile here, so do not run `make lint`.",
        "[infra](https://github.com/acme/infra): `make lint`",
        "Which one: `make lint`?",
    ],
)
def test_a_make_command_in_a_sentence_that_is_no_instruction_for_here_is_not_checked(tmp_path: Path, doc: str) -> None:
    ((_, status, detail),) = commands(tmp_path, doc + "\n")
    assert status == "not_checked"
    assert "the sentence" in (detail or "")


@pytest.mark.parametrize(
    "doc",
    [
        "Run `make lint` before committing.",
        "You must run `make test` after every change.",
        "Always run `make lint` first.",
        "You should run `make lint`, and it will check the code.",
        "If tests fail, run `make lint`.",
        "When you change the API, run `make gen`.",
        "In this repository, run `make lint`.",
    ],
)
def test_time_and_obligation_words_and_other_conditions_leave_a_make_instruction_missing(
    tmp_path: Path, doc: str
) -> None:
    ((_, status, _),) = commands(tmp_path, doc + "\n")
    assert status == "missing"


@pytest.mark.parametrize(
    "doc",
    [
        "If the project has a Makefile, run `make lint`.",
        "When there is a Makefile, run `make lint`.",
        "If a Makefile exists, run `make lint`.",
        "Run `make lint` if any.",
        "Run `make lint` where available.",
        "When make is installed, run `make lint`.",
        "For example, run `make lint`.",
        "For instance `make lint` runs the linters.",
        "A sample `make lint` run.",
        "Don't run `make lint`.",
        "Do not run `make lint`.",
        "Never run `make lint` here.",
        "Avoid `make lint`.",
        "Use `npm test` instead of `make lint`.",
        "Use `npm test` rather than `make lint`.",
        "In the infra repository, run `make deploy`.",
        "In the other project, run `make deploy`.",
        "[infra](https://github.com/acme/infra): `make deploy`",
        "We used to run `make lint`.",
        "Formerly `make lint` did it.",
        "Previously you ran `make lint`.",
        "`make lint` no longer works.",
        "The old `make lint` target.",
    ],
)
def test_each_doubt_of_a_make_command_makes_it_not_checked(tmp_path: Path, doc: str) -> None:
    ((_, status, detail),) = [c for c in commands(tmp_path, doc + "\n") if c[0].startswith("make")]
    assert status == "not_checked"
    assert "the sentence" in (detail or "")


def test_a_negation_after_the_command_is_not_a_negation_of_it(tmp_path: Path) -> None:
    ((_, status, _),) = commands(tmp_path, "Run `make lint`, not by hand.\n")
    assert status == "missing"


@pytest.mark.parametrize(
    ("intro", "expected"),
    [
        ("If you have a Makefile:", "not_checked"),
        ("In the infra repository:", "not_checked"),
        ("For example:", "not_checked"),
        ("[infra](https://github.com/acme/infra):", "not_checked"),
        ("Run the linters:", "missing"),
        ("Before pushing, run:", "missing"),
        ("You must run this after every change:", "missing"),
        ("", "missing"),
    ],
)
def test_a_make_fence_is_judged_by_the_paragraph_right_before_it(tmp_path: Path, intro: str, expected: str) -> None:
    doc = f"{intro}\n\n```sh\nmake lint\n```\n"
    ((_, status, _),) = commands(tmp_path, doc)
    assert status == expected


def test_a_paragraph_that_is_not_right_before_the_fence_does_not_count(tmp_path: Path) -> None:
    doc = "If you have a Makefile:\n\n```text\noutput\n```\n\n```sh\nmake lint\n```\n"
    ((_, status, _),) = commands(tmp_path, doc)
    assert status == "missing"
    doc = "If you have a Makefile:\n\n## Lint\n\n```sh\nmake lint\n```\n"
    ((_, status, _),) = commands(tmp_path, doc)
    assert status == "missing"


def test_a_fence_in_a_list_item_is_judged_by_the_item_paragraph(tmp_path: Path) -> None:
    doc = "- If you have a Makefile:\n\n  ```sh\n  make lint\n  ```\n"
    ((_, status, _),) = commands(tmp_path, doc)
    assert status == "not_checked"


@pytest.mark.parametrize("name", ["Makevars", "Makevars.win"])
def test_an_r_package_makevars_may_generate_the_makefile(tmp_path: Path, name: str) -> None:
    status, detail = only(tmp_path, "Run `make lint`.\n", {f"src/{name}": "PKG_LIBS = x\n"})
    assert status == "not_checked"
    assert (detail or "").endswith("may generate the makefile")


# ── Other runners without their file ─────────────────────────────────────


@pytest.mark.parametrize(
    ("doc", "detail"),
    [
        ("Run `npm run dev`.", "the repository has no package.json"),
        ("Run `bun run dev`.", "the repository has no package.json"),
        ("Run `pnpm run dev`.", "the repository has no package.json"),
        ("Run `mise run dev`.", "the repository has no mise config"),
        ("Run `uv run dev`.", "the repository has no pyproject.toml"),
    ],
)
def test_a_runner_with_no_file_anywhere_is_a_not_checked_reference_even_in_an_agent_file(
    tmp_path: Path, doc: str, detail: str
) -> None:
    ((text, status, found),) = commands(tmp_path, doc + "\n", {"src/app.py": "x = 1\n"})
    assert (status, found) == ("not_checked", detail)
    assert text.endswith(" dev")


def test_the_not_checked_reference_counts_and_is_no_finding(tmp_path: Path) -> None:
    result = report(tmp_path, {"AGENTS.md": "Run `npm run dev`.\n"})
    assert result.reference_counts()["command"] == {"not_checked": 1}
    assert result.findings() == []
