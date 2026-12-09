"""What an earlier command of a fence or doc changes for the commands after it: a directory change
the reader cannot follow leaves them where it cannot tell, and a command that may write a definition
file leaves the names its runner reads there unproven, so neither gives a false ``missing``."""

from __future__ import annotations

from pathlib import Path

import pytest
from doc_config import doc_config
from fake_repo_files import repo_files_on_disk

from stack_intel.doc_commands import (
    Creations,
    LocalPrograms,
    command_directories,
    command_mentions,
    fence_command_mentions,
)
from stack_intel.doc_refs import build_report

UNKNOWN = "runs in a directory outside the repository or not written literally"
REWRITTEN = "an earlier command of the doc may change the file that defines it"

# The tracked files of the repository the local programs are read from.
PROGRAMS = {
    "bootstrap.sh": "#!/bin/sh\ncp ../sibling/Makefile .\n",
    "configure": "#!/bin/sh\nsed s/@X@/1/ Makefile.in > Makefile\n",
    "bin/setup": "#!/bin/sh\nnpm pkg set scripts.y=true  # edits package.json\n",
    "scripts/setup.sh": '#!/bin/sh\n. "$(dirname "$0")/gen.sh"\n',
    "scripts/gen.sh": "#!/bin/sh\nprintf 'y:\\n' > justfile\n",
    "scripts/env.sh": "export X=1\n./scripts/loop.sh\n",
    "scripts/loop.sh": "./scripts/env.sh\necho Taskfile.yml\n",
    "tools/gen": "#!/bin/sh\ntouch package.json\n",
    "lint.sh": "#!/bin/sh\nruff check .\n",
}


def _creations() -> Creations:
    programs = LocalPrograms(PROGRAMS, PROGRAMS.get)
    return Creations(programs.runners)


def _last(text: str) -> tuple[str | None, str, str | None]:
    *_, (_, mention) = fence_command_mentions(text.split("\n"), _creations())
    return mention.directory, mention.verdict, mention.reason


@pytest.mark.parametrize(
    "text",
    [
        "if [ -d local ]; then cd local && make y; fi",
        "if [ -d local ]; then\n  cd local && make y\nfi",
        "if cd local; then make y; fi\nmake y",
        "for d in local; do cd $d && make y; done",
        "for d in local; do cd local && make y; done",
        "while true; do cd local && npm run y; break; done",
        "until false; do cd local && mise run y; done",
        'case "$1" in a) cd local && make y;; esac',
        "if [ -d local ]; then cd local; fi; make y",
        "builtin cd local && make y",
        "command cd local && make y",
        "command -p cd local && make y",
        "CDPATH= cd local && make y",
        "eval cd local && make y",
        'eval "$(direnv export bash)" && make y',
        "cd - && make y",
        "cd && make y",
        "cd -P local && make y",
        "pushd +1 && make y",
        "popd && make y",
        "cd loc[a] && make y",
        "cd $(git rev-parse --show-toplevel)/local && make y",
        "if [ -d local ]; then cd local && just y; fi",
        "builtin cd local && task y",
    ],
)
def test_a_directory_change_the_reader_cannot_follow_leaves_the_command_where_it_cannot_tell(text: str) -> None:
    assert _last(text) == (None, "unproven", UNKNOWN)


@pytest.mark.parametrize(
    ("text", "directory"),
    [
        ("cd backend && make x", "backend"),
        ("cd backend; npm run x", "backend"),
        ("(cd backend && make x)", "backend"),
        ("{ cd backend && make x; }", "backend"),
        ("pushd backend && make x", "backend"),
        ("\\cd backend && make x", "backend"),
        ("\\cd local && make y", "local"),
        ("if [ -d a ]; then echo a; fi; cd backend && make x", "backend"),
        ("for f in a b; do echo $f; done && cd backend && make x", "backend"),
        ("if true; then make y; fi\ncd backend && make x", "backend"),
    ],
)
def test_a_plain_cd_outside_any_compound_command_still_names_the_directory(text: str, directory: str) -> None:
    assert _last(text) == (directory, "check", None)


