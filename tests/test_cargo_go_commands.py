"""cargo and go commands in docs, end to end on ``polyglot_fixtures.COMMANDS_REPO``:
the verdict of every form. Each ``missing`` and ``ok`` row is one the real cargo
1.100 and go 1.27 agree with (``tests/command_oracle.py`` runs them).
"""

from __future__ import annotations

import dataclasses
from collections.abc import Mapping
from pathlib import Path

import pytest
from command_layouts import LAYOUTS, Layout, write_layout
from doc_config import doc_config
from fake_repo_files import repo_files_on_disk
from fixture_repo import hermetic_git
from polyglot_fixtures import COMMANDS_REPO, commands_repo

from stack_intel.doc_commands import command_mentions
from stack_intel.doc_refs import DocReport, Reference, build_report
from stack_intel.repo_files import list_repo_files

pytestmark = pytest.mark.os_dependent

Row = tuple[str, str, str | None, str]

ALL_DOCS: dict[str, object] = {"scope": ["**/*.md"], "reachability": None, "rules": [], "ignore": []}

# Research section 8's cargo rows (cargo 1.100.1) and review S9's options.
CARGO_FORMS: list[tuple[str, list[Row]]] = [
    ("cargo nextest run", [("cargo", "nextest", None, "check")]),
    ("cargo run --bin worker", [("cargo", "worker", None, "check")]),
    ("cargo run --bin=worker -- --port 1", [("cargo", "worker", None, "check")]),
    ("cargo r --bin worker", [("cargo", "r", None, "check")]),
    ("cargo run serve -p 8080", []),
    ("cargo run --bin admin serve -p 8080", [("cargo", "admin", None, "check")]),
    ("cargo run serve --bin gone", []),
    ("cargo run --example demo", [("cargo", "demo", None, "check")]),
    ("cargo run -p app", [("cargo", "app", None, "check")]),
    ("cargo run -papp", [("cargo", "app", None, "check")]),
    ("cargo run --package app@1.2.0", [("cargo", "app", None, "check")]),
    ("cargo run -p app --bin admin", [("cargo", "app", None, "check"), ("cargo", "admin", None, "unchecked")]),
    ("cargo run --release -F x --features y -j 4 --bin admin", [("cargo", "admin", None, "check")]),
    ("cargo build -p app", [("cargo", "app", None, "check")]),
    ("cargo test --workspace -p app -p core", [("cargo", "app", None, "check"), ("cargo", "core", None, "check")]),
    ("cargo check -p app", [("cargo", "app", None, "check")]),
    ("cargo doc --no-deps -p app", [("cargo", "app", None, "check")]),
    ("cargo xtask dist --release", [("cargo", "xtask", None, "check")]),
    ("cargo -q seed", [("cargo", "seed", None, "check")]),
    ("cargo --color never run --bin admin", [("cargo", "admin", None, "check")]),
    ("cd crates/app && cargo run --bin admin", [("cargo", "admin", "crates/app", "check")]),
    ("cargo build", []),
    ("cargo run", []),
    ("cargo run --bin", []),
    ("cargo install ripgrep", []),
    ("cargo --version", []),
    ("cargo --list", []),
    ("cargo --mystery run --bin admin", []),
    ("cargo +nightly run --bin admin", [("cargo", "admin", None, "unchecked")]),
    ("cargo --config alias.x=1 run --bin admin", [("cargo", "admin", None, "unchecked")]),
    ("cargo -Z unstable-options run --bin admin", [("cargo", "admin", None, "unchecked")]),
    ("cargo -C crates/app run --bin admin", [("cargo", "admin", None, "unchecked")]),
    ("cargo run --manifest-path a/Cargo.toml --bin admin", [("cargo", "admin", None, "unchecked")]),
    ("cargo run --lockfile-path x.lock -p app", [("cargo", "app", None, "unchecked")]),
    ("cargo run --mystery --bin admin", [("cargo", "admin", None, "unchecked")]),
    ("cargo run -p 'g*'", [("cargo", "g*", None, "unchecked")]),
    ("cargo run -p app:1.0.0", [("cargo", "app:1.0.0", None, "unchecked")]),
    ("cargo run --bin $BIN", [("cargo", "$BIN", None, "skipped")]),
    ("CARGO_ALIAS_X='run' cargo x", [("cargo", "x", None, "unchecked")]),
    ("RUSTUP_TOOLCHAIN=nightly cargo run --bin admin", [("cargo", "admin", None, "unchecked")]),
    ("RUSTFLAGS=-Dwarnings cargo run --bin admin", [("cargo", "admin", None, "check")]),
]

