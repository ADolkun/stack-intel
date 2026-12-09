"""Docs that name Rust and Go code: names the code defines or uses pass, a Rust ``::`` path
never fails, a Go name fails only through a package or type whose members the repository
shows, a name only code the repository does not track may define does not fail, and the Rust
and Go file names and extensions are paths only where that language's code is tracked."""

from __future__ import annotations

from pathlib import Path

import pytest
from polyglot_fixtures import RUST_GO_REPO, refs, report

from stack_intel import native_symbols
from stack_intel.doc_refs import DocIndex
from stack_intel.doc_rules import symbol_mention


def status_of(tmp_path: Path, text: str, files: dict[str, str] = RUST_GO_REPO, **kwargs) -> str:
    return refs(report(tmp_path, f"`{text}`\n", files, **kwargs))[text].status


@pytest.mark.parametrize(
    "text",
    [
        "AppState",
        "health()",
        "AppState::new",
        "AppState::new()",
        "crate::config::Settings",
        "crate::config::load()",
        "server::config::load()",
        "Status::Active",
        "Status::Stopped()",
        "NewServer()",
        "Server.Start",
        "Server.Addr",
        "server.NewServer",
        "server.Server.Start",
        "AppState.name",
        "Router::new()",
        "Self::new()",
    ],
)
def test_names_the_code_defines_or_uses_pass(tmp_path: Path, text: str) -> None:
    ref = refs(report(tmp_path, f"`{text}`\n"))[text]
    assert ref.status == "ok", ref


@pytest.mark.parametrize(
    "text",
    ["GoneState", "vanished()", "GoneInComment", "BlockOnly", "GoneServer", "Server.StartAll", "server.GoneFunc"],
)
def test_names_the_code_does_not_have_fail_with_a_fix(tmp_path: Path, text: str) -> None:
    ref = refs(report(tmp_path, f"`{text}`\n"))[text]
    assert ref.status == "missing", ref
    assert ref.fix


def test_a_path_in_a_history_section_does_not_fail(tmp_path: Path) -> None:
    doc = "# Notes\n\n## History\n\n`GoneState` was removed.\n"
    assert refs(report(tmp_path, doc))["GoneState"].status == "historical"


def test_an_agent_file_names_the_paths_of_other_projects(tmp_path: Path) -> None:
    files = {**RUST_GO_REPO, "AGENTS.md": "Call `AppState::gone()` and `Status::Gone`.\n"}
    found = report(tmp_path, "# A\n", files, agent_files=frozenset({"AGENTS.md"}))
    agent = {ref.text: ref.status for ref in found.docs["AGENTS.md"].references}
    assert agent == {"AppState::gone()": "unresolved", "Status::Gone": "unresolved"}


# ── Rust paths never fail ────────────────────────────────────────────────


def _crate(name: str, lib: str, **modules: str) -> dict[str, str]:
    files = {f"crates/{name}/Cargo.toml": f'[package]\nname = "{name}"\n', f"crates/{name}/src/lib.rs": lib}
    files.update({f"crates/{name}/src/{module}.rs": text for module, text in modules.items()})
    return files


RUST_PATH_CASES = [
    ("AppState::gone()", {}),
    ("crate::config::gone()", {}),
    ("Status::Gone", {}),
    ("std::process::abort()", {}),
    ("println!", {}),
    ("make!", {}),
    (
        "Plain::get_alpha()",
        {"crates/server/src/plain.rs": "pub struct Plain;\nimpl Plain { getters!(alpha, beta); }\n"},
    ),
    (
        "Svc::run_blocking()",
        {"crates/server/src/svc.rs": "pub struct Svc;\n#[attr_macro]\nimpl Svc { fn run(&self) {} }\n"},
    ),
    ("Api::declared()", {"crates/server/src/api.rs": "pub trait Api { declare_methods!(); }\n"}),
    (
        "Plain::get_x()",
        {"crates/server/src/plain.rs": "pub struct Plain;\nimpl Plain { paste::paste! { fn [<get_ x>]() {} } }\n"},
    ),
    ("crate::pb::HelloReply", {"crates/server/src/pb.rs": 'pub mod pb { tonic::include_proto!("hello"); }\n'}),
    ("crate::generated::Thing", {"crates/server/src/extra.rs": "pub mod generated;\n"}),
    ("crate::out::Thing", {"crates/server/src/extra.rs": '#[path = "gen/out.rs"]\npub mod out;\n'}),
    (
        "Shown::to_text()",
        {
            "crates/server/src/shown.rs": (
                "pub trait Display { fn show(&self); }\npub struct Shown;\n"
                "impl std::fmt::Display for Shown {\n"
                "    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result { Ok(()) }\n}\n"
            )
        },
    ),
    (
        "Counter::peekable()",
        {
            "crates/server/src/counter.rs": (
                "pub trait Iterator { fn step(&self); }\npub struct Counter;\n"
                "impl core::iter::Iterator for Counter {\n"
                "    type Item = u8;\n    fn next(&mut self) -> Option<u8> { None }\n}\n"
            )
        },
    ),
    ("core::time::Duration", _crate("core", "pub mod time;\n", time="pub struct Instant;\n")),
    ("http::header::CONTENT_TYPE", _crate("http", "pub mod header;\n", header="pub const OWN: u8 = 1;\n")),
    ("Widget::resizeTo", {"crates/server/src/widget.rs": "pub struct Widget { pub w: u32 }\n"}),
    (
        "crate::header::CONTENT_TYPE",
        _crate(
            "web",
            "pub use hyper::header;\nmod net;\n",
            net="pub mod header;\n",
            **{"net/header": "pub const OWN: u8 = 1;\n"},
        ),
    ),
]


