"""Rust and Go read without a compiler (``native_symbols``): the lexers, the words they leave,
the definitions, and what says code the repository does not hold may define names."""

from __future__ import annotations

import textwrap
from pathlib import Path

import pytest

from stack_intel import fact_store
from stack_intel.code_words import (
    GO_READ,
    LOCKFILE_NAMES,
    RUST_READ,
    NativeRead,
    code_words,
    code_words_from_bytes,
    is_code_file,
    native_read,
    native_read_from_bytes,
)
from stack_intel.fact_store import CodeIdentity, FactStore
from stack_intel.native_symbols import OPAQUE, NativeFacts, lex, native_facts, native_index


def rust_words(source: str) -> frozenset[str]:
    words, problems = code_words("src/lib.rs", textwrap.dedent(source))
    assert problems == []
    return words.words


def go_words(source: str) -> frozenset[str]:
    words, problems = code_words("pkg/a.go", textwrap.dedent(source))
    assert problems == []
    return words.words


def rows(rel: str, source: str) -> set[tuple[str, str, str | None, int]]:
    return {
        (row.name, row.kind, row.container, row.line)
        for row in native_facts(rel, textwrap.dedent(source).lstrip("\n")).rows(rel)
    }


# ── Lexers and words ─────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("source", "present", "absent"),
    [
        ("/* outer /* nested */ still_comment */ after", {"after"}, {"still_comment", "nested"}),
        (
            "// line_comment\n/// doc_comment\n//! inner_doc\ncode",
            {"code"},
            {"line_comment", "doc_comment", "inner_doc"},
        ),
        ('let s = r#"raw "quoted" // raw_text"#; tail', {"raw_text", "quoted", "tail"}, set()),
        ('let s = r##"a "# b"## ; tail2', {"tail2", "b"}, set()),
        ('let b = br"bytes_raw"; let c = cr#"c_raw"#; tail3', {"bytes_raw", "c_raw", "tail3"}, set()),
        ('let b = b"byte_string"; let c = c"c_string";', {"byte_string", "c_string"}, set()),
        ("let b = b'x'; let q = '\\''; // quoted_tail", {"b", "q"}, {"quoted_tail"}),
        ("fn f<'a>(x: &'a str) -> char { 'y' } // after_life", {"f", "str"}, {"after_life"}),
        ("let r#type = 1; r#match", {"type", "match"}, set()),
        ('let s = "has // no comment_inside";', {"comment_inside"}, set()),
        ("let c = '\\u{1F600}'; // emoji_tail", {"c"}, {"emoji_tail"}),
    ],
)
def test_rust_lexer_keeps_literals_and_drops_comments(source: str, present: set[str], absent: set[str]) -> None:
    words = rust_words(source)
    assert present <= words
    assert not absent & words


@pytest.mark.parametrize(
    ("source", "present", "absent"),
    [
        ("x := `raw // not_comment`\n// real_comment", {"not_comment"}, {"real_comment"}),
        ('s := "a // b_in_string" /* block_comment */', {"b_in_string"}, {"block_comment"}),
        ("r := '\\'' // rune_tail", {"r"}, {"rune_tail"}),
        ("r := '\\x41'; s := `x` // hex_tail", {"r", "s"}, {"hex_tail"}),
    ],
)
def test_go_lexer_keeps_literals_and_drops_comments(source: str, present: set[str], absent: set[str]) -> None:
    words = go_words(source)
    assert present <= words
    assert not absent & words


@pytest.mark.parametrize(
    ("rel", "source"),
    [
        ("src/lib.rs", "fn a() {} /* unterminated comment_word"),
        ("src/lib.rs", 'fn a() { let s = "unterminated string_word; }'),
        ("src/lib.rs", 'let s = r#"unterminated raw string_word"; }'),
        ("pkg/a.go", "func a() {} /* unterminated comment_word"),
        ("pkg/a.go", "s := `unterminated string_word"),
    ],
)
def test_a_file_the_lexer_cannot_read_gives_every_word_and_opaque_facts(rel: str, source: str) -> None:
    assert lex(rel, source) is None
    words, problems = code_words(rel, source)
    assert problems == []
    assert {"unterminated", *(word for word in ("comment_word", "string_word") if word in source)} <= words.words
    assert native_facts(rel, source) == OPAQUE


