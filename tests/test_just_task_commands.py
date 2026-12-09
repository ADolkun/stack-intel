"""just and task commands in docs, end to end: what a command line mentions, the verdict of every
form on ``polyglot_fixtures.just_task_repo()`` (each ``ok`` and ``missing`` one the real just and
task agree with: ``tests/command_oracle.py`` runs them), the layouts, fixes and doc-impact."""

from __future__ import annotations

import subprocess
from collections.abc import Mapping
from pathlib import Path

import pytest
from command_layouts import JUST_TASK_LAYOUTS, Layout, write_layout
from doc_config import doc_config
from fake_repo_files import repo_files_on_disk
from fixture_repo import git_init, hermetic_git
from polyglot_fixtures import JUST_COMMANDS, TASK_COMMANDS, just_task_repo

from stack_intel import cli
from stack_intel.doc_commands import Creations, command_mentions, fence_command_mentions
from stack_intel.doc_refs import DocReport, build_report
from stack_intel.repo_files import list_repo_files

Row = tuple[str, str, str | None, str]
ALL_DOCS = {"scope": ["**/*.md"], "reachability": None, "rules": [], "ignore": []}

JUST_FORMS: list[tuple[str, list[Row]]] = [
    ("just build", [("just", "build", None, "check")]),
    ("just @build", [("just", "@build", None, "check")]),
    ("just build test", [("just", "build", None, "check"), ("just", "test", None, "check")]),
    ("just -n build", [("just", "build", None, "check")]),
    ("just -nv build", [("just", "build", None, "check")]),
    ("just --dry-run --yes build", [("just", "build", None, "check")]),
    ("just --color never build", [("just", "build", None, "check")]),
    ("just --color=never build", [("just", "build", None, "check")]),
    ("just build --verbose", [("just", "build", None, "check"), ("just", "--verbose", None, "check")]),
    ("just X=1 build", [("just", "build", None, "check")]),
    ("just backend/build", [("just", "build", "backend", "check")]),
    ("just ./build", [("just", "build", None, "check")]),
    ("just . build", [("just", "build", None, "check")]),
    ("just backend/", []),
    ("cd backend && just build", [("just", "build", "backend", "check")]),
    ("just ../build", [("just", "build", None, "unchecked")]),
    ("just .. build", [("just", "build", None, "unchecked")]),
    ("just /tmp/build", [("just", "build", None, "unchecked")]),
    ("just -f other build", [("just", "build", None, "unchecked")]),
    ("just -fother build", [("just", "build", None, "unchecked")]),
    ("just --justfile=other build", [("just", "build", None, "unchecked")]),
    ("just -d . build", [("just", "build", None, "unchecked")]),
    ("just --working-directory . build", [("just", "build", None, "unchecked")]),
    ("just --set x 1 build", [("just", "build", None, "unchecked")]),
    ("just -g build", [("just", "build", None, "unchecked")]),
    ("just --global-justfile build", [("just", "build", None, "unchecked")]),
    ("just --justfile-name x build", [("just", "build", None, "unchecked")]),
    ("just --ceiling . build", [("just", "build", None, "unchecked")]),
    ("just --allow-missing build", [("just", "build", None, "unchecked")]),
    ("just --mystery build", [("just", "build", None, "unchecked")]),
    ("JUST_JUSTFILE=x just build", [("just", "build", None, "unchecked")]),
    ("JUST_UNSTABLE=1 just build", [("just", "build", None, "unchecked")]),
    ("just $RECIPE", [("just", "$RECIPE", None, "skipped")]),
    ("just <recipe>", [("just", "<recipe>", None, "skipped")]),
    ("just", []),
    ("just --list", []),
    ("just -l", []),
    ("just --summary", []),
    ("just --show build", []),
    ("just --init", []),
    ("just --help", []),
    ("just now", [("just", "now", None, "check")]),
]
TASK_FORMS: list[tuple[str, list[Row]]] = [
    ("task build", [("task", "build", None, "check")]),
    ("task build lint", [("task", "build", None, "check"), ("task", "lint", None, "check")]),
    ("task -n build", [("task", "build", None, "check")]),
    ("task --dry --silent build", [("task", "build", None, "check")]),
    ("task -vf build", [("task", "build", None, "check")]),
    ("task build -v", [("task", "build", None, "check")]),
    ("task VAR=1 build", [("task", "build", None, "check")]),
    ("task build -- extra args", [("task", "build", None, "check")]),
    ("task ns:build", [("task", "ns:build", None, "check")]),
    ("cd web && task dev", [("task", "dev", "web", "check")]),
    ("task -o group build", [("task", "build", None, "unchecked")]),
    ("task --output=group build", [("task", "build", None, "unchecked")]),
    ("task -C 2 build", [("task", "build", None, "unchecked")]),
    ("task -t other.yml build", [("task", "build", None, "unchecked")]),
    ("task --taskfile=other.yml build", [("task", "build", None, "unchecked")]),
    ("task -d web build", [("task", "build", None, "unchecked")]),
    ("task --dir web build", [("task", "build", None, "unchecked")]),
    ("task -g build", [("task", "build", None, "unchecked")]),
    ("task --mystery build", [("task", "build", None, "unchecked")]),
    ("TASK_TEMP_DIR=x task build", [("task", "build", None, "unchecked")]),
    ("task 'gen-*'", [("task", "gen-*", None, "skipped")]),
    ("task", []),
    ("task --list", []),
    ("task -l", []),
    ("task --list-all", []),
    ("task --summary build", []),
    ("task --init", []),
    ("task --version", []),
]