@pytest.mark.parametrize(
    "text",
    [
        "echo cd local && make y",
        "export CDPATH=x && make y",
        "make y",
        'git commit -m "cd local" && make y',
    ],
)
def test_a_command_that_only_names_cd_changes_no_directory(text: str) -> None:
    assert _last(text) == (None, "check", None)


def test_the_directory_of_each_command_follows_a_compound_cd() -> None:
    directories = [directory for _, directory in command_directories("if x; then cd web && ./run.sh; fi")]
    assert directories[-1] == "\0"


@pytest.mark.parametrize(
    ("first", "then"),
    [
        ("cp ../sibling/Makefile .", "make newr"),
        ("cp ../sibling/Makefile backend/", "make newr"),
        ("cp Makefile.example Makefile", "make newr"),
        ("mv ../sibling/package.json .", "npm run newr"),
        ("ln -sf ../sibling/Makefile", "make newr"),
        ("ln -s ../sibling/mise.toml mise.toml", "mise run newr"),
        ("install -m 644 ../x/Makefile .", "make newr"),
        ("rsync -a ../sibling/ .", "make newr"),
        ("cp -r ../sibling/. .", "make newr"),
        ("cp ../sibling/* .", "npm run newr"),
        ("sed -i '' 's/build/newr/' Makefile", "make newr"),
        ("sed -i.bak 's/build/newr/' package.json", "pnpm run newr"),
        ("sed --in-place 's/build/newr/' justfile", "just newr"),
        ("perl -pi -e 's/build/newr/' Taskfile.yml", "task newr"),
        ("truncate -s 0 Makefile", "make newr"),
        ("dd if=../x/Makefile of=Makefile", "make newr"),
        ("echo 'newr:' >> Makefile", "make newr"),
        ("tee pyproject.toml < ../x/pyproject.toml", "uv run newr"),
        ("curl -o Makefile https://example.com/Makefile", "make newr"),
        ("wget https://example.com/package.json", "npm test"),
        ("npm pkg set scripts.newr='echo hi'", "npm run newr"),
        ("pnpm pkg set scripts.newr=true", "pnpm run newr"),
        ("npm set-script newr 'echo hi'", "npm run newr"),
        ("perl Makefile.PL", "make newr"),
        ("cmake .", "make newr"),
        ("cmake -S . -B .", "make newr"),
        ("patch -p1 < fix.patch", "make newr"),
        ("git apply x.patch", "make newr"),
        ("git checkout other", "make newr"),
        ("git checkout -", "make newr"),
        ("git checkout -b feature origin/other", "make newr"),
        ("git switch other", "pnpm run newr"),
        ("git -C . pull", "make newr"),
        ("git am fix.mbox", "make newr"),
        ("git merge other", "just newr"),
        ("git rebase main", "task newr"),
        ("git reset --hard other", "make newr"),
        ("git restore --source other Makefile", "make newr"),
        ("git stash pop", "make newr"),
        ("git stash apply", "make newr"),
        ("git cherry-pick abc123", "mise run newr"),
        ("git revert abc123", "make newr"),
        ("./bootstrap.sh", "make newr"),
        ("../tools/gen", "npm run newr"),
        ("bin/setup", "npm run newr"),
        ("scripts/setup.sh", "just newr"),
        ("sh scripts/setup.sh", "just newr"),
        ("bash setup.sh", "just newr"),
        ("source scripts/env.sh", "task newr"),
        (". ./scripts/loop.sh", "task newr"),
        ("if [ ! -f Makefile ]; then ./configure; fi", "make newr"),
    ],
)
def test_a_command_that_may_write_a_definition_file_leaves_later_names_unproven(first: str, then: str) -> None:
    assert _last(f"{first}\n{then}") == (None, "unproven", REWRITTEN)