def test_rust_paths_count_as_dotted_text() -> None:
    words, _ = code_words("src/lib.rs", "use crate::config::Settings;\nfn f() { Vec::<u8>::new(); }\n")
    assert {"config.Settings", "crate.config.Settings", "crate.config"} <= words.dotted


def test_the_cgo_preamble_stays_as_code_and_other_comments_go() -> None:
    source = (
        '// before_package\npackage x\n\n/*\n#include <stdio.h>\nint c_helper(void);\n*/\nimport "C"\n// after_import\n'
    )
    words = go_words(source)
    assert {"c_helper", "stdio"} <= words
    assert not {"before_package", "after_import"} & words
    assert "c_helper" not in go_words(source.replace('import "C"', 'import "fmt"'))


def test_rust_and_go_files_are_code_and_their_lockfiles_are_not() -> None:
    assert is_code_file("crates/a/src/main.rs")
    assert is_code_file("cmd/api/main.go")
    assert {"Cargo.lock", "go.sum"} <= LOCKFILE_NAMES
    assert not is_code_file("Cargo.lock")
    assert not is_code_file("go.sum")


def test_words_from_bytes_use_the_lexer() -> None:
    words, problems = code_words_from_bytes("src/lib.rs", b"// only_comment\nfn real() {}\n")
    assert problems == []
    assert "real" in words.words
    assert "only_comment" not in words.words


# ── Definitions ──────────────────────────────────────────────────────────


def test_rust_definitions() -> None:
    found = rows(
        "src/lib.rs",
        """
        pub mod config;
        mod inner { pub fn deep() {} }
        #[derive(Debug)]
        pub struct AppState<T> where T: Clone { pub value: T }
        pub enum Status { #[default] Active, Stopped(u8, u8), Moved { to: String }, Code = 3 }
        pub union Bits { a: u32 }
        pub trait Store: Send { fn get(&self) -> u8; type Item; const LIMIT: u8; }
        impl<T: Clone> AppState<T> {
            pub const fn new() -> Self { todo!() }
            pub(crate) async fn generic<U>(&self) {}
            const MAX: usize = 3;
            type Out = T;
        }
        impl fmt::Display for Status {
            fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result { Ok(()) }
        }
        type Alias = AppState<u8>;
        const LIMIT: u8 = 1;
        static mut COUNTER: u32 = 0;
        macro_rules! make { ($t:ident) => { impl $t { fn generated() {} } } }
        pub fn health<'a>() -> &'a str { fn nested() {} "ok" }
        fn r#match() {}
        """,
    )
    assert found == {
        ("config", "module", None, 1),
        ("inner", "module", None, 2),
        ("deep", "function", None, 2),
        ("AppState", "struct", None, 4),
        ("Status", "enum", None, 5),
        ("Active", "variant", "Status", 5),
        ("Stopped", "variant", "Status", 5),
        ("Moved", "variant", "Status", 5),
        ("Code", "variant", "Status", 5),
        ("Bits", "union", None, 6),
        ("Store", "trait", None, 7),
        ("get", "method", "Store", 7),
        ("Item", "type", "Store", 7),
        ("LIMIT", "constant", "Store", 7),
        ("new", "method", "AppState", 9),
        ("generic", "method", "AppState", 10),
        ("MAX", "constant", "AppState", 11),
        ("Out", "type", "AppState", 12),
        ("fmt", "method", "Status", 15),
        ("Alias", "type", None, 17),
        ("LIMIT", "constant", None, 18),
        ("COUNTER", "static", None, 19),
        ("make", "macro", None, 20),
        ("health", "function", None, 21),
        ("nested", "function", None, 21),
        ("match", "function", None, 22),
    }


def test_rust_items_in_a_function_body_are_local() -> None:
    facts = native_facts("src/lib.rs", "fn outer() { struct Inner; fn helper() {} }\n")
    scopes = {d.name: d.scope for d in facts.definitions}
    assert scopes == {"outer": "module", "Inner": "local", "helper": "local"}


