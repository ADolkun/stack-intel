"""What an earlier command of a fence or doc changes for the commands after it: a directory change
the reader cannot follow leaves them where it cannot tell, and a command that may write a definition
file leaves the names its runner reads there unproven, so neither gives a false ``missing``."""

from __future__ import annotations

from pathlib import Path

import pytest
from doc_config import doc_config
from fake_repo_files import repo_files_on_disk

from stack_intel.doc_commands import Creations, command_directories, command_mentions, fence_command_mentions
from stack_intel.doc_refs import build_report

UNKNOWN = "runs in a directory outside the repository or not written literally"
REWRITTEN = "an earlier command of the doc may change the file that defines it"


def _last(text: str) -> tuple[str | None, str, str | None]:
    *_, (_, mention) = fence_command_mentions(text.split("\n"), Creations())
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
        ("patch -p1 < fix.patch", "make newr"),
        ("git apply x.patch", "make newr"),
        ("git checkout other", "make newr"),
        ("git checkout -b feature origin/other", "make newr"),
        ("git switch other", "pnpm run newr"),
        ("git -C . pull", "make newr"),
        ("git am fix.mbox", "make newr"),
        ("git merge other", "just newr"),
        ("git rebase main", "task newr"),
        ("git reset --hard other", "make newr"),
        ("git restore --source other Makefile", "make newr"),
        ("git stash pop", "make newr"),
        ("git stash", "make newr"),
        ("git cherry-pick abc123", "mise run newr"),
        ("git revert abc123", "make newr"),
        ("./bootstrap.sh", "make newr"),
        ("../tools/gen", "npm run newr"),
        ("sh scripts/setup.sh", "make newr"),
        ("bash setup.sh", "just newr"),
        ("source scripts/env.sh", "task newr"),
        (". ./env.sh", "make newr"),
        ("if [ ! -f Makefile ]; then ./configure; fi", "make newr"),
    ],
)
def test_a_command_that_may_write_a_definition_file_leaves_later_names_unproven(first: str, then: str) -> None:
    assert _last(f"{first}\n{then}") == (None, "unproven", REWRITTEN)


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
        ("git diff", "make newr"),
        ("git log -p Makefile", "make newr"),
        ("git show HEAD:Makefile", "make newr"),
        ("git status", "make newr"),
        ("git stash list", "make newr"),
        ("git checkout -b feature", "make newr"),
        ("git switch -c feature", "make newr"),
        ("git reset --soft HEAD~1", "make newr"),
        ("npm install", "make newr"),
        ("export X=1", "make newr"),
        ("cp .env.example .env", "make newr"),
        ("source ~/.bashrc", "make newr"),
        (". $HOME/.cargo/env", "make newr"),
        ("curl -fsSL https://example.com/install.sh | sh", "make newr"),
        ("bash -c 'echo hi'", "make newr"),
        ("echo hi > out.txt", "make newr"),
        ("./...", "make newr"),
        ("./cmd/", "make newr"),
    ],
)
def test_a_command_that_writes_no_definition_file_leaves_later_names_checked(first: str, then: str) -> None:
    assert _last(f"{first}\n{then}") == (None, "check", None)


def test_a_named_definition_file_leaves_only_its_own_runner_unproven() -> None:
    found = fence_command_mentions(["cp ../x/Makefile .", "make newr", "npm run newr", "just newr"], Creations())
    assert [(m.runner, m.verdict) for _, m in found] == [("make", "unproven"), ("npm", "check"), ("just", "check")]


def test_a_file_a_runtime_runs_is_not_unproven_by_a_rewritten_definition_file() -> None:
    ((_, mention),) = fence_command_mentions(["git checkout other", "node app.js"], Creations())
    assert mention.verdict == "check"


def test_a_writer_in_an_earlier_code_span_of_the_doc_counts() -> None:
    created = Creations()
    command_mentions("git checkout other", created)
    assert [m.verdict for m in command_mentions("make newr", created)] == ["unproven"]


def _command_statuses(root: Path, readme: str) -> list[tuple[str, str]]:
    files = {
        "Makefile": "build:\n\ttrue\n",
        "package.json": '{"scripts": {"build": "true"}}',
        "README.md": readme,
    }
    for rel, content in files.items():
        (root / rel).write_text(content, encoding="utf-8")
    config = doc_config({"scope": ["**/*.md"], "reachability": None, "rules": [], "ignore": []})
    report = build_report(repo_files_on_disk(root), [], [], [], [], True, config)
    return [(r.text, r.status) for entry in report.docs.values() for r in entry.references if r.kind == "command"]


def test_the_reproductions_end_not_checked_and_plain_forms_still_resolve(tmp_path: Path) -> None:
    readme = "\n".join(
        [
            "```sh",
            "if [ -d local ]; then cd local && make y; fi",
            "make build",
            "make gone",
            "```",
            "",
            "```sh",
            "sed -i '' 's/build/newr/' Makefile",
            "make newr",
            "npm run gone",
            "```",
            "",
        ]
    )
    assert _command_statuses(tmp_path, readme) == [
        ("make y", "not_checked"),
        ("make build", "ok"),
        ("make gone", "not_checked"),
        ("make newr", "not_checked"),
        ("npm run gone", "missing"),
    ]
