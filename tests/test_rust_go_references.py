"""Docs that name Rust and Go code. A name the code defines or uses passes. In a repository
that tracks Rust or Go, a symbol nothing proves is ``unresolved``, never ``missing``: macros,
derives, outside traits and generated code define names no file shows. JSX and names headed by a
Python or TypeScript symbol keep the rules of every repository, paths stay checked, and the Rust
and Go file names and extensions are paths only where that language's code is tracked.
"""

from __future__ import annotations

import posixpath
from pathlib import Path

import pytest
from polyglot_fixtures import RUST_GO_REPO, refs, report

from stack_intel import native_symbols
from stack_intel.doc_refs import DocIndex
from stack_intel.doc_rules import symbol_mention


def ref_of(tmp_path: Path, text: str, files: dict[str, str] = RUST_GO_REPO, **kwargs):
    return refs(report(tmp_path, f"`{text}`\n", files, **kwargs))[text]


def status_of(tmp_path: Path, text: str, files: dict[str, str] = RUST_GO_REPO, **kwargs) -> str:
    return ref_of(tmp_path, text, files, **kwargs).status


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
        "internal/server.NewServer",
        "example.com/shop/internal/server.Server.Start()",
        "AppState.name",
        "Router::new()",
        "Self::new()",
    ],
)
def test_names_the_code_defines_or_uses_pass(tmp_path: Path, text: str) -> None:
    assert status_of(tmp_path, text) == "ok"


@pytest.mark.parametrize(
    "text",
    [
        "GoneState",
        "vanished()",
        "GoneInComment",
        "BlockOnly",
        "GoneServer",
        "Server.StopAll",
        "server.GoneFunc",
        "internal/server.GoneFunc",
        "gone_helper()",
        "_private_gone",
    ],
)
def test_a_symbol_nothing_defines_or_uses_is_unresolved(tmp_path: Path, text: str) -> None:
    ref = ref_of(tmp_path, text)
    assert ref.status == "unresolved", ref
    assert not ref.checked
    assert not refs(report(tmp_path / "again", f"`{text}`\n"), "path")


def test_a_path_in_a_history_section_does_not_fail(tmp_path: Path) -> None:
    doc = "# Notes\n\n## History\n\n`src/gone.rs` was removed.\n"
    assert refs(report(tmp_path, doc), "path")["src/gone.rs"].status == "historical"


def test_an_agent_file_names_the_paths_of_other_projects(tmp_path: Path) -> None:
    files = {**RUST_GO_REPO, "AGENTS.md": "Call `AppState::gone()` and `Status::Gone`.\n"}
    found = report(tmp_path, "# A\n", files, agent_files=frozenset({"AGENTS.md"}))
    agent = {ref.text: ref.status for ref in found.docs["AGENTS.md"].references}
    assert agent == {"AppState::gone()": "unresolved", "Status::Gone": "unresolved"}


# ── The reviews' cases: never missing ────────────────────────────────────


def _crate(name: str, lib: str, **modules: str) -> dict[str, str]:
    files = {f"crates/{name}/Cargo.toml": f'[package]\nname = "{name}"\n', f"crates/{name}/src/lib.rs": lib}
    files.update({f"crates/{name}/src/{module}.rs": text for module, text in modules.items()})
    return files