@pytest.mark.parametrize(("text", "expected"), [*JUST_FORMS, *TASK_FORMS])
def test_what_a_command_mentions(text: str, expected: list[Row]) -> None:
    assert [(m.runner, m.name, m.directory, m.verdict) for m in command_mentions(text)] == expected


@pytest.mark.parametrize("text", [text for text, expected in [*JUST_FORMS, *TASK_FORMS] if expected])
def test_every_unchecked_form_says_why(text: str) -> None:
    for mention in command_mentions(text):
        assert (mention.reason is None) == (mention.verdict == "check"), text


def test_a_just_mention_carries_the_words_before_it_and_its_text_ends_at_it() -> None:
    assert [(m.name, m.args, m.text) for m in command_mentions("just -n db seed 3")] == [
        ("db", (), "just -n db"),
        ("seed", ("db",), "just -n db seed"),
        ("3", ("db", "seed"), "just -n db seed 3"),
    ]


def test_a_task_mention_text_ends_at_its_name() -> None:
    assert [m.text for m in command_mentions("task build lint -- x")] == ["task build", "task build lint -- x"]


@pytest.mark.parametrize("text", ["task.name", "task_name", "task: build", "justfile", "just_now", "tasks build"])
def test_a_word_that_only_looks_like_a_runner_mentions_nothing(text: str) -> None:
    assert command_mentions(text) == []


@pytest.mark.parametrize(
    "lines",
    [
        ["just --init", "just build"],
        ["task --init", "task build"],
        ["task -i", "task build"],
        ["printf 'build:\\n' > justfile", "just build"],
        ["cp ../x/Taskfile.yml Taskfile.yml", "task build"],
        ["touch tools.just", "just build"],
    ],
)
def test_a_definition_file_the_doc_writes_first_makes_the_mention_unproven(lines: list[str]) -> None:
    *_, (_, mention) = fence_command_mentions(lines, Creations())
    assert mention.verdict == "unproven"


def test_a_builder_command_alone_does_not_make_a_just_or_task_mention_unproven() -> None:
    found = fence_command_mentions(["make all", "npm run build", "just build", "task build"], Creations())
    assert [m.verdict for _, m in found if m.runner in ("just", "task")] == ["check", "check"]


def _report(root: Path, files: Mapping[str, str]) -> DocReport:
    for rel, text in files.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    report = build_report(repo_files_on_disk(root), [], [], [], [], True, doc_config(ALL_DOCS))
    assert report.diagnostics == []
    return report


def _verdicts(report: DocReport, doc: str) -> list[tuple[str, str]]:
    return [(ref.text, ref.status) for ref in report.docs[doc].references if ref.kind == "command"]


@pytest.fixture(scope="module")
def fixture_report(tmp_path_factory: pytest.TempPathFactory) -> DocReport:
    return _report(tmp_path_factory.mktemp("just-task"), just_task_repo())


def test_just_verdicts(fixture_report: DocReport) -> None:
    assert _verdicts(fixture_report, "README.md") == [row for _, rows in JUST_COMMANDS for row in rows]


def test_task_verdicts(fixture_report: DocReport) -> None:
    assert _verdicts(fixture_report, "docs/task.md") == [row for _, rows in TASK_COMMANDS for row in rows]


def test_a_doc_below_the_root_may_run_from_the_root_or_its_own_directory(fixture_report: DocReport) -> None:
    assert sorted(_verdicts(fixture_report, "web/README.md")) == [("task build", "ok"), ("task dev", "ok")]