@pytest.mark.parametrize(
    "text",
    ["perl Makefile.PL && make newr", "cmake . && make newr", "cmake -B . && make newr"],
)
def test_a_generator_on_the_same_line_leaves_the_make_goal_unproven(text: str) -> None:
    assert _last(text) == (None, "unproven", REWRITTEN)


@pytest.mark.parametrize(
    ("first", "then"),
    [
        ("cat Makefile", "make newr"),
        ("head -n 5 package.json", "npm run newr"),
        ("grep newr Makefile", "make newr"),
        ("less justfile", "make newr"),
        ("wc -l Makefile", "make newr"),
        ("diff Makefile ../x/Makefile", "make newr"),
        ("ls Makefile", "make newr"),
        ("sed -n 1p Makefile", "make newr"),
        ("perl -ne 'print' Makefile", "make newr"),
        ("npm pkg get scripts", "npm run newr"),
        ("cmake -B build", "make newr"),
        ("cmake ..", "make newr"),
        ("cmake --system-information", "make newr"),
        ("cmake --system-information info.txt", "make newr"),
        ("cmake -P script.cmake", "make newr"),
        ("cmake -E echo hi", "make newr"),
        ("cmake --help", "make newr"),
        ("cmake --version", "make newr"),
        ("cp -r docs/. i18n/fr/current", "npm run newr"),
        ("rsync -a ../skel/ web/", "make newr"),
        ("patch(run_pipeline_orchestration)", "make newr"),
        ('source = "x"', "make newr"),
        ("x = cp(a, b)", "make newr"),
        ("with patch(target) as run:", "make newr"),
        ("cmake --build build", "make newr"),
        ("git diff", "make newr"),
        ("git log -p Makefile", "make newr"),
        ("git show HEAD:Makefile", "make newr"),
        ("git status", "make newr"),
        ("git stash", "make newr"),
        ("git stash push -m wip", "make newr"),
        ("git stash list", "make newr"),
        ("git restore Makefile", "make newr"),
        ("git checkout -- Makefile", "make newr"),
        ("git checkout -b feature", "make newr"),
        ("git switch -c feature", "make newr"),
        ("git reset --hard", "make newr"),
        ("git reset --hard HEAD", "make newr"),
        ("git reset HEAD~1", "make newr"),
        ("git reset --soft HEAD~1", "make newr"),
        ("git merge --abort", "make newr"),
        ("git apply --check x.patch", "make newr"),
        ("npm install", "make newr"),
        ("export X=1", "make newr"),
        ("cp .env.example .env", "make newr"),
        ("./bootstrap.sh", "npm run newr"),
        ("./lint.sh", "make newr"),
        ("./untracked.sh", "make newr"),
        ("./src/redis-server", "make newr"),
        ("sh fzf", "make newr"),
        ("bash DEST", "make newr"),
        ("source ~/.bashrc", "make newr"),
        (". $HOME/.cargo/env", "make newr"),
        ("curl -fsSL https://example.com/install.sh | sh", "make newr"),
        ("bash <(curl -fsSL https://example.com/install.sh)", "make newr"),
        ("bash -c './bootstrap.sh'", "make newr"),
        ("echo hi > out.txt", "make newr"),
        ("./...", "make newr"),
        ("./cmd/", "make newr"),
    ],
)
def test_a_command_that_writes_no_definition_file_leaves_later_names_checked(first: str, then: str) -> None:
    assert _last(f"{first}\n{then}") == (None, "check", None)


def test_a_named_definition_file_leaves_only_its_own_runner_unproven() -> None:
    found = fence_command_mentions(["cp ../x/Makefile .", "make newr", "npm run newr", "just newr"], _creations())
    assert [(m.runner, m.verdict) for _, m in found] == [("make", "unproven"), ("npm", "check"), ("just", "check")]