NEVER_MISSING = [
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


NEVER_MISSING += [
    (text, {"crates/server/src/members.rs": RUST_MEMBERS})
    for text in ("Built::builder()", "Plain.gone()", "Built.Gone")
]
NEVER_MISSING += [
    (text, {"internal/api/api.go": GO_MEMBERS})
    for text in (
        "Embeds.HandleFunc",
        "Shares.ShutdownAll",
        "Defined.DoRequest",
        "Config.Server.GoneField",
        "Plain.GoneMethod",
        "api.Plain.GoneMethod",
        "Request.FormValue",
        "Context.BindJSON",
        "http.HandleFunc",
        "http.Server.ListenAndServeTLS",
        "sql.DB.QueryRowContext",
        "C.GoneThing",
    )
]
NEVER_MISSING += [(f"GeneratedThing ({name})", extra) for name, extra in UNSEEN_CODE.items()]
NEVER_MISSING += [
    ("client.DoRequest()", {"internal/client/client.go": "package client\n\nfunc New() {}\n"}),
    (
        "log.SetOutput",
        {
            "log/log.go": "package log\n\nfunc Info() {}\n",
            "cmd/tool/main.go": 'package main\n\nimport stdlog "log"\n\nfunc main() { stdlog.Println() }\n',
        },
    ),
    (
        "ServerConfigBuilder",
        {"crates/server/src/cfg.rs": "#[derive(Builder)]\npub struct ServerConfig { port: u16 }\n"},
    ),
    (
        "ServerConfigBuilder::with_port()",
        {"crates/server/src/cfg.rs": "#[derive(Builder)]\npub struct ServerConfig;\n"},
    ),
    ("with_port()", {"crates/server/src/cfg.rs": "#[derive(Builder)]\npub struct ServerConfig;\n"}),
    ("MockJobStore", {"crates/server/src/jobs.rs": "#[automock]\npub trait JobStore { fn get(&self); }\n"}),
    ("GetUserRow", {"internal/db/query.sql": "-- name: GetUser :one\nSELECT 1;\n", "sqlc.yaml": "version: 2\n"}),
    ("NewUserServiceClient()", {"proto/user.proto": "service UserService {}\n", "buf.gen.yaml": "version: v2\n"}),
    ("MockStore", {".mockery.yaml": "packages: {}\n"}),
]


@pytest.mark.parametrize(("text", "extra"), NEVER_MISSING, ids=[text for text, _ in NEVER_MISSING])
def test_a_name_rust_or_go_code_may_have_is_never_missing(tmp_path: Path, text: str, extra: dict[str, str]) -> None:
    name = text.split(" (", maxsplit=1)[0]
    ref = refs(report(tmp_path, f"`{name}`\n", {**RUST_GO_REPO, **extra}))[name]
    assert ref.status in ("ok", "unresolved"), ref
    assert ref.status == "ok" or not ref.checked


@pytest.mark.parametrize(
    ("text", "extra"),
    [
        ("foo.NewClient", {"client.go": "package foo\n\nfunc NewClient() {}\n"}),
        ("utils.Helper", {"go-utils/utils.go": "package utils\n\nfunc Helper() {}\n"}),
        ("Config.Server.MaxConns", {"internal/api/api.go": GO_MEMBERS}),
        ("api.Config.Server", {"internal/api/api.go": GO_MEMBERS}),
        ("log.Info", {"internal/log/log.go": "package log\n\nfunc Info() {}\n"}),
        ("Shown::fmt()", {"crates/server/src/members.rs": RUST_MEMBERS}),
        ("add_numbers()", {"internal/server/c.go": 'package server\n\n// int add_numbers(int, int);\nimport "C"\n'}),
    ],
)
def test_go_packages_types_and_the_cgo_preamble_prove_names(tmp_path: Path, text: str, extra: dict[str, str]) -> None:
    assert status_of(tmp_path, text, {**RUST_GO_REPO, **extra}) == "ok"


# ── Other languages keep their rules ─────────────────────────────────────

PYTHON_ONLY = {"app/main.py": "def handler():\n    return 1\n", "web/x.ts": "export const go = 1;\n"}
TS_CLASS = [{"name": "ApiClient", "kind": "class", "file": "web/x.ts", "line": 1}]


@pytest.mark.parametrize(
    ("text", "status", "symbols"),
    [
        ("<GonePanel />", "missing", []),
        ("ApiClient.GoneMethod", "missing", TS_CLASS),
        ("ApiClient.go", "unresolved", TS_CLASS),
        ("handler()", "ok", []),
    ],
)
def test_jsx_and_names_headed_by_another_languages_symbol_keep_their_verdict(
    tmp_path: Path, text: str, status: str, symbols: list[dict[str, object]]
) -> None:
    alone = status_of(tmp_path / "alone", text, PYTHON_ONLY, symbols=symbols)
    beside = status_of(tmp_path / "beside", text, {**RUST_GO_REPO, **PYTHON_ONLY}, symbols=symbols)
    assert (alone, beside) == (status, status)


def test_a_bare_name_no_language_has_is_unresolved_beside_rust_or_go(tmp_path: Path) -> None:
    assert status_of(tmp_path / "alone", "GoneHelper", PYTHON_ONLY) == "missing"
    assert status_of(tmp_path / "beside", "GoneHelper", {**RUST_GO_REPO, **PYTHON_ONLY}) == "unresolved"


def test_a_rust_file_the_lexer_cannot_read_gives_its_words(tmp_path: Path) -> None:
    files = {**RUST_GO_REPO, "crates/server/src/broken.rs": "fn x() { /* never closed\n"}
    assert status_of(tmp_path, "never", files) == "ok"


def test_a_tracked_file_that_cannot_be_read_fails_nothing(tmp_path: Path) -> None:
    found = refs(report(tmp_path, "`GeneratedThing`\n", symlinks={"internal/server/gen.go": "../../../nowhere"}))
    assert found["GeneratedThing"].status == "unresolved"


# ── `::` only where Rust is tracked ──────────────────────────────────────


@pytest.mark.parametrize("text", ["Foo::bar()", "Foo::bar", "std::process::abort()", "vec!"])
def test_without_rust_a_path_or_macro_is_no_symbol(tmp_path: Path, text: str) -> None:
    assert text not in refs(report(tmp_path, f"`{text}`\n", PYTHON_ONLY))
    assert symbol_mention(text) is None


def test_with_rust_a_path_is_a_symbol() -> None:
    mention = symbol_mention("crate::config::load()", rust_paths=True)
    assert mention is not None
    assert (mention.parts, mention.call, mention.rust_path) == (["crate", "config", "load"], True, True)
    macro = symbol_mention("make!", rust_paths=True)
    assert macro is not None
    assert (macro.name, macro.call) == ("make", False)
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
        ("src/gone.rs", "missing"),
        ("cmd/api/gone.go", "missing"),
    ],
)
def test_rust_and_go_file_names_are_path_checked(tmp_path: Path, text: str, status: str) -> None:
    found = report(tmp_path, f"`{text}`\n")
    assert [(ref.kind, ref.status) for ref in found.docs["docs/a.md"].references] == [("path", status)]


