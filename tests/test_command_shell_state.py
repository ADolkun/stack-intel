"""What an earlier command of a fence or doc changes for the commands after it: a directory change
the reader cannot follow leaves them where it cannot tell, and a command that may write a definition
file leaves the names its runner reads there unproven, so neither gives a false ``missing``."""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest
from doc_config import doc_config
from fake_repo_files import repo_files_on_disk

from stack_intel import doc_commands
from stack_intel.doc_commands import (
    ALL_RUNNERS,
    UNKNOWN_DIR,
    Creations,
    FenceDirectories,
    LocalPrograms,
    command_directories,
    command_mentions,
    fence_command_mentions,
)
from stack_intel.doc_refs import build_report
from stack_intel.fact_store import FILE_NAME, CodeIdentity, FactStore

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
    "docs/build.md": "Run `make` to rebuild the Makefile.\n",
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
        ]
    )
    files = {"README.md": readme, "lint.sh": "ruff check .\n", "setup.sh": "cp ../x/Makefile .\n"}
    assert _command_statuses(tmp_path, files) == [
        ("npm run gone", "missing"),
        ("make gone", "missing"),
        ("make newr", "not_checked"),
        ("npm run gone", "missing"),
        ("make y", "not_checked"),
        ("make build", "ok"),
        ("make gone", "not_checked"),
        ("make y", "skipped"),
    ]


@pytest.mark.parametrize(
    "text",
    [
        "cd .. && make x",
        "cd backend && cd .. && make x",
        "cd a/b && cd ../c && make x",
        "cd a && cd ../.. && make x",
        "cd $X && cd .. && make x",
    ],
)
def test_a_cd_up_inside_a_line_is_unknown_as_the_shell_may_resolve_it_physically(text: str) -> None:
    assert _last(text) == (None, "unproven", UNKNOWN)


def _program_writes(script: str) -> frozenset[str]:
    files = {"setup.sh": script, "gen/a.sh": 'echo "y:" >> Makefile\n', "unpack.sh": "tar xzf x.tgz\n"}
    return LocalPrograms(files, files.get).runners("./setup.sh")


@pytest.mark.parametrize(
    "script",
    [
        "cp ../skel/* .",
        "cp -r ../skel/. .",
        "cp -r ../skel/ .",
        "cp -R ../skel ./",
        "mv ../skel/* .",
        'mv ../skel/* "$ROOT"',
        "ln -s ../skel/*",
        "install -m 644 ../skel/* .",
        "rsync -a ../skel/ .",
        "ditto ../skel .",
        "cp ../skel/*.mk ..",
        "tar xzf bundle.tgz",
        "tar -xzf bundle.tgz",
        "tar --extract -f bundle.tar",
        'tar -xf bundle.tar -C "$DEST"',
        "bsdtar -xf bundle.tar",
        "unzip bundle.zip",
        "unzip -o bundle.zip -d .",
        "cpio -idm < bundle.cpio",
        "7z x bundle.7z",
        'f=Make; printf "y:\\n" > ${f}file',
        'sed s/a/b/ Makefile.in > "$(echo Make)file"',
        'printf "y:\\n" >"${name}file"',
        "echo y: > Make$SUFFIX",
        'echo y: | tee -a "${f}file"',
        'find gen -name "*.sh" -exec sh {} \\;',
        "find . -name '*.in' -execdir ./render {} +",
        "git ls-files | xargs sed -i s/a/b/",
        'eval "$GENERATE"',
        "if [ -f x.tgz ]; then\n  tar xzf x.tgz\nfi",
        "sh ./unpack.sh",
        "sudo tar xzf x.tgz",
    ],
)
def test_a_tracked_program_that_writes_files_it_does_not_name_writes_every_runners(script: str) -> None:
    assert _program_writes(f"#!/bin/sh\n{script}\n") == ALL_RUNNERS