# Research section 8's go rows (go 1.27.4).
GO_FORMS: list[tuple[str, list[Row]]] = [
    ("go run ./cmd/server", [("go", "./cmd/server", None, "check")]),
    ("go run ./cmd/server --port 8080 ./arg", [("go", "./cmd/server", None, "check")]),
    ("go run main.go util.go -v", [("go", "main.go", None, "check"), ("go", "util.go", None, "check")]),
    ("go build -o bin/app ./cmd/app", [("go", "./cmd/app", None, "check")]),
    ("go test ./... -run TestX -count=1", [("go", "./...", None, "check")]),
    ("go test ./a ./b/...", [("go", "./a", None, "check"), ("go", "./b/...", None, "check")]),
    ("go test ./a -args ./b", [("go", "./a", None, "check")]),
    ("go vet ./internal/...", [("go", "./internal/...", None, "check")]),
    ("go generate ./...", [("go", "./...", None, "check")]),
    ("go build .", [("go", ".", None, "check")]),
    ("go test ../sibling", [("go", "../sibling", None, "check")]),
    ("go -C backend run ./cmd/api", [("go", "./cmd/api", "backend", "check")]),
    ("go run -C backend ./cmd/api", [("go", "./cmd/api", "backend", "check")]),
    ("go build -C=backend ./...", [("go", "./...", "backend", "check")]),
    ("go tool stringer -type=Kind", [("go", "stringer", None, "check")]),
    ("go tool -n vet", [("go", "vet", None, "unchecked")]),
    ("go run example.com/shop/cmd/server", [("go", "example.com/shop/cmd/server", None, "unchecked")]),
    ("go run cmd/server", [("go", "cmd/server", None, "unchecked")]),
    ("go install ./cmd/server", [("go", "./cmd/server", None, "unchecked")]),
    ("go test -mystery ./a", [("go", "./a", None, "unchecked")]),
    ("go test -mystery=1 ./a", [("go", "./a", None, "check")]),
    ("go run ./cmd/$NAME", [("go", "./cmd/$NAME", None, "skipped")]),
    ("GOFLAGS=-mod=vendor go run ./cmd/a", [("go", "./cmd/a", None, "unchecked")]),
    ("GOWORK=off go run ./cmd/a", [("go", "./cmd/a", None, "unchecked")]),
    ("GOOS=linux go build ./cmd/a", [("go", "./cmd/a", None, "check")]),
    ("go build", []),
    ("go mod tidy", []),
    ("go version", []),
    ("go tool", []),
    ("go -x run ./a", []),
]


@pytest.mark.parametrize(("text", "expected"), [*CARGO_FORMS, *GO_FORMS])
def test_what_a_command_mentions(text: str, expected: list[Row]) -> None:
    assert [(m.runner, m.name, m.directory, m.verdict) for m in command_mentions(text)] == expected


@pytest.mark.parametrize("text", [text for text, expected in [*CARGO_FORMS, *GO_FORMS] if expected])
def test_every_unchecked_form_says_why(text: str) -> None:
    for mention in command_mentions(text):
        assert (mention.reason is None) == (mention.verdict == "check"), text


@pytest.mark.parametrize(
    ("text", "kinds"),
    [
        ("cargo run -p app --bin admin --example demo", ["package", "bin", "example"]),
        ("cargo build -p app", ["dependency"]),
        ("cargo xtask dist", ["subcommand"]),
        ("go run ./cmd/a", ["path"]),
        ("go tool gen", ["tool"]),
    ],
)
def test_what_a_cargo_or_go_mention_names(text: str, kinds: list[str]) -> None:
    assert [m.kind for m in command_mentions(text)] == kinds