def test_a_file_a_runtime_runs_is_not_unproven_by_a_rewritten_definition_file() -> None:
    ((_, mention),) = fence_command_mentions(["git checkout other", "node app.js"], _creations())
    assert mention.verdict == "check"


def test_a_tree_copied_into_a_directory_counts_where_a_command_runs_in_it() -> None:
    created = _creations()
    fence_command_mentions(["cp -r ../skel/. web/app"], created)
    found = [
        m
        for line in ("cd web/app && npm run newr", "cd web && npm run newr", "npm run newr")
        for _, m in fence_command_mentions([line], created)
    ]
    assert [(m.directory, m.verdict) for m in found] == [("web/app", "unproven"), ("web", "check"), (None, "check")]


@pytest.mark.parametrize(
    "span",
    [
        "./bootstrap.sh",
        "./src/css/custom.css",
        "bin/setup",
        "Makefile",
        'source = "x"',
        ". Fix:",
        "./data:/app/data",
        "git stash pop",
        "git checkout other",
        "cp ../x/Makefile .",
        "patch(run_pipeline_orchestration)",
    ],
)
def test_a_code_span_writes_no_definition_file(span: str) -> None:
    created = _creations()
    command_mentions(span, created)
    assert [m.verdict for m in command_mentions("make newr", created)] == ["check"]
    assert [m.verdict for m in command_mentions("npm run newr", created)] == ["check"]


def test_a_writer_in_a_fence_that_reads_as_prose_does_not_count() -> None:
    created = _creations()
    fence_command_mentions(["Run git checkout other first, then", "see the notes."], created, labeled=False)
    assert [m.verdict for m in command_mentions("make newr", created)] == ["check"]


def test_a_local_program_is_followed_through_the_scripts_it_runs_and_a_cycle_ends() -> None:
    programs = LocalPrograms(PROGRAMS, PROGRAMS.get)
    assert programs.runners("./scripts/setup.sh") == frozenset({"just"})
    assert programs.runners("scripts/env.sh") == frozenset({"task"})
    assert programs.runners("./setup.sh", "scripts") == frozenset({"just"})
    assert programs.runners("./untracked.sh") == frozenset()


def _command_statuses(root: Path, files: dict[str, str]) -> list[tuple[str, str]]:
    files = {"Makefile": "build:\n\ttrue\n", "package.json": '{"scripts": {"build": "true"}}', **files}
    for rel, content in files.items():
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_text(content, encoding="utf-8")
    config = doc_config({"scope": ["**/*.md"], "reachability": None, "rules": [], "ignore": []})
    report = build_report(repo_files_on_disk(root), [], [], [], [], True, config)
    return [(r.text, r.status) for entry in report.docs.values() for r in entry.references if r.kind == "command"]


def test_the_reproductions_end_not_checked_and_plain_forms_still_resolve(tmp_path: Path) -> None:
    readme = "\n".join(
        [
            "Styles live in `./src/css/custom.css`.",
            "",
            "```sh",
            "npm run gone",
            "```",
            "",
            "```sh",
            "if [ -d local ]; then cd local && make y; fi",
            "make build",
            "make gone",
            "```",
            "",
            "```sh",
            "\\cd local && make y",
            "```",
            "",
            "```sh",
            "./lint.sh",
            "make gone",
            "```",
            "",
            "```sh",
            "./setup.sh",
            "make newr",
            "npm run gone",
            "```",
            "",
        ]
    )
    files = {"README.md": readme, "lint.sh": "ruff check .\n", "setup.sh": "cp ../x/Makefile .\n"}
    assert _command_statuses(tmp_path, files) == [
        ("npm run gone", "missing"),
        ("make y", "not_checked"),
        ("make build", "ok"),
        ("make gone", "not_checked"),
        ("make y", "skipped"),
        ("make gone", "missing"),
        ("make newr", "not_checked"),
        ("npm run gone", "missing"),
    ]