@pytest.mark.parametrize(
    "script",
    [
        "cp ../skel/* build/",
        "cp -r ../skel/. web/app",
        "rsync -a ../skel/ web/",
        "install -m 755 bin/* /usr/local/bin",
        "mv ../skel/* $HOME/.local/share",
        "cp a.txt b.txt",
        "cp ../x/README .",
        "tar xzf bundle.tgz -C vendor",
        "tar --extract --directory=vendor -f bundle.tar",
        "tar czf out.tgz .",
        "tar -tzf bundle.tgz",
        "unzip bundle.zip -d vendor",
        "7z x bundle.7z -ovendor",
        "7z a out.7z .",
        "cpio -o < list > out.cpio",
        "echo hi > out.log",
        'echo hi > "$HOME/.profile"',
        "echo hi 2>&1",
        "echo hi > /dev/null",
        'tmp=$(mktemp); echo hi > "$tmp"',
        'printf "y:\\n" >"$OUT"',
        "echo y: > `mktemp`",
        "echo y: > $(mktemp)",
        "echo y: | tee -a $TARGET",
        'echo y: | tee "$LOG" > /dev/null',
        "find . -name '*.pyc' -print",
        "ruff check .",
        "echo eval xargs",
    ],
)
def test_a_tracked_program_that_writes_nothing_unnamed_where_it_runs_is_no_writer(script: str) -> None:
    assert _program_writes(f"#!/bin/sh\n{script}\n") == frozenset()


def test_an_unnamed_write_counts_in_a_script_the_program_runs_and_no_deeper_than_the_depth_limit() -> None:
    files = {
        "a.sh": "./b.sh\n",
        "b.sh": "./c.sh\n",
        "c.sh": "./d.sh\n",
        "d.sh": "./e.sh\n",
        "e.sh": "tar xzf x.tgz\n",
    }
    programs = LocalPrograms(files, files.get)
    assert programs.runners("./b.sh") == ALL_RUNNERS
    assert programs.runners("./a.sh") == frozenset()


@pytest.mark.parametrize(
    "first",
    [
        "./autogen.sh && ./configure",
        "./configure --prefix=/usr",
        "../configure",
        "sh configure",
        "./config.status",
        "qmake",
        "qmake ../app.pro",
        "/opt/qt/bin/qmake",
        "if [ -x configure ]; then ./configure; fi",
    ],
)
def test_a_configure_style_generator_leaves_later_make_goals_unproven(first: str) -> None:
    assert _last(f"{first}\nmake y") == (None, "unproven", REWRITTEN)
    assert _last(f"{first} && make y") == (None, "unproven", REWRITTEN)


def test_a_configure_style_generator_writes_the_make_files_where_it_runs_and_below() -> None:
    created = Creations()
    fence_command_mentions(["cd build && ../configure"], created)
    found = [
        m
        for line in ("cd build && make y", "cd build/sub && make y", "cd web && make y", "make y", "npm run y")
        for _, m in fence_command_mentions([line], created)
    ]
    assert [(m.directory, m.verdict) for m in found] == [
        ("build", "unproven"),
        ("build/sub", "unproven"),
        ("web", "check"),
        (None, "check"),
        (None, "check"),
    ]


def _store(path: Path, code: str = "code-a") -> FactStore:
    return FactStore(path, identity=CodeIdentity(code, {}), imported={}, python="py-a")