def test_a_cargo_subcommand_keeps_the_words_its_alias_runs_with() -> None:
    (mention,) = command_mentions("cargo xtask dist --release")
    assert mention.args == ("dist", "--release")


def _report(tmp_path: Path, files: Mapping[str, str], links: Mapping[str, str] | None = None) -> DocReport:
    """The docs check of ``files``; ``links``: tracked symbolic links to the targets given, which
    git lists as files.
    """
    for rel, text in files.items():
        path = tmp_path / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    for rel, target in (links or {}).items():
        (tmp_path / rel).symlink_to(target)
    repo = repo_files_on_disk(tmp_path)
    linked = frozenset(links or ())
    repo = dataclasses.replace(repo, files=repo.files | linked, tracked=repo.tracked | linked)
    report = build_report(repo, [], [], [], [], frontend_available=True, config=doc_config(ALL_DOCS))
    assert report.diagnostics == []
    return report


def _commands(report: DocReport, doc: str) -> list[Reference]:
    return [ref for ref in report.docs[doc].references if ref.kind == "command"]


def _verdicts(report: DocReport, doc: str) -> list[tuple[str, str]]:
    return [(ref.text, ref.status) for ref in _commands(report, doc)]


CARGO = [
    ("cargo run --bin app", "ok"),
    ("cargo run --bin app-admin", "ok"),
    ("cargo run --bin seed", "ok"),
    ("cargo run --bin worker", "not_checked"),
    ("cargo run --bin gone", "unresolved"),
    ("cargo run --bin app_admin", "unresolved"),
    ("cargo run --example demo", "ok"),
    ("cargo run --example nope", "unresolved"),
    ("cargo run -p worker", "ok"),
    ("cargo run -p ghost", "unresolved"),
    ("cargo run -p app@0.1.0", "ok"),
    ("cargo run -p shared", "ok"),
    ("cargo run --package=xtask -- hello", "ok"),
    ("cargo xtask hello", "ok"),
    ("cargo seed", "ok"),
    ("cargo again", "ok"),
    ("cargo demo", "ok"),
    ("cargo gone", "unresolved"),
    ("cargo r --bin seed", "ok"),
    ("cargo r --bin gone", "unresolved"),
    ("cargo fmt", "not_checked"),
    ("cargo +nightly run --bin gone", "not_checked"),
    ("cargo --config alias.x=1 run --bin gone", "not_checked"),
    ("cargo run --manifest-path crates/app/Cargo.toml --bin gone", "not_checked"),
    ("cargo run -Z unstable-options --bin gone", "not_checked"),
    ("cargo -C crates/worker run --bin gone", "not_checked"),
    ("cargo run -p 'g*'", "not_checked"),
    ("cargo run --bin gone", "not_checked"),
    ("cargo run --bin worker", "ok"),
    ("cargo run --bin app-admin", "unresolved"),
    ("cargo build -p shared", "ok"),
    ("cargo build -p serde", "not_checked"),
    ("cargo test -p ghost", "not_checked"),
]
GO = [
    ("go run ./cmd/server", "not_checked"),
    ("go run ./cmd/gone", "unresolved"),
    ("go -C go run ./cmd/server", "ok"),
    ("go run -C go ./cmd/server", "ok"),
    ("go -C go run ./cmd/gone", "unresolved"),
    ("go -C go test ./...", "ok"),
    ("go -C go build ./cmd/...", "ok"),
    ("go -C go build ./nope/...", "unresolved"),
    ("go -C go test ./nope", "unresolved"),
    ("go -C go vet ./internal/store", "ok"),
    ("go -C go run ./cmd/server/main.go", "ok"),
    ("go -C go run ./cmd/gone/main.go", "unresolved"),
    ("go -C go run ./empty", "not_checked"),
    ("go -C go run ./plugins/extra/cmd/extra", "ok"),
    ("go -C go tool gen", "ok"),
    ("go -C go tool vet", "ok"),
    ("go -C go tool nope", "not_checked"),
    ("go -C services/api run ./cmd/api", "ok"),
    ("go -C services/api run ./cmd/server", "not_checked"),
    ("go install ./cmd/server", "not_checked"),
    ("go run example.com/shop/cmd/server", "not_checked"),
    ("go run cmd/server", "not_checked"),
    ("go -C go run ./cmd/gone", "not_checked"),
    ("go -C go test -coverprofile ./cover.out ./...", "ok"),
    ("go -C go test -mystery ./nope", "not_checked"),
]


