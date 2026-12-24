"""Commands in a repository that has no definition file for their runner. A runner with no file at all
is ``not_checked``, as a doc may describe another project, and that holds for ``make`` in an agent
instruction file too: whether a sentence tells the agent to run a command here is open-ended wording,
so no sentence makes ``make lint`` fail in a repository without a makefile.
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


# ── make without a makefile keeps the verdict it had ─────────────────────

MAIN_VERDICT = ("not_checked", "the repository has no makefile", False, None)


def verdicts(tmp_path: Path, doc: str, files: Mapping[str, str] | None = None, **kw: Any) -> list[tuple[Any, ...]]:
    result = report(tmp_path, {"AGENTS.md": doc, **(files or {})}, **kw)
    refs = [r for r in result.docs["AGENTS.md"].references if r.kind == "command" and r.text.startswith("make")]
    return [(r.status, r.detail, r.checked, r.fix) for r in refs]


@pytest.mark.parametrize(
    "doc",
    [
        "Run `make lint` before committing.",
        "You must run `make test` after every change.",
        "If tests fail, run `make lint`.",
        "`make lint` was removed; use `npm test`.",
        "`make lint` does not exist in this repository; use `npm test`.",
        "Replace `make lint` with `npm test`.",
        "In the `infra` repository, run `make deploy`.",
        "Upstream runs `make lint` in CI.",
        "Once a Makefile is added, `make lint` will check the code.",
        "TODO: add a Makefile so that `make lint` works.",
        "skip `make test`",
        "If the project has a Makefile, run `make lint`.",
        "For example, `make lint` runs the linters.",
        "Do not run `make lint`.",
        "```sh\nmake check\n```",
        "Before pushing, run:\n\n```sh\nmake check\n```",
    ],
)
def test_make_in_an_agent_file_without_a_makefile_is_never_missing_whatever_the_sentence(
    tmp_path: Path, doc: str
) -> None:
    found = verdicts(tmp_path, doc + "\n", {"src/app.py": "x = 1\n"})
    assert found
    assert all(verdict == MAIN_VERDICT for verdict in found)


@pytest.mark.parametrize(
    "files",
    [
        {"lint.c": "int main(void) { return 0; }\n"},
        {"CMakeLists.txt": "project(x)\n"},
        {"configure": "#!/bin/sh\n"},
    ],
)
def test_the_same_with_files_that_may_build_or_generate_the_target(tmp_path: Path, files: Mapping[str, str]) -> None:
    assert verdicts(tmp_path, "Run `make lint`.\n", files) == [MAIN_VERDICT]
    assert verdicts(tmp_path, "```sh\n./configure && make lint\n```\n", files) == [MAIN_VERDICT]


def test_make_in_a_plain_doc_is_the_same(tmp_path: Path) -> None:
    result = report(tmp_path, {"docs/x.md": "Run `make lint`.\n", "AGENTS.md": "Hello.\n"})
    (ref,) = [r for r in result.docs["docs/x.md"].references if r.kind == "command"]
    assert (ref.status, ref.detail, ref.checked, ref.fix) == MAIN_VERDICT


def test_with_a_tracked_makefile_the_target_is_checked_as_before(tmp_path: Path) -> None:
    out = commands(tmp_path, "Run `make lint` and `make nope`.\n", {"Makefile": "lint:\n\ttrue\n"})
    assert [(text, status) for text, status, _ in out] == [("make lint", "ok"), ("make nope", "missing")]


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