def test_missing_details_and_fixes(fixture_report: DocReport) -> None:
    refs = {ref.text: ref for ref in fixture_report.docs["README.md"].references if ref.status == "missing"}
    assert refs["just nope"].detail == "justfile does not contain recipe 'nope'"
    assert refs["just db nope"].detail == "justfile does not contain recipe 'db nope'"
    assert refs["just backend/build"].detail == "backend/justfile does not contain recipe 'build'"
    tasks = {ref.text: ref for ref in fixture_report.docs["docs/task.md"].references if ref.status == "missing"}
    assert tasks["task nope"].detail == "Task 'nope' does not exist (Taskfile.yml)"


def test_a_misspelt_name_gets_the_closest_one(tmp_path: Path) -> None:
    files = {
        "justfile": "build:\n    echo\n",
        "Taskfile.yml": "version: '3'\ntasks:\n  deploy: echo\n",
        "README.md": "`just biuld` `task depoly`\n",
    }
    refs = {ref.text: ref for ref in _report(tmp_path, files).docs["README.md"].references}
    assert refs["just biuld"].fix == "did you mean just build?"
    assert refs["task depoly"].fix == "did you mean task deploy?"


def test_both_runners_in_one_repository_and_common_words(tmp_path: Path) -> None:
    files = {
        "justfile": "build:\n    echo\n",
        "Taskfile.yml": "version: '3'\ntasks:\n  build: echo\n",
        "README.md": "Set `task.name`, `task_name` or `task: build`, run `task` or `task --list`, `just now`.\n",
    }
    assert _verdicts(_report(tmp_path, files), "README.md") == [("just now", "missing")]


def test_a_word_one_place_reads_as_an_argument_is_not_missing_where_another_fails(tmp_path: Path) -> None:
    files = {
        "justfile": "deploy env:\n    echo\n",
        "docs/justfile": "deploy:\n    echo\n",
        "docs/guide.md": "`just deploy prod`\n",
    }
    assert _verdicts(_report(tmp_path, files), "docs/guide.md") == [
        ("just deploy", "ok"),
        ("just deploy prod", "not_checked"),
    ]


@pytest.mark.parametrize("layout", JUST_TASK_LAYOUTS, ids=[layout.name for layout in JUST_TASK_LAYOUTS])
def test_layout_verdicts(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, layout: Layout) -> None:
    hermetic_git(monkeypatch, tmp_path / "home")
    root = write_layout(tmp_path / "layout", layout)
    report = build_report(list_repo_files(root), [], [], [], [], True, doc_config(ALL_DOCS))
    assert sorted(_verdicts(report, "README.md")) == sorted(layout.verdicts)


JUSTFILE = "build:\n    echo\n\nmigrate:\n    echo\n"
TASKFILE = "version: '3'\ntasks:\n  build: echo\n  lint: echo\n"


def _put(repo: Path, rel: str, text: str) -> None:
    path = repo / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _git(repo: Path, *args: str) -> None:
    subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True)


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    hermetic_git(monkeypatch, tmp_path / "home")
    root = git_init(tmp_path / "repo")
    _put(root, ".stack-intel/config.toml", '[docs]\nscope = ["README.md"]\n')
    _put(root, "justfile", JUSTFILE)
    _put(root, "Taskfile.yml", TASKFILE)
    _put(root, "README.md", "Run `just build`, `just migrate`, `task build` and `task lint`.\n")
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", "base")
    return root


def _impact(repo: Path, capsys: pytest.CaptureFixture[str]) -> list[str]:
    capsys.readouterr()
    _git(repo, "add", "-A")
    assert cli.main(["doc-impact", "--repo-root", str(repo)]) == 0
    return capsys.readouterr().out.splitlines()


def test_doc_impact_breaks_a_removed_name_and_lists_a_changed_one(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _put(repo, "justfile", "build:\n    echo\n")
    _put(repo, "Taskfile.yml", "version: '3'\ntasks:\n  build: echo\n  lint:\n    internal: true\n")
    assert _impact(repo, capsys) == [
        "README.md:1: broken: `just migrate` (the change removes `migrate` from justfile)."
        " Fix: define migrate in justfile, or remove the mention",
        "README.md:1: changed: `task lint` (the change touches `lint` (Taskfile.yml))",
    ]


def test_doc_impact_lists_nothing_for_a_body_edit(repo: Path, capsys: pytest.CaptureFixture[str]) -> None:
    _put(repo, "justfile", JUSTFILE.replace("echo", "echo done"))
    _put(repo, "Taskfile.yml", TASKFILE.replace("echo", "echo done"))
    assert _impact(repo, capsys) == []