def test_go_definitions() -> None:
    found = rows(
        "internal/server/server.go",
        """
        package server

        import "net/http"

        type Server struct {
        \tAddr, Host string `json:"addr"`
        \tHandler    func(w http.ResponseWriter) error
        }

        type (
        \tStore interface {
        \t\tGet(id string) (string, error)
        \t}
        \tCount int
        \tBox[T any] struct{ Val T }
        )

        var DefaultAddr = ":8080"
        const (
        \tFirst = iota
        \tSecond
        )
        var _, Spare = 1, 2

        func NewServer() *Server { return &Server{} }
        func Map[T any, U any](x T) U { var u U; return u }
        func (s *Server) Start() error { return nil }
        func (Box[T]) Get() T { var z T; return z }
        """,
    )
    assert found == {
        ("Server", "struct", None, 5),
        ("Addr", "field", "Server", 6),
        ("Host", "field", "Server", 6),
        ("Handler", "field", "Server", 7),
        ("Store", "interface", None, 11),
        ("Get", "method", "Store", 12),
        ("Count", "type", None, 14),
        ("Box", "struct", None, 15),
        ("Val", "field", "Box", 15),
        ("DefaultAddr", "variable", None, 18),
        ("First", "constant", None, 20),
        ("Second", "constant", None, 21),
        ("Spare", "variable", None, 23),
        ("NewServer", "function", None, 25),
        ("Map", "function", None, 26),
        ("Start", "method", "Server", 27),
        ("Get", "method", "Box", 28),
    }


def test_a_name_only_in_a_comment_is_neither_a_word_nor_a_definition() -> None:
    source = "// fn ghost() {}\n/* struct Phantom; */\nfn real() {}\n"
    assert {row.name for row in native_facts("src/lib.rs", source).rows("src/lib.rs")} == {"real"}
    assert not {"ghost", "Phantom"} & rust_words(source)


# ── Code the repository may not hold ─────────────────────────────────────


def index_of(files: dict[str, str], tracked: tuple[str, ...] = ()):
    facts = {rel: native_facts(rel, textwrap.dedent(text)) for rel, text in files.items()}
    return native_index(facts, frozenset((*files, *tracked)))


@pytest.mark.parametrize(
    ("source", "unseen"),
    [
        ("pub struct Plain;\n", False),
        ("pub struct Plain;\nimpl Plain { getters!(alpha); }\n", True),
        ("pub trait Api { declare!(); }\n", True),
        ('tonic::include_proto!("hello");\n', True),
        ('pub mod pb { tonic::include_proto!("hello"); }\n', True),
        ('include!(concat!(env!("OUT_DIR"), "/gen.rs"));\n', True),
        ('fn f() { let x = include!("gen.rs"); }\n', True),
        ('#[path = "gen/out.rs"]\nmod out;\n', True),
        ("mod outer { mod inner; }\n", True),
        ('fn f() { println!("x"); custom!(); vec![1]; }\n', False),
        ("thread_local! { static X: u8 = 0; }\n", False),
        ("macro_rules! own { () => { struct Hidden; } }\n", False),
        ("#[derive(Builder)]\n#[attr_macro]\npub struct Plain;\n", False),
        ("const N: usize = count!(a b);\n", False),
    ],
)
def test_which_rust_code_may_define_names_no_file_shows(source: str, unseen: bool) -> None:
    assert native_facts("src/lib.rs", source).unseen is unseen


@pytest.mark.parametrize(
    ("files", "unseen"),
    [
        ({"src/lib.rs": "mod config;\n", "src/config.rs": ""}, False),
        ({"src/lib.rs": "mod config;\n", "src/config/mod.rs": ""}, False),
        ({"src/net.rs": "mod header;\n", "src/net/header.rs": ""}, False),
        ({"src/lib.rs": "mod config;\n"}, True),
        ({"src/lib.rs": "", "build.rs": "fn main() {}\n"}, True),
    ],
)
def test_a_declared_module_needs_its_file_and_a_build_script_may_write_code(
    files: dict[str, str], unseen: bool
) -> None:
    assert index_of(files).unseen is unseen