@pytest.fixture(scope="module")
def report(tmp_path_factory: pytest.TempPathFactory) -> DocReport:
    return _report(tmp_path_factory.mktemp("commands"), commands_repo())


def test_every_cargo_form(report: DocReport) -> None:
    assert _verdicts(report, "README.md") == CARGO


def test_every_go_form(report: DocReport) -> None:
    assert _verdicts(report, "docs/go.md") == GO


def test_a_doc_runs_from_its_own_directory(report: DocReport) -> None:
    assert sorted(_verdicts(report, "crates/worker/README.md")) == [
        ("cargo run --bin gone", "unresolved"),
        ("cargo run --bin worker", "ok"),
    ]
    assert sorted(_verdicts(report, "go/README.md")) == [
        ("go run ./cmd/gone", "unresolved"),
        ("go run ./cmd/server", "ok"),
        ("go test ./...", "ok"),
    ]


def test_a_go_path_only_another_module_has_is_not_checked(tmp_path: Path) -> None:
    """Review B4: the root README cannot mean services/api, but the reader may run it there."""
    files = {
        "services/api/go.mod": "module example.com/api\n\ngo 1.27\n",
        "services/api/cmd/server/main.go": "package main\n\nfunc main() {}\n",
        "README.md": "Start it with `go run ./cmd/server`.\n",
    }
    (ref,) = _commands(_report(tmp_path, files), "README.md")
    assert (ref.status, ref.detail) == (
        "not_checked",
        "services/api/cmd/server exists, when run from services/api; the doc names no directory",
    )


def test_a_bin_of_a_member_cargo_run_does_not_search_names_the_package(report: DocReport) -> None:
    ref = next(ref for ref in _commands(report, "README.md") if ref.text == "cargo run --bin worker")
    assert ref.detail == (
        "a bin target of package worker (crates/worker/Cargo.toml), when run from crates/worker; "
        "the doc names no directory"
    )
    assert ref.fix == "name the package: cargo run -p worker --bin worker"


def test_a_missing_name_says_where_cargo_and_go_looked(report: DocReport) -> None:
    by_text: dict[str, Reference] = {}
    for ref in _commands(report, "README.md") + _commands(report, "docs/go.md"):
        by_text.setdefault(ref.text, ref)
    not_proof = (
        "; not proof it is gone: cargo may run a target the repository does not show: a generated or ignored"
        " file, a package outside the repository, or one the doc builds first"
    )
    assert by_text["cargo run --bin gone"].detail == (
        "no bin target 'gone' in the packages cargo run searches from the repository root (app)" + not_proof
    )
    assert by_text["cargo run -p ghost"].detail == "no package 'ghost' in the workspace of Cargo.toml" + not_proof
    assert by_text["cargo gone"].detail == (
        "the alias 'gone' in .cargo/config.toml runs `cargo run --bin gone`: "
        "no bin target 'gone' in the packages cargo run searches from the repository root (app)" + not_proof
    )
    assert by_text["go run ./cmd/gone"].detail == (
        "no directory go/cmd/gone (from go); not proof it is gone: go may build a package the repository does"
        " not show: files a generator writes or git ignores, or a module of another repository"
    )


def _cargo_repo(**files: str) -> dict[str, str]:
    base = {key: value for key, value in COMMANDS_REPO.items() if not key.startswith(("go/", "services/"))}
    return {**base, **files}