@pytest.mark.parametrize(("text", "extra"), RUST_PATH_CASES, ids=[text for text, _ in RUST_PATH_CASES])
def test_a_rust_path_that_resolves_nowhere_is_unresolved(tmp_path: Path, text: str, extra: dict[str, str]) -> None:
    ref = refs(report(tmp_path, f"`{text}`\n", {**RUST_GO_REPO, **extra}))[text]
    assert ref.status == "unresolved", ref
    assert not ref.checked


RUST_MEMBERS = """\
use std::fmt;

#[derive(Builder, Clone)]
pub struct Built;

pub struct Shown;
impl fmt::Display for Shown {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result { Ok(()) }
}

pub struct Plain;
"""


@pytest.mark.parametrize(
    ("text", "status"),
    [
        ("Built::builder()", "unresolved"),
        ("Built::clone()", "unresolved"),
        ("Shown::fmt()", "ok"),
        ("Plain::gone()", "unresolved"),
        ("Plain.gone()", "unresolved"),
        ("Built.Gone", "unresolved"),
    ],
)
def test_a_rust_type_member_is_ok_or_unresolved(tmp_path: Path, text: str, status: str) -> None:
    files = {**RUST_GO_REPO, "crates/server/src/members.rs": RUST_MEMBERS}
    assert status_of(tmp_path, text, files) == status


# ── Names only code the repository does not hold may define ──────────────

UNSEEN_CODE = {
    "item macro": {"crates/server/src/gen.rs": "pub struct Plain;\nimpl Plain { getters!(alpha, beta); }\n"},
    "top-level macro": {"crates/server/src/gen.rs": 'tonic::include_proto!("hello");\n'},
    "include": {"crates/server/src/gen.rs": 'include!(concat!(env!("OUT_DIR"), "/gen.rs"));\n'},
    "build script": {"crates/server/build.rs": "fn main() {}\n"},
    "path module": {"crates/server/src/extra.rs": '#[path = "gen/out.rs"]\nmod out;\n'},
    "module without a file": {"crates/server/src/extra.rs": "mod generated;\n"},
    "go generate without an output": {
        "internal/server/pill.go": "package server\n\n//go:generate stringer -type=Pill\n"
    },
    "go generate output not tracked": {
        "internal/server/store.go": "package server\n\n//go:generate mockgen -destination=mock_store.go . Store\n"
    },
    "cgo": {"internal/server/c.go": 'package server\n\n// int add(int, int);\nimport "C"\n'},
}


@pytest.mark.parametrize("extra", UNSEEN_CODE.values(), ids=UNSEEN_CODE.keys())
def test_a_name_no_code_defines_is_unresolved_where_untracked_code_may_define_it(
    tmp_path: Path, extra: dict[str, str]
) -> None:
    ref = refs(report(tmp_path, "`GeneratedThing` and `Gone.Thing`\n", {**RUST_GO_REPO, **extra}))
    assert ref["GeneratedThing"].status == "unresolved", ref
    assert not ref["GeneratedThing"].checked


SEEN_CODE = {
    "macros in a function and known ones": {
        "crates/server/src/gen.rs": (
            'thread_local! { static X: u8 = 0; }\nfn f() { println!("x"); custom!(); }\nmacro_rules! own { () => {} }\n'
        )
    },
    "module with its file": {"crates/server/src/extra.rs": "mod inner;\n", "crates/server/src/extra/inner.rs": ""},
    "go generate output tracked": {
        "internal/server/store.go": "package server\n\n//go:generate mockgen -destination=mock_store.go . Store\n",
        "internal/server/mock_store.go": "package server\n",
    },
}


