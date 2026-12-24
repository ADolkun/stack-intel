"""just and task commands in docs, end to end: what a command line mentions, the verdict of every
form on ``polyglot_fixtures.just_task_repo()`` (each ``ok`` and ``missing`` one the real just and
task agree with: ``tests/command_oracle.py`` runs them), the layouts, fixes and doc-impact.
"""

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
ALL_DOCS: dict[str, object] = {"scope": ["**/*.md"], "reachability": None, "rules": [], "ignore": []}

JUST_FORMS: list[tuple[str, list[Row]]] = [
    ("just build", [("just", "build", None, "check")]),
    ("just @build", []),
    ("just build test", [("just", "build", None, "check"), ("just", "test", None, "check")]),
    ("just -n build", [("just", "build", None, "check")]),
    ("just -nv build", [("just", "build", None, "check")]),
    ("just --dry-run --yes build", [("just", "build", None, "check")]),
    ("just --color never build", [("just", "build", None, "check")]),
    ("just --color=never build", [("just", "build", None, "check")]),
    ("just build --verbose", [("just", "build", None, "check"), ("just", "--verbose", None, "check")]),
    (
        "just deploy prod 3",
        [("just", "deploy", None, "check"), ("just", "prod", None, "check"), ("just", "3", None, "check")],
    ),
    ("just /nope", [("just", "nope", None, "unchecked")]),
    ("just ~/x/build", [("just", "build", None, "unchecked")]),
    ("just --no-dependencies build", [("just", "build", None, "unchecked")]),
    ("just --one build", [("just", "build", None, "unchecked")]),
    ("just -u --no-dotenv build", [("just", "build", None, "check")]),
    ("just = foo(bar)", []),
    ("just foo(bar)", []),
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
    ("task --no-status build", [("task", "build", None, "unchecked")]),
    ("task --nested build", [("task", "build", None, "unchecked")]),
    ("task --download build", [("task", "build", None, "check")]),
    ("task = asyncio.create_task(main())", []),
    ("task = None", []),
    ("task => task.id", []),
    ("task 1: install deps", []),
    ("task build x=1", [("task", "build", None, "check")]),
    ("task build 2=x", [("task", "build", None, "check")]),
    ("task build ./x", [("task", "build", None, "check"), ("task", "./x", None, "check")]),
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
    report = build_report(
        repo_files_on_disk(root), [], [], [], [], frontend_available=True, config=doc_config(ALL_DOCS)
    )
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


def test_an_unfound_name_is_unresolved_with_where_it_was_looked_for_and_no_fix(fixture_report: DocReport) -> None:
    refs = {ref.text: ref for ref in fixture_report.docs["README.md"].references if ref.status == "unresolved"}
    assert (refs["just -n nope"].detail or "").startswith("no recipe 'nope' in justfile; not proof it is gone: ")
    assert (refs["just db nope"].detail or "").startswith("no recipe 'db nope' in justfile;")
    assert (refs["just backend/build"].detail or "").startswith("no recipe 'build' in backend/justfile;")
    tasks = {ref.text: ref for ref in fixture_report.docs["docs/task.md"].references if ref.status == "unresolved"}
    assert (tasks["task -n nope"].detail or "").startswith("no task 'nope' in Taskfile.yml; not proof it is gone: ")
    every = [ref for entry in fixture_report.docs.values() for ref in entry.references]
    assert not any(ref.fix for ref in every if ref.status == "unresolved")


def test_both_runners_in_one_repository_and_common_words(tmp_path: Path) -> None:
    files = {
        "justfile": "build:\n    echo\n",
        "Taskfile.yml": "version: '3'\ntasks:\n  build: echo\n",
        "README.md": "Set `task.name`, `task_name` or `task: build`, run `task` or `task --list`, `just now`.\n",
    }
    assert _verdicts(_report(tmp_path, files), "README.md") == []


ENGLISH = "It `just works` out of the box, `task done`, `just in time`.\n"


@pytest.mark.parametrize(
    "definitions",
    [
        {"justfile": "build:\n    echo\n"},
        {"Taskfile.yml": "version: '3'\ntasks:\n  build: echo\n"},
        {"justfile": "build:\n    echo\n", "Taskfile.yml": "version: '3'\ntasks:\n  build: echo\n"},
        {"Makefile": "build:\n\techo hi\n"},
    ],
    ids=["justfile", "taskfile", "both", "makefile"],
)
def test_a_span_of_plain_words_that_names_no_recipe_or_task_is_english(
    tmp_path: Path, definitions: dict[str, str]
) -> None:
    assert _verdicts(_report(tmp_path, {**definitions, "README.md": ENGLISH}), "README.md") == []


def test_a_span_of_plain_words_is_a_command_when_its_first_word_is_defined_or_its_shape_says_so(
    tmp_path: Path,
) -> None:
    files = {
        "justfile": "build:\n    echo\n\nworks:\n    echo\n",
        "Taskfile.yml": "version: '3'\ntasks:\n  done: echo\n",
        "README.md": (
            "`just works`, `task done`, `just build now`, `just -n gone`, `just gone --fast`, `just gone 8080`, "
            "`just tools/gone`, `task gone:x`, `task gone VAR=1`\n\n```sh\njust in time\n```\n"
        ),
    }
    assert sorted(_verdicts(_report(tmp_path, files), "README.md")) == [
        ("just -n gone", "unresolved"),
        ("just build", "ok"),
        ("just build now", "unresolved"),
        ("just gone", "unresolved"),
        ("just gone", "unresolved"),
        ("just in", "unresolved"),
        ("just tools/gone", "skipped"),
        ("just works", "ok"),
        ("task done", "ok"),
        ("task gone VAR=1", "unresolved"),
        ("task gone:x", "unresolved"),
    ]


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
    report = build_report(list_repo_files(root), [], [], [], [], frontend_available=True, config=doc_config(ALL_DOCS))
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


def test_doc_impact_lists_a_removed_name_and_a_changed_one_as_changed(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _put(repo, "justfile", "build:\n    echo\n")
    _put(repo, "Taskfile.yml", "version: '3'\ntasks:\n  build: echo\n  lint:\n    internal: true\n")
    assert _impact(repo, capsys) == [
        "README.md:1: changed: `just migrate` (the change removes `migrate` from justfile)",
        "README.md:1: changed: `task lint` (the change touches `lint` (Taskfile.yml))",
    ]


def test_doc_impact_lists_nothing_for_a_body_edit(repo: Path, capsys: pytest.CaptureFixture[str]) -> None:
    _put(repo, "justfile", JUSTFILE.replace("echo", "echo done"))
    _put(repo, "Taskfile.yml", TASKFILE.replace("echo", "echo done"))
    assert _impact(repo, capsys) == []


def test_a_word_another_directory_reads_as_an_argument_is_not_missing(tmp_path: Path) -> None:
    files = {
        "justfile": "test:\n    echo\n",
        "backend/justfile": "test *args:\n    echo\n",
        "README.md": "`just test unit`\n",
    }
    assert _verdicts(_report(tmp_path, files), "README.md") == [
        ("just test", "ok"),
        ("just test unit", "not_checked"),
    ]


def test_a_duplicated_recipe_takes_the_arguments_of_the_one_just_keeps(tmp_path: Path) -> None:
    files = {
        "justfile": "set allow-duplicate-recipes\nbuild:\n    echo\nbuild target:\n    echo\n",
        "README.md": "`just build api`\n",
    }
    assert _verdicts(_report(tmp_path, files), "README.md") == [("just build", "ok")]


def _committed(root: Path, files: Mapping[str, str], ignore: str) -> Path:
    git_init(root)
    for rel, text in files.items():
        _put(root, rel, text)
    _put(root, ".gitignore", ignore)
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", "base")
    return root


def test_an_ignored_justfile_near_the_doc_is_local_only(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    hermetic_git(monkeypatch, tmp_path / "home")
    root = _committed(
        tmp_path / "repo", {"justfile": "build:\n    echo\n", "sub/README.md": "`just local`\n"}, "/sub/Justfile\n"
    )
    _put(root, "sub/Justfile", "local:\n    echo\n")
    report = build_report(list_repo_files(root), [], [], [], [], frontend_available=True, config=doc_config(ALL_DOCS))
    assert _verdicts(report, "sub/README.md") == [("just local", "local_only")]


def test_a_nested_repository_is_skipped(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    hermetic_git(monkeypatch, tmp_path / "home")
    root = _committed(
        tmp_path / "repo",
        {
            "justfile": "x:\n    echo\n",
            "Taskfile.yml": "version: '3'\ntasks:\n  x: echo\n",
            "README.md": "`cd nested && just y`, `just nested/y`, `cd nested && task y`\n",
        },
        "",
    )
    nested = git_init(root / "nested")
    _put(nested, "justfile", "y:\n    echo\n")
    _put(nested, "Taskfile.yml", "version: '3'\ntasks:\n  y: echo\n")
    report = build_report(list_repo_files(root), [], [], [], [], frontend_available=True, config=doc_config(ALL_DOCS))
    assert [status for _, status in _verdicts(report, "README.md")] == ["skipped", "skipped", "skipped"]


def test_code_and_prose_that_start_with_just_or_task_are_not_commands(tmp_path: Path) -> None:
    files = {
        "justfile": "build:\n    echo\n",
        "Taskfile.yml": "version: '3'\ntasks:\n  build: echo\n",
        "README.md": (
            "`task = asyncio.create_task(main())`, `task = None`, `task => task.id`, `task 1: install deps`\n\n"
            "```\njust a comment\n```\n\n"
            "```\ngit clone https://example.com/x\ncd x\njust nope\n```\n\n"
            "```sh\njust gone\n```\n\n"
            "```\n$ task missing\n```\n"
        ),
    }
    assert _verdicts(_report(tmp_path, files), "README.md") == [
        ("just a", "not_checked"),
        ("just nope", "not_checked"),
        ("just gone", "unresolved"),
        ("task missing", "unresolved"),
    ]


def test_an_unlabeled_fence_of_commands_keeps_its_verdicts(tmp_path: Path) -> None:
    files = {
        "justfile": "build:\n    echo\n",
        "README.md": "```\ngit clone https://example.com/x\nnpm install\njust nope\n```\n",
    }
    assert _verdicts(_report(tmp_path, files), "README.md") == [("just nope", "unresolved")]


@pytest.mark.parametrize(
    ("entry", "expected"),
    [
        ("Bash(task db:*)", [("task db", "not_checked")]),
        ("Bash(task db:mig:*)", [("task db:mig", "not_checked")]),
        ("Bash(task zz:*)", [("task zz", "unresolved")]),
        ("Bash(just db::*)", []),
        ("Bash(just db mi:*)", []),
        ("Bash(just zz:*)", [("just zz", "unresolved")]),
    ],
)
def test_a_prefix_rule_may_allow_a_namespaced_name(tmp_path: Path, entry: str, expected: list[tuple[str, str]]) -> None:
    import json

    files = {
        "justfile": "mod db\nbuild:\n    echo\n",
        "db.just": "migrate:\n    echo\n",
        "Taskfile.yml": "version: '3'\nincludes:\n  db: ./db\ntasks:\n  build: echo\n",
        "db/Taskfile.yml": "version: '3'\ntasks:\n  migrate: echo\n",
        ".claude/settings.json": json.dumps({"permissions": {"allow": [entry]}}),
    }
    entry_refs = _report(tmp_path, files).docs.get(".claude/settings.json")
    found: list[tuple[str, str]] = (
        [] if entry_refs is None else [(r.text, r.status) for r in entry_refs.references if r.kind == "command"]
    )
    assert found == expected


def test_doc_impact_says_when_the_change_leaves_a_file_unread(repo: Path, capsys: pytest.CaptureFixture[str]) -> None:
    _put(repo, "justfile", "set fallback\n" + JUSTFILE)
    assert _impact(repo, capsys) == [
        "README.md:1: changed: `just build` (the change leaves justfile unreadable to the docs check)",
        "README.md:1: changed: `just migrate` (the change leaves justfile unreadable to the docs check)",
    ]


def test_doc_impact_does_not_break_a_recipe_a_duplicate_keeps(repo: Path, capsys: pytest.CaptureFixture[str]) -> None:
    _put(repo, "README.md", "Run `just build api`.\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "doc")
    _put(repo, "justfile", "set allow-duplicate-recipes\nbuild:\n    echo\nbuild target:\n    echo\n")
    assert [line for line in _impact(repo, capsys) if "broken" in line] == []


def test_a_search_directory_word_is_no_path_reference(tmp_path: Path) -> None:
    files = {
        "backend/justfile": "serve:\n    echo\n",
        "justfile": "fmt *files:\n    echo\n",
        "README.md": "`just backend/serve` and `just backend/gone`, `just fmt src/gone.py`\n",
    }
    refs = _report(tmp_path, files).docs["README.md"].references
    assert sorted((ref.kind, ref.text, ref.status) for ref in refs) == [
        ("command", "just backend/gone", "unresolved"),
        ("command", "just backend/serve", "ok"),
        ("command", "just fmt", "ok"),
        ("path", "src/gone.py", "skipped"),
    ]


@pytest.mark.parametrize("scalar", ["2024-02-30", "0x_", "9" * 5000])
def test_a_taskfile_scalar_the_yaml_library_cannot_convert_does_not_stop_the_check(tmp_path: Path, scalar: str) -> None:
    files = {
        "Taskfile.yml": f"version: '3'\ntasks:\n  build:\n    desc: {scalar}\n  lint: echo\n",
        "README.md": "`task build` `task nope`\n",
    }
    assert _verdicts(_report(tmp_path, files), "README.md") == [("task build", "ok")]
    files["Taskfile.yml"] = f"version: {scalar}\ntasks:\n  build: echo\n"
    assert _verdicts(_report(tmp_path / "v", files), "README.md") == [
        ("task build", "not_checked"),
        ("task nope", "not_checked"),
    ]