@pytest.mark.parametrize(
    ("files", "text", "detail"),
    [
        pytest.param(
            {"crates/broken/Cargo.toml": "[package\n"},
            "cargo run --bin gone",
            "crates/broken/Cargo.toml could not be read",
            id="a manifest that does not parse",
        ),
        pytest.param(
            {"vendor/tool/Cargo.toml": '[package]\nname = "tool"\n[[bin]]\npath = "x.rs"\n'},
            "cargo run --bin gone",
            "the workspace at Cargo.toml does not list vendor/tool as a member, so cargo rejects it",
            id="a target that may have any name",
        ),
        pytest.param(
            {"other/Cargo.toml": '[package]\nname = "ghost"\nversion = "0.1.0"\n'},
            "cargo run -p ghost",
            "the workspace at Cargo.toml does not list other as a member, so cargo rejects it",
            id="a package of another workspace",
        ),
    ],
)
def test_what_the_reader_cannot_settle_is_not_checked(
    tmp_path: Path, files: dict[str, str], text: str, detail: str
) -> None:
    (ref,) = _commands(_report(tmp_path, _cargo_repo(**files, **{"README.md": f"`{text}`\n"})), "README.md")
    assert ref.status == "not_checked"
    assert (ref.detail or "").startswith(detail)


@pytest.mark.parametrize(
    "doc",
    [
        "```sh\ncargo new scratch\ncargo run --bin scratch\n```\n",
        "```sh\ncargo init --name scratch\ncargo run -p scratch\n```\n",
    ],
)
def test_a_package_an_earlier_command_creates_is_not_checked(tmp_path: Path, doc: str) -> None:
    (ref,) = list(_commands(_report(tmp_path, _cargo_repo(**{"README.md": doc})), "README.md"))
    assert (ref.status, ref.detail) == ("not_checked", "an earlier command of the doc may create it")


def test_a_go_directory_go_generate_may_create_is_not_checked(tmp_path: Path) -> None:
    files = {"go.mod": "module a\n", "README.md": "```sh\ngo generate ./...\ngo run ./gen/server\n```\n"}
    refs = _commands(_report(tmp_path, files), "README.md")
    assert [(ref.text, ref.status) for ref in refs] == [
        ("go generate ./...", "ok"),
        ("go run ./gen/server", "not_checked"),
    ]


def test_cargo_build_does_not_make_a_go_directory(tmp_path: Path) -> None:
    files = {
        "go.mod": "module a\n",
        "cmd/app/main.go": "package main\n",
        "README.md": "```sh\ngo build ./...\ngo run ./cmd/gone\n```\n",
    }
    assert _verdicts(_report(tmp_path, files), "README.md") == [
        ("go build ./...", "ok"),
        ("go run ./cmd/gone", "unresolved"),
    ]


def test_a_go_path_under_a_tracked_link_is_not_checked(tmp_path: Path) -> None:
    files = {"go.mod": "module a\n", "real/cmd/x/main.go": "package main\n", "README.md": "`go run ./linked/cmd/y`\n"}
    (ref,) = _commands(_report(tmp_path, files, {"linked": "real"}), "README.md")
    assert (ref.status, ref.detail) == ("not_checked", "linked is a file, which may be a link to a directory")


@pytest.mark.parametrize(
    ("files", "text", "detail"),
    [
        ({"README.md": "`cargo run --bin x`\n"}, "cargo run --bin x", "the repository has no Cargo.toml"),
        ({"README.md": "`go run ./cmd/x`\n"}, "go run ./cmd/x", "the repository has no go.mod"),
    ],
)
def test_a_repository_without_the_project_file_is_not_checked(
    tmp_path: Path, files: dict[str, str], text: str, detail: str
) -> None:
    (ref,) = _commands(_report(tmp_path, files), "README.md")
    assert (ref.text, ref.status, ref.detail) == (text, "not_checked", detail)


@pytest.mark.parametrize("layout", LAYOUTS, ids=[layout.name for layout in LAYOUTS])
def test_what_the_listing_does_not_show_is_never_missing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, layout: Layout
) -> None:
    """Each layout's commands succeed with the real tools (``tests/command_oracle.py``)."""
    hermetic_git(monkeypatch, tmp_path / "home")
    root = write_layout(tmp_path, layout)
    report = build_report(list_repo_files(root), [], [], [], [], frontend_available=True, config=doc_config(ALL_DOCS))
    assert report.diagnostics == []
    assert sorted(_verdicts(report, "README.md")) == sorted(layout.verdicts)