@pytest.mark.parametrize("extra", SEEN_CODE.values(), ids=SEEN_CODE.keys())
def test_a_name_no_code_defines_still_fails_where_the_repository_holds_all_its_code(
    tmp_path: Path, extra: dict[str, str]
) -> None:
    assert status_of(tmp_path, "GeneratedThing", {**RUST_GO_REPO, **extra}) == "missing"


@pytest.mark.parametrize(
    ("link", "text"),
    [
        ("crates/server/src/gen.rs", "GeneratedThing"),
        ("internal/server/gen.go", "GeneratedThing"),
        ("internal/server/gen.go", "Server.StartAll"),
    ],
)
def test_a_tracked_file_that_cannot_be_read_may_define_anything(tmp_path: Path, link: str, text: str) -> None:
    found = refs(report(tmp_path, f"`{text}`\n", symlinks={link: "../../../nowhere"}))
    assert found[text].status == "unresolved", found[text]


def test_a_rust_file_the_lexer_cannot_read_may_define_anything(tmp_path: Path) -> None:
    files = {**RUST_GO_REPO, "crates/server/src/broken.rs": "fn x() { /* never closed\n"}
    found = refs(report(tmp_path, "`GeneratedThing` and `never`\n", files))
    assert found["GeneratedThing"].status == "unresolved"
    assert found["never"].status == "ok"


# ── Go dotted names ──────────────────────────────────────────────────────

GO_MEMBERS = """\
package api

import "net/http"

type Embeds struct {
\t*http.ServeMux
}

type Shares struct{}

var _ http.Shares

type Defined http.Client

type Plain struct{}

type Config struct {
\tServer ServerConfig
}

type ServerConfig struct {
\tMaxConns int
}
"""

GO_REPO = {**RUST_GO_REPO, "internal/api/api.go": GO_MEMBERS}


@pytest.mark.parametrize(
    ("text", "status", "extra"),
    [
        ("foo.NewClient", "ok", {"client.go": "package foo\n\nfunc NewClient() {}\n"}),
        ("utils.Helper", "ok", {"go-utils/utils.go": "package utils\n\nfunc Helper() {}\n"}),
        ("utils.GoneHelper", "missing", {"go-utils/utils.go": "package utils\n\nfunc Helper() {}\n"}),
        ("Config.Server.MaxConns", "ok", {}),
        ("api.Config.Server", "ok", {}),
        ("Plain.GoneMethod", "missing", {}),
        ("api.Plain.GoneMethod", "missing", {}),
        ("Embeds.HandleFunc", "unresolved", {}),
        ("Shares.ShutdownAll", "unresolved", {}),
        ("Defined.DoRequest", "unresolved", {}),
        ("Config.Server.GoneField", "unresolved", {}),
        ("Request.FormValue", "unresolved", {}),
        ("Context.BindJSON", "unresolved", {}),
        ("http.HandleFunc", "unresolved", {}),
        ("errors.Join", "unresolved", {}),
        ("http.Server.ListenAndServeTLS", "unresolved", {}),
        ("sql.DB.QueryRowContext", "unresolved", {}),
        ("C.GoneThing", "unresolved", {}),
        (
            "log.SetOutput",
            "unresolved",
            {
                "internal/log/log.go": "package log\n\nfunc Info() {}\n",
                "cmd/tool/main.go": 'package main\n\nimport "log"\n\nfunc main() { log.Println() }\n',
            },
        ),
        ("log.Info", "ok", {"internal/log/log.go": "package log\n\nfunc Info() {}\n"}),
        ("log.GoneInfo", "missing", {"internal/log/log.go": "package log\n\nfunc Info() {}\n"}),
    ],
)
def test_a_go_dotted_name_fails_only_through_a_repository_package_or_type(
    tmp_path: Path, text: str, status: str, extra: dict[str, str]
) -> None:
    assert status_of(tmp_path, text, {**GO_REPO, **extra}) == status


def test_the_cgo_preamble_is_code(tmp_path: Path) -> None:
    files = {**RUST_GO_REPO, "internal/server/c.go": 'package server\n\n// int add_numbers(int, int);\nimport "C"\n'}
    assert status_of(tmp_path, "add_numbers()", files) == "ok"


# ── `::` only where Rust is tracked ──────────────────────────────────────

PYTHON_ONLY = {"app/main.py": "def handler():\n    return 1\n", "web/x.ts": "export const go = 1;\n"}