@pytest.mark.parametrize("text", ["go.mod", "go.sum", "Cargo.toml", "Cargo.lock"])
def test_a_manifest_the_repository_lacks_is_not_checked(tmp_path: Path, text: str) -> None:
    files = {rel: body for rel, body in RUST_GO_REPO.items() if posixpath.basename(rel) != text}
    found = report(tmp_path, f"`{text}`\n", files)
    assert [(ref.kind, ref.status) for ref in found.docs["docs/a.md"].references] == [("path", "not_checked")]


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
    assert status_of(tmp_path, text, files) != "missing"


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
    assert status_of(tmp_path, "Server.ResetAll", index=index) == "unresolved"
    edited = {**RUST_GO_REPO, "internal/server/reset.go": "package server\n\nfunc (s *Server) ResetAll() {}\n"}
    assert status_of(tmp_path, "Server.ResetAll", edited, index=index) == "ok"


# ── Go names and Go file paths beside other languages ────────────────────

FOO_GO = "package foo\n\ntype Client struct{}\n\nfunc NewClient() *Client { return nil }\n\nfunc (c *Client) DoRequest() {}\n"


@pytest.mark.parametrize(
    ("text", "status", "extra"),
    [
        ("client/client.go", "ok", {"client/client.go": "package client\n"}),
        ("internal/server/server.go", "ok", {"server/main.go": "package main\n"}),
        ("color/color.go:1", "ok", {"color/color.go": "package color\n"}),
        ("client/client.md", "missing", {"client/client.go": "package client\n"}),
    ],
)
def test_a_go_file_path_is_a_path_not_a_go_name(tmp_path: Path, text: str, status: str, extra: dict[str, str]) -> None:
    found = report(tmp_path, f"`{text}`\n", {**RUST_GO_REPO, **extra})
    assert [(ref.kind, ref.status) for ref in found.docs["docs/a.md"].references] == [("path", status)]


@pytest.mark.parametrize(
    ("extra", "symbols"),
    [
        ({"foo.go": FOO_GO, "foo.py": "x = 1\n"}, []),
        ({"foo.go": FOO_GO, "foo/__init__.py": "x = 1\n"}, []),
        ({"foo.go": FOO_GO}, [{"name": "foo", "kind": "variable", "file": "web/x.ts", "line": 1}]),
    ],
    ids=["python module", "python package", "typescript name"],
)
@pytest.mark.parametrize("text", ["foo.NewClient", "foo.Client.DoRequest", "foo.Client.DoRequest()"])
def test_a_go_definition_proves_a_name_whose_head_another_language_also_has(
    tmp_path: Path, text: str, extra: dict[str, str], symbols: list[dict[str, object]]
) -> None:
    files = {**RUST_GO_REPO, "web/x.ts": "export const foo = 1;\n", **extra}
    assert status_of(tmp_path, text, files, symbols=symbols) == "ok"