@pytest.mark.parametrize(
    "text",
    ["`cargo xtask dist`", "`cargo b`", "`cargo t`"],
)
def test_an_alias_whose_project_is_below_the_root_has_no_fix_and_no_crash(tmp_path: Path, text: str) -> None:
    files = {
        "rust/Cargo.toml": '[package]\nname = "app"\nversion = "0.1.0"\n',
        "rust/.cargo/config.toml": '[alias]\nxtask = "build"\n',
        "README.md": f"{text}\n",
    }
    (ref,) = _commands(_report(tmp_path, files), "README.md")
    assert (ref.status, ref.fix) == ("not_checked", None)


@pytest.mark.parametrize(
    "text", ["make <target name>", "npm run <script name>", "mise run <task name>", "cargo run --example <a b>"]
)
def test_a_placeholder_the_shell_splits_is_skipped(text: str) -> None:
    (mention,) = command_mentions(text)
    assert (mention.name, mention.verdict) == ("name>" if "name" in text else "b>", "skipped")


REDIRECT_REPO = {
    "Makefile": "a:\n\ttrue\nbuild:\n\ttrue\n",
    "mise.toml": '[tasks.lint]\nrun = "true"\n',
    "package.json": '{"name": "web", "scripts": {"dev": "true"}}\n',
}


@pytest.mark.parametrize(
    ("text", "verdicts"),
    [
        ("make gone<b", [("gone", "missing")]),
        ("make gone<in.txt build", [("gone", "missing"), ("build", "ok")]),
        ("mise run gone<x", [("gone", "missing")]),
        ("make a<b", [("a", "ok")]),
        ("make <target>", [("<target>", "skipped")]),
        ("make <target name>", [("name>", "skipped")]),
        ("make gone>log.txt", [("gone", "missing")]),
        ("npm run gone 2>err", [("gone", "missing")]),
    ],
)
def test_a_redirect_attached_to_a_name_is_split_off_as_the_shell_does(
    tmp_path: Path, text: str, verdicts: list[tuple[str, str]]
) -> None:
    refs = _commands(_report(tmp_path, {**REDIRECT_REPO, "README.md": f"`{text}`\n"}), "README.md")
    assert [(mention.name, ref.status) for ref, mention in zip(refs, command_mentions(text), strict=True)] == verdicts


@pytest.mark.parametrize(
    ("text", "names"),
    [
        ("go vet ./int...", [("./int...", "skipped")]),
        ("go test ./a -run TestX -v ./b", [("./a", "check")]),
        ("go build -overlay o.json ./virtual", [("./virtual", "unchecked")]),
        ("go build ./a/... ./b", [("./a/...", "check"), ("./b", "check")]),
    ],
)
def test_go_patterns_flags_and_overlays(text: str, names: list[tuple[str, str]]) -> None:
    assert [(m.name, m.verdict) for m in command_mentions(text)] == names


def test_an_absent_target_git_ignores_is_local_only(tmp_path: Path) -> None:
    files = {
        "Cargo.toml": '[package]\nname = "app"\nversion = "0.1.0"\n',
        "src/main.rs": "fn main() {}\n",
        "README.md": "`cargo run --bin schema` and `cargo run --example gone`\n",
    }
    for rel, text in files.items():
        (tmp_path / rel).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / rel).write_text(text, encoding="utf-8")
    repo = dataclasses.replace(repo_files_on_disk(tmp_path), ignored_paths=frozenset({"src/bin/schema.rs"}))
    report = build_report(repo, [], [], [], [], frontend_available=True, config=doc_config(ALL_DOCS))
    assert sorted(_verdicts(report, "README.md")) == [
        ("cargo run --bin schema", "local_only"),
        ("cargo run --example gone", "unresolved"),
    ]
    asked = set().union(*repo.asked)
    assert {"src/bin/schema.rs", "src/bin/schema/main.rs", "examples/gone.rs", "examples/gone/main.rs"} <= asked
    assert len(repo.asked) == 1, "one git check-ignore for every mention"