@pytest.mark.parametrize(
    ("source", "tracked", "unseen"),
    [
        ("package api\n", (), False),
        ("package api\n\n//go:generate stringer -type=Pill\n", (), True),
        ("package api\n\n//go:generate stringer -type=Pill -output=pill_string.go\n", (), True),
        (
            "package api\n\n//go:generate stringer -type=Pill -output=pill_string.go\n",
            ("internal/api/pill_string.go",),
            False,
        ),
        (
            "package api\n\n//go:generate mockgen -destination ../mocks/api.go . Store\n",
            ("internal/mocks/api.go",),
            False,
        ),
        ('package api\n\nimport "C"\n', (), True),
        ('package api\n\nimport . "net/http"\n', (), False),
    ],
)
def test_which_go_code_may_define_names_no_file_shows(source: str, tracked: tuple[str, ...], unseen: bool) -> None:
    assert index_of({"internal/api/api.go": source}, tracked).unseen is unseen


@pytest.mark.parametrize(
    ("source", "open_"),
    [
        ("type Server struct {\n\tAddr string\n}\n", False),
        ("type Server struct {\n\t*http.ServeMux\n}\n", True),
        ('type Server struct {\n\tBase `json:"base"`\n}\n', True),
        ("type Server struct {\n\tstore.Base[int]\n}\n", True),
        ("type Server http.Server\n", True),
        ("type Server = Other\n", True),
        ("type Server int\n", False),
        ("type Server interface {\n\tio.Reader\n}\n", True),
        ('import "net/http"\n\ntype Server struct{}\n\nvar s http.Server\n', True),
        ('import . "net/http"\n\ntype Server struct{}\n', True),
        ('import "example.com/m/internal/api"\n\ntype Server struct{}\n\nvar s api.Server\n', False),
    ],
)
def test_which_go_types_may_have_members_no_definition_shows(source: str, open_: bool) -> None:
    index = index_of({"internal/api/server.go": "package api\n\n" + source})
    assert ("Server" in index.go_open) is open_


def test_go_packages_by_clause_and_directory_and_names_imported_from_outside() -> None:
    index = index_of(
        {
            "client.go": "package foo\n",
            "go-utils/utils.go": "package utils\n",
            "internal/log/log.go": "package log\n",
            "cmd/tool/main.go": 'package main\n\nimport (\n\t"log"\n\t"example.com/m/internal/api"\n\tu "example.com/m/go-utils"\n)\n',
            "internal/api/api.go": "package api\n",
        }
    )
    assert index.go_file_packages["go-utils/utils.go"] == {"utils", "go-utils"}
    assert index.go_file_packages["client.go"] == {"foo"}
    assert {"foo", "utils", "log", "api", "main"} <= index.go_packages
    assert index.go_outside == {"log"}


def test_a_rust_index_has_no_go_packages() -> None:
    index = index_of({"src/lib.rs": "pub struct Plain;\n"})
    assert index.rust_types == {"Plain"}
    assert index.go_packages == frozenset()


# ── One read per file ────────────────────────────────────────────────────


def test_words_and_facts_come_from_one_read_and_round_trip_through_the_store(tmp_path: Path) -> None:
    source = b"// gone\npub struct A;\nimpl A { make!(B); }\nmod missing;\n"
    read = native_read("src/lib.rs", source.decode())
    assert "gone" not in read.words.words
    assert read.facts.unseen and read.facts.modules == ("missing",)
    assert fact_store.decoder(NativeRead)(fact_store.encoder(NativeRead)(read)) == read
    store = FactStore(tmp_path / "facts.sqlite", identity=CodeIdentity("code", {}), imported={}, python="py")
    assert native_read_from_bytes("src/lib.rs", source, store=store, digest="d") == read
    assert RUST_READ.load(store, "d") == read
    assert GO_READ.load(store, "d") is None
    words, problems = code_words_from_bytes("src/lib.rs", source, store=store, digest="d")
    assert (words, problems) == (read.words, [])


def test_an_unreadable_file_is_opaque() -> None:
    assert OPAQUE.unseen and OPAQUE.opaque
    assert native_facts("src/lib.rs", "/* open") == OPAQUE
    assert NativeFacts() != OPAQUE