@pytest.mark.parametrize("text", ["Foo::bar()", "Foo::bar", "std::process::abort()", "vec!"])
def test_without_rust_a_path_or_macro_is_no_symbol(tmp_path: Path, text: str) -> None:
    assert text not in refs(report(tmp_path, f"`{text}`\n", PYTHON_ONLY))
    assert symbol_mention(text) is None


def test_with_rust_a_path_is_a_symbol() -> None:
    mention = symbol_mention("crate::config::load()", rust_paths=True)
    assert mention is not None
    assert (mention.parts, mention.call, mention.rust_path) == (["crate", "config", "load"], True, True)
    macro = symbol_mention("make!", rust_paths=True)
    assert macro is not None and (macro.name, macro.call) == ("make", False)
    assert symbol_mention("app.handler()", rust_paths=True) == symbol_mention("app.handler()")


# ── File names and extensions ────────────────────────────────────────────


@pytest.mark.parametrize(
    ("text", "status"),
    [
        ("Cargo.toml", "ok"),
        ("Cargo.lock", "ok"),
        ("rust-toolchain.toml", "ok"),
        ("go.mod", "ok"),
        ("go.sum", "ok"),
        ("go.work", "not_checked"),
        ("rust-toolchain", "not_checked"),
        ("crates/server/src/main.rs", "ok"),
        ("internal/server/server.go", "ok"),
        ("crates/server/src/gone.rs", "missing"),
        ("cmd/api/gone.go", "missing"),
    ],
)
def test_rust_and_go_file_names_are_path_checked(tmp_path: Path, text: str, status: str) -> None:
    assert refs(report(tmp_path, f"`{text}`\n"), "path")[text].status == status


@pytest.mark.parametrize("text", ["go.sum", "Cargo.lock"])
def test_an_optional_manifest_the_repository_lacks_is_not_checked(tmp_path: Path, text: str) -> None:
    files = {rel: body for rel, body in RUST_GO_REPO.items() if rel != text}
    assert refs(report(tmp_path, f"`{text}`\n", files), "path")[text].status == "not_checked"


@pytest.mark.parametrize("text", ["Cargo.toml", "go.mod", "go.work", "rust-toolchain"])
def test_without_that_language_a_manifest_is_another_projects(tmp_path: Path, text: str) -> None:
    found = report(tmp_path, f"`{text}`\n", PYTHON_ONLY)
    assert not refs(found, "path")
    assert all(ref.status != "missing" for ref in found.docs["docs/a.md"].references)


def test_without_go_a_go_suffix_is_an_attribute_of_a_module(tmp_path: Path) -> None:
    assert refs(report(tmp_path, "`web/x.go`\n", PYTHON_ONLY), "path")["web/x.go"].status == "ok"


@pytest.mark.parametrize("text", ["./main.go", "./build.rs", "main.go", "server.rs"])
def test_without_that_language_a_source_file_name_is_no_path(tmp_path: Path, text: str) -> None:
    assert not refs(report(tmp_path, f"`{text}`\n", PYTHON_ONLY), "path")


@pytest.mark.parametrize("files", [PYTHON_ONLY, RUST_GO_REPO], ids=["without", "with"])
@pytest.mark.parametrize("text", ["router.go()", "Foo.rs"])
def test_a_call_or_attribute_named_like_a_source_file_is_a_symbol(
    tmp_path: Path, text: str, files: dict[str, str]
) -> None:
    ref = refs(report(tmp_path, f"`{text}`\n", files))[text]
    assert ref.status != "missing"


# ── Reading and caching ──────────────────────────────────────────────────


def test_each_rust_and_go_file_is_lexed_once(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[str] = []
    lex = native_symbols.lex

    def counting(rel: str, text: str) -> native_symbols.Lexed | None:
        calls.append(rel)
        return lex(rel, text)

    monkeypatch.setattr(native_symbols, "lex", counting)
    report(tmp_path, "`GoneState` and `never_used_word`\n")
    native = sorted(rel for rel in RUST_GO_REPO if native_symbols.is_native_file(rel))
    assert sorted(calls) == native


def test_a_second_report_reuses_the_definitions_and_sees_an_edit(tmp_path: Path) -> None:
    index = DocIndex(tmp_path / "repo")
    assert status_of(tmp_path, "Server.ResetAll", index=index) == "missing"
    edited = {**RUST_GO_REPO, "internal/server/reset.go": "package server\n\nfunc (s *Server) ResetAll() {}\n"}
    assert status_of(tmp_path, "Server.ResetAll", edited, index=index) == "ok"