GO_PATH_HEADS = {
    "database/db.go": "package database\n",
    "net/conn.go": "package net\n",
    "internal/pb/service.proto": 'syntax = "proto3";\n',
    "assets/logo.Final": "x\n",
}


@pytest.mark.parametrize(
    ("text", "status"),
    [
        ("database/sql.DB", "unresolved"),
        ("net/http.Client", "unresolved"),
        ("net/http.ListenAndServe", "ok"),
        ("internal/pb.HelloRequest", "unresolved"),
        ("net/http.Client.Do()", "unresolved"),
    ],
)
def test_a_package_path_qualified_go_name_is_a_symbol_not_a_path(tmp_path: Path, text: str, status: str) -> None:
    found = report(tmp_path, f"`{text}`\n", {**RUST_GO_REPO, **GO_PATH_HEADS})
    assert [(ref.kind, ref.status) for ref in found.docs["docs/a.md"].references] == [("symbol", status)]


@pytest.mark.parametrize(
    ("text", "status"),
    [
        ("assets/logo.Final", "ok"),
        ("cmd/api/main.go", "ok"),
        ("database/gone.go", "missing"),
        ("net/Conn.Gone", "missing"),
    ],
)
def test_a_tracked_file_or_a_path_not_shaped_like_a_go_name_stays_a_path(
    tmp_path: Path, text: str, status: str
) -> None:
    found = report(tmp_path, f"`{text}`\n", {**RUST_GO_REPO, **GO_PATH_HEADS})
    assert [(ref.kind, ref.status) for ref in found.docs["docs/a.md"].references] == [("path", status)]


@pytest.mark.parametrize("text", ["database/sql.DB", "net/http.Client"])
def test_without_go_a_path_head_qualified_name_stays_a_missing_path(tmp_path: Path, text: str) -> None:
    files = {"database/db.py": "x = 1\n", "net/conn.py": "x = 1\n", "docs/README.md": "# Docs\n"}
    found = report(tmp_path, f"`{text}`\n", files)
    assert [(ref.kind, ref.status) for ref in found.docs["docs/a.md"].references] == [("path", "missing")]


@pytest.mark.parametrize("text", ["../pkg/foo.Bar", "./pkg/foo.Bar", "pkg/foo.Bar", "pkg/thing.Conf"])
def test_a_go_shaped_name_that_any_path_form_finds_stays_a_path(tmp_path: Path, text: str) -> None:
    files = {**RUST_GO_REPO, "pkg/foo.Bar": "x\n", "src/pkg/thing.Conf": "x\n", "docs/pkg/foo.Bar": "x\n"}
    found = report(tmp_path, f"`{text}`\n", files)
    assert [(ref.kind, ref.status) for ref in found.docs["docs/a.md"].references] == [("path", "ok")]


SYMBOLS_ONLY = [{"paths": ["docs/a.md"], "checks": ["symbols"], "reason": "symbols only"}]


@pytest.mark.parametrize("text", ["docs/notes.Draft", "pkg/foo.Bar", "../pkg/foo.Bar"])
def test_a_go_shaped_name_that_names_a_file_is_no_symbol_where_paths_are_not_checked(tmp_path: Path, text: str) -> None:
    files = {**RUST_GO_REPO, "docs/notes.Draft": "x\n", "pkg/foo.Bar": "x\n"}
    found = report(tmp_path, f"`{text}`\n", files, rules=SYMBOLS_ONLY)
    assert found.docs["docs/a.md"].references == ()


@pytest.mark.parametrize(("text", "status"), [("net/http.Client", "unresolved"), ("net/http.ListenAndServe", "ok")])
def test_a_go_shaped_name_that_names_no_file_is_a_symbol_where_paths_are_not_checked(
    tmp_path: Path, text: str, status: str
) -> None:
    found = report(tmp_path, f"`{text}`\n", {**RUST_GO_REPO, **GO_PATH_HEADS}, rules=SYMBOLS_ONLY)
    assert [(ref.kind, ref.status) for ref in found.docs["docs/a.md"].references] == [("symbol", status)]


def test_a_go_shaped_name_a_python_module_resolves_stays_an_ok_path(tmp_path: Path) -> None:
    files = {**RUST_GO_REPO, "app/models.py": "class User:\n    pass\n"}
    found = report(tmp_path, "`app/models.User`\n", files)
    assert [(ref.kind, ref.status) for ref in found.docs["docs/a.md"].references] == [("path", "ok")]
