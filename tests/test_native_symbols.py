"""Rust and Go read without a compiler (``native_symbols``): the lexers, the words they leave,
the definitions and what may give a type members no definition shows."""

from __future__ import annotations

import textwrap
from pathlib import Path

import pytest

from stack_intel import fact_store
from stack_intel.code_words import LOCKFILE_NAMES, code_words, code_words_from_bytes, is_code_file, words_fact
from stack_intel.fact_store import CodeIdentity, FactStore
from stack_intel.native_symbols import (
    EVERY_RUST_TYPE_HAS,
    OPAQUE,
    RUST_FACTS,
    NativeFacts,
    crate_names,
    lex,
    native_facts,
    native_index,
)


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


def test_rust_and_go_words_are_kept_apart_from_plain_words_in_the_store() -> None:
    assert len({words_fact("a.rs").extractor, words_fact("a.go").extractor, words_fact("a.toml").extractor}) == 3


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


# ── What may give a type members ─────────────────────────────────────────


def index_of(files: dict[str, str], tracked: tuple[str, ...] = ()):
    facts = {rel: native_facts(rel, textwrap.dedent(text)) for rel, text in files.items()}
    return native_index(facts, crate_names((*files, *tracked)))


@pytest.mark.parametrize(
    ("source", "open_"),
    [
        ("pub struct Plain { a: u8 }\n", False),
        (
            '#[derive(Debug, Clone, PartialEq, serde::Serialize)]\n#[serde(rename_all = "camelCase")]\npub struct Plain;\n',
            False,
        ),
        ("#[derive(Builder)]\npub struct Plain;\n", True),
        ("#[pyclass]\npub struct Plain;\n", True),
        ('#[cfg_attr(feature = "x", derive(Debug))]\npub struct Plain;\n', True),
        ("pub struct Plain;\nimpl std::fmt::Display for Plain {}\n", True),
        ("pub struct Plain;\npub trait Mine { fn mine(&self); }\nimpl Mine for Plain { fn mine(&self) {} }\n", False),
        ("pub struct Plain;\nimpl<T: Send> Outside for T {}\n", True),
        ("pub struct Plain;\nmake_things!(Plain);\n", True),
        ('pub struct Plain;\nprintln!("{:?}", Plain);\n', False),
        ("pub struct Plain;\nuse other_crate::Plain as _;\n", True),
        ("pub struct Plain;\nfn f() { let e = std::io::Plain::new(); }\n", True),
        ("pub struct Option;\n", True),
        ("pub type Plain = Other;\n", True),
        ("pub trait Plain: Other {}\n", True),
        ('pub struct Plain;\ninclude!("gen.rs");\n', True),
    ],
)
def test_which_rust_types_may_have_members_no_definition_shows(source: str, open_: bool) -> None:
    index = index_of({"src/lib.rs": source})
    name = "Option" if "Option" in source else "Plain"
    assert (name in index.open) is open_


def test_known_derives_and_the_blanket_impls_give_members() -> None:
    index = index_of({"src/lib.rs": "#[derive(Clone, Default)]\npub struct Plain;\npub mod config;\n"})
    assert {"clone", "to_owned", "default", *EVERY_RUST_TYPE_HAS} <= index.members("Plain")
    assert "fmt" not in index.members("Plain")
    assert index.members("config") == frozenset()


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
    assert ("Server" in index.open) is open_


@pytest.mark.parametrize(
    ("parts", "tier_a"),
    [
        (["AppState", "new"], True),
        (["crate", "AppState", "new"], True),
        (["server", "AppState", "new"], True),
        (["crate", "config", "load"], True),
        (["self", "config", "Settings"], True),
        (["config", "load"], False),
        (["config", "AppState", "new"], False),
        (["std", "process", "abort"], False),
        (["Gone", "new"], False),
        (["crate", "AppState"], False),
        (["io", "Error", "other"], False),
    ],
)
def test_which_rust_paths_fail_when_they_resolve_nowhere(parts: list[str], tier_a: bool) -> None:
    index = index_of(
        {
            "crates/server/src/main.rs": "mod config;\nmod io;\npub struct AppState;\n",
            "crates/server/src/config.rs": "pub struct Settings;\n",
        },
        ("crates/server/Cargo.toml",),
    )
    assert index.path_tier_a(parts) is tier_a


def test_a_module_with_a_glob_of_another_crate_may_hold_any_name() -> None:
    index = index_of({"src/lib.rs": "mod config;\n", "src/config.rs": "pub use serde_json::*;\n"})
    assert index.unseen_members("config")
    closed = index_of({"src/lib.rs": "mod config;\n", "src/config.rs": "pub use crate::other::*;\n"})
    assert not closed.unseen_members("config")


# ── The fact store ───────────────────────────────────────────────────────


def test_facts_round_trip_through_the_store(tmp_path: Path) -> None:
    source = "#[derive(Clone)]\npub struct A;\nimpl Display for A {}\nmake!(B);\nuse x::*;\n"
    facts = native_facts("src/lib.rs", source)
    assert facts != NativeFacts()
    encoded = fact_store.encoder(NativeFacts)(facts)
    assert fact_store.decoder(NativeFacts)(encoded) == facts
    store = FactStore(tmp_path / "facts.sqlite", identity=CodeIdentity("code", {}), imported={}, python="py")
    RUST_FACTS.save(store, "digest", facts)
    assert RUST_FACTS.load(store, "digest") == facts