def _count_scans(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    scanned: list[str] = []
    real = doc_commands._script_writes

    def counted(text: str) -> frozenset[doc_commands.Runner]:
        scanned.append(text)
        return real(text)

    monkeypatch.setattr(doc_commands, "_script_writes", counted)
    return scanned


def _stored_runners(store: FactStore, programs: dict[str, str] = PROGRAMS) -> frozenset[str]:
    found = LocalPrograms(programs, programs.get, store).runners("./scripts/setup.sh")
    store.close()
    return found


def test_a_program_text_read_once_is_read_from_the_store_in_the_next_process(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / FILE_NAME
    expected = LocalPrograms(PROGRAMS, PROGRAMS.get).runners("./scripts/setup.sh")
    assert expected == {"just"}
    assert _stored_runners(_store(path)) == expected
    scanned = _count_scans(monkeypatch)
    store = _store(path)
    assert _stored_runners(store) == expected
    assert scanned == []
    assert store.hits == 2


def test_an_edited_program_text_misses_the_store(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / FILE_NAME
    _stored_runners(_store(path))
    edited = {**PROGRAMS, "scripts/gen.sh": "#!/bin/sh\ntar xzf skel.tgz\n"}
    scanned = _count_scans(monkeypatch)
    assert _stored_runners(_store(path), edited) == ALL_RUNNERS
    assert scanned == [edited["scripts/gen.sh"]]


def test_a_program_text_stored_by_other_code_misses_the_store(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / FILE_NAME
    _stored_runners(_store(path))
    scanned = _count_scans(monkeypatch)
    assert _stored_runners(_store(path, code="code-b")) == {"just"}
    assert len(scanned) == 2


def test_a_locked_store_reads_every_program_text_again(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / FILE_NAME
    _stored_runners(_store(path))
    holder = sqlite3.connect(path, isolation_level=None)
    holder.execute("PRAGMA locking_mode = EXCLUSIVE")
    holder.execute("BEGIN EXCLUSIVE")
    try:
        scanned = _count_scans(monkeypatch)
        store = _store(path)
        assert LocalPrograms(PROGRAMS, PROGRAMS.get, store).runners("./scripts/setup.sh") == {"just"}
        assert len(scanned) == 2
        assert store.hits == 0
    finally:
        holder.execute("ROLLBACK")
        holder.close()


def test_a_tracked_configure_script_is_a_make_writer_and_one_a_script_runs_too() -> None:
    files = {"configure": "#!/bin/sh\necho configured\n", "autogen.sh": "autoreconf -i\n./configure\n"}
    programs = LocalPrograms(files, files.get)
    assert programs.runners("./configure") == frozenset({"make"})
    assert programs.runners("./autogen.sh") == frozenset({"make"})


def test_a_program_span_counts_until_its_section_ends() -> None:
    created = _creations()
    created.add_program_span("./bootstrap.sh", 20)
    created.add_program_span("./lint.sh", None)
    created.add_program_span("bootstrap.sh", None)
    created.add_program_span("docs/build.md", None)
    assert [m.verdict for m in command_mentions("make y", created)] == ["unproven"]
    assert [m.verdict for m in command_mentions("npm run y", created)] == ["check"]
    created.reach(20)
    assert [m.verdict for m in command_mentions("make y", created)] == ["check"]


def test_a_one_word_span_naming_a_writer_covers_its_section_and_no_other_span_does(tmp_path: Path) -> None:
    readme = "\n".join(
        [
            "# Tool",
            "",
            "## Setup",
            "",
            "Run `./bootstrap.sh` first, then `make one`.",
            "",
            "### Details",
            "",
            "```sh",
            "make two",
            "npm run gone",
            "```",
            "",
            "## Unpack",
            "",
            "Run `./unpack.sh`, `./lint.sh` and `sh ./bootstrap.sh`.",
            "",
            "```sh",
            "make three",
            "npm run gone",
            "```",
            "",
            "## Lint",
            "",
            "Run `./lint.sh` or `sh ./bootstrap.sh` first.",
            "",
            "```sh",
            "make four",
            "```",
            "",
            "## Notes",
            "",
            "See `./bootstrap.sh` for what it writes.",
            "",
            "```sh",
            "make five",
            "```",
            "",
        ]
    )
    files = {
        "README.md": readme,
        "bootstrap.sh": 'echo "one:" >> Makefile\n',
        "unpack.sh": "tar xzf ../bundle.tgz\n",
        "lint.sh": "ruff check .\n",
    }
    assert _command_statuses(tmp_path, files) == [
        ("make one", "not_checked"),
        ("make two", "not_checked"),
        ("npm run gone", "missing"),
        ("make three", "not_checked"),
        ("npm run gone", "not_checked"),
        ("make four", "missing"),
        ("make five", "missing"),
    ]


def test_each_inventory_writer_form_before_a_make_goal_ends_not_missing(tmp_path: Path) -> None:
    readme = "\n".join(
        [
            "```sh",
            "./copy.sh",
            "make y",
            "```",
            "",
            "```sh",
            "./autogen.sh && ./configure && make y",
            "```",
            "",
        ]
    )
    files = {"README.md": readme, "copy.sh": "cp ../skel/* .\n", "autogen.sh": "autoreconf -i\n"}
    assert _command_statuses(tmp_path, files) == [("make y", "not_checked"), ("make y", "not_checked")]
    files = {"README.md": "```sh\n./copy.sh\nmake y\n```\n", "copy.sh": "cp ../skel/* build/\n"}
    assert _command_statuses(tmp_path / "control", files) == [("make y", "missing")]


def test_a_fence_carries_the_directory_it_ends_in_to_later_fences() -> None:
    directories = FenceDirectories()
    for lines in (["cd web/app"], ["make x"], ["cd sub && make y"], ["cd $X"], ["make z"]):
        fence_command_mentions(lines, directories=directories)
    assert directories.places == ("web/app", "web/app/sub", UNKNOWN_DIR)
    ((_, mention),) = fence_command_mentions(["cd sub && make y"], directories=directories)
    assert mention.carried == directories.places
    assert mention.carried_directories() == ("web/app/sub", "web/app/sub/sub", UNKNOWN_DIR)


@pytest.mark.parametrize(
    "fences",
    [
        ["cd web && npm ci && cd .."],
        ["(cd web && npm ci)"],
        ["git clone https://example.com/me/proj.git && cd proj"],
        ["git clone --depth 1 git@example.com:me/proj.git", "cd proj"],
        ["git clone https://example.com/me/proj tool", "cd tool/web && cd .."],
        ["cd web &&\\\n  cd .."],
        ["echo cd web"],
    ],
)
def test_a_fence_that_ends_where_it_started_carries_nothing(fences: list[str]) -> None:
    directories = FenceDirectories()
    for fence in fences:
        fence_command_mentions(fence.split("\n"), directories=directories)
    assert (directories.where, directories.places) == (None, ())


def _carried(fences: list[str], files: dict[str, str], root: Path) -> list[tuple[str, str]]:
    readme = "\n\n".join(f"```sh\n{fence}\n```" for fence in fences) + "\n"
    return _command_statuses(root, {"README.md": readme, ".gitignore": "local/\n", **files})


@pytest.mark.parametrize(
    ("fences", "status"),
    [
        (["cd local", "make gone"], "not_checked"),
        (["cd nowhere", "make gone"], "not_checked"),
        (["cd $APP_DIR", "make gone"], "not_checked"),
        (["cd ~/src/app", "make gone"], "not_checked"),
        (["cd sub", "make y"], "not_checked"),
        (["cd sub && cd ..", "make gone"], "missing"),
        (["cd sub", "cd ..", "make gone"], "missing"),
        (["cd sub", "make gone"], "missing"),
        (["cd local", "make build"], "ok"),
        (["cd sub && make y && cd ..", "make gone"], "missing"),
        (["(cd local && make build)", "make gone"], "missing"),
        (["git clone https://example.com/me/proj.git && cd proj", "make gone"], "missing"),
        (["git clone https://example.com/me/proj.git", "cd proj/sub", "make gone"], "missing"),
    ],
)
def test_a_failure_after_a_fence_that_moved_stands_only_when_it_fails_from_there_too(
    fences: list[str], status: str, tmp_path: Path
) -> None:
    files = {"sub/Makefile": "y:\n\ttrue\n"}
    *_, (text, found) = _carried(fences, files, tmp_path)
    assert found == status, text


def test_a_doc_carries_every_directory_its_fences_end_in() -> None:
    directories = FenceDirectories()
    for index in range(12):
        fence_command_mentions([f"cd d{index}"], directories=directories)
    assert directories.places == tuple("/".join(f"d{i}" for i in range(end + 1)) for end in range(12))
    ((_, mention),) = fence_command_mentions(["make y"], directories=directories)
    assert len(mention.carried_directories()) == 12


@pytest.mark.parametrize(("command", "status"), [("make gone", "missing"), ("make y", "not_checked")])
def test_a_failure_after_many_fences_that_moved_is_resolved_from_each(
    command: str, status: str, tmp_path: Path
) -> None:
    fences = [f"cd d{index}" for index in range(10)] + [command]
    makefiles = {"/".join(f"d{i}" for i in range(end + 1)) + "/Makefile": "x:\n" for end in range(9)}
    makefiles["/".join(f"d{i}" for i in range(10)) + "/Makefile"] = "y:\n"
    assert _carried(fences, makefiles, tmp_path) == [(command, status)]


def _many_moves(root: Path, n: int, *, back: bool = False) -> Path:
    """A doc of ``n`` fences that each end in another directory (``back``: where they started), then
    ``n`` failing commands."""
    moves = [f"cd d{index}" + (" && cd .." if back else "") for index in range(n)]
    fences = [moves[0], *(move.replace("cd ", "cd ../", not back) for move in moves[1:])]
    fences += [f"npm run gone{index}" for index in range(n)]
    for directory in ("", *(f"d{index}" for index in range(n))):
        (root / directory).mkdir(parents=True, exist_ok=True)
        (root / directory / "package.json").write_text('{"scripts": {"y": "true"}}', encoding="utf-8")
    readme = "\n\n".join(f"```sh\n{fence}\n```" for fence in fences) + "\n"
    (root / "README.md").write_text(readme, encoding="utf-8")
    return root


def test_a_doc_checks_its_failures_from_a_bounded_number_of_carried_directories(tmp_path: Path) -> None:
    statuses = _command_statuses(_many_moves(tmp_path, 100), {})
    assert len(statuses) == 100
    assert {status for _, status in statuses[:70]} == {"missing"}
    assert {status for _, status in statuses[-20:]} == {"not_checked"}


def test_a_report_focused_on_one_line_spends_the_carry_budget_of_the_lines_before_it(tmp_path: Path) -> None:
    """The budget runs out over the commands before the last one, which the whole report leaves
    ``not_checked``; a report focused on the last line must give it the same verdict."""
    from stack_intel.doc_refs import DocIndex

    root = _many_moves(tmp_path, 100)
    for rel, content in {"Makefile": "build:\n\ttrue\n", "package.json": '{"scripts": {"build": "true"}}'}.items():
        (root / rel).write_text(content, encoding="utf-8")
    repo = repo_files_on_disk(root)
    config = doc_config({"scope": ["**/*.md"], "reachability": None, "rules": [], "ignore": []})
    whole = build_report(repo, [], [], [], [], True, config)
    last = whole.docs["README.md"].references[-1]
    assert (last.text, last.status) == ("npm run gone99", "not_checked")
    lines = {"README.md": (range(last.line, last.line + 1),)}
    focused = DocIndex(root).report(repo, [], [], [], [], True, config, only=["README.md"], lines=lines)
    (held,) = [ref for ref in focused.docs["README.md"].references if ref.kind == "command"]
    assert held == last


@pytest.mark.scaling
def test_failures_after_many_fences_that_moved_cost_like_failures_after_fences_that_came_back(
    tmp_path: Path,
) -> None:
    import scaling_check

    config = doc_config({"scope": ["**/*.md"], "reachability": None, "rules": [], "ignore": []})
    moved = repo_files_on_disk(_many_moves(tmp_path / "moved", 300))
    back = repo_files_on_disk(_many_moves(tmp_path / "back", 300, back=True))
    scaling_check.assert_costs_like(moved, back, lambda repo: build_report(repo, [], [], [], [], True, config), 2.0)


@pytest.mark.parametrize(
    ("before", "span", "status"),
    [
        ("cd local", "make gone", "not_checked"),
        ("cd $APP_DIR", "make gone", "not_checked"),
        ("cd sub", "make gone", "missing"),
        ("cd sub && cd ..", "make gone", "missing"),
    ],
)
def test_a_span_after_a_fence_that_moved_is_checked_from_there_too(
    before: str, span: str, status: str, tmp_path: Path
) -> None:
    readme = f"```sh\n{before}\n```\n\nThen run `{span}`.\n"
    files = {"README.md": readme, ".gitignore": "local/\n", "sub/Makefile": "y:\n\ttrue\n"}
    assert _command_statuses(tmp_path, files) == [(span, status)]


@pytest.mark.parametrize(
    ("fence", "files"),
    [
        (
            "cd components && npm ci && cd .. && npm run dev",
            {"frontend/package.json": '{"scripts": {"dev": "vite"}}', "frontend/components/x.ts": ""},
        ),
        ("cd web || cd .. && make y", {"web/Makefile": "y:\n\ttrue\n"}),
        ("cd web && npm start & cd .. && make y", {"web/Makefile": "y:\n\ttrue\n"}),
    ],
)
def test_a_cd_up_inside_a_line_gives_no_failure_main_does_not(
    fence: str, files: dict[str, str], tmp_path: Path
) -> None:
    files = {"README.md": f"```sh\n{fence}\n```\n", **files}
    assert all(status != "missing" for _, status in _command_statuses(tmp_path, files))


@pytest.mark.os_dependent
def test_make_dir_up_from_a_symlinked_directory_gives_no_failure(tmp_path: Path) -> None:
    (tmp_path / "real" / "deep").mkdir(parents=True)
    (tmp_path / "real" / "deep" / "x.txt").write_text("", encoding="utf-8")
    (tmp_path / "link").symlink_to("real/deep", target_is_directory=True)
    files = {"README.md": "```sh\ncd link && make -C .. y\n```\n", "real/Makefile": "y:\n\ttrue\n"}
    assert all(status != "missing" for _, status in _command_statuses(tmp_path, files))
