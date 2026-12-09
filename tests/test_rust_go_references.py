"""Docs that name Rust and Go code: names the code defines or uses pass, names it does not fail
only when proven, ``::`` paths are mentions only where the repository tracks Rust, and the
Rust and Go manifests are file names."""

from __future__ import annotations

from pathlib import Path

import pytest
from polyglot_fixtures import RUST_GO_REPO, refs, report

from stack_intel.doc_refs import DocIndex
from stack_intel.doc_rules import symbol_mention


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
        "http.ListenAndServe",
        "AppState::clone()",
        "AppState::from()",
        "AppState.name",
    ],
)
def test_names_the_code_defines_or_uses_pass(tmp_path: Path, text: str) -> None:
    ref = refs(report(tmp_path, f"`{text}`\n"))[text]
    assert ref.status == "ok", ref


@pytest.mark.parametrize(
    "text",
    [
        "GoneState",
        "vanished()",
        "GoneInComment",
        "BlockOnly",
        "GoneServer",
        "AppState::gone()",
        "crate::config::gone()",
        "Status::Gone",
        "Server.StartAll",
        "server.GoneFunc",
    ],
)
def test_names_the_code_does_not_have_fail_with_a_fix(tmp_path: Path, text: str) -> None:
    ref = refs(report(tmp_path, f"`{text}`\n"))[text]
    assert ref.status == "missing", ref
    assert ref.fix


@pytest.mark.parametrize(
    "text",
    [
        "std::process::abort()",
        "Router::new()",
        "io::Error::other()",
        "config::gone()",
        "Gone::new()",
        "Self::new()",
        "println!",
        "make!",
        "AppState::my_helper()",
        "http.HandleFunc",
        "errors.Join",
    ],
)
def test_paths_the_repository_does_not_define_never_fail(tmp_path: Path, text: str) -> None:
    ref = refs(report(tmp_path, f"`{text}`\n"))[text]
    assert ref.status in ("ok", "unresolved", "skipped"), ref
    assert not ref.checked


def test_a_path_in_a_history_section_does_not_fail(tmp_path: Path) -> None:
    doc = "# Notes\n\n## History\n\n`AppState::gone()` was removed.\n"
    assert refs(report(tmp_path, doc))["AppState::gone()"].status == "historical"


def test_an_agent_file_names_the_paths_of_other_projects(tmp_path: Path) -> None:
    files = {**RUST_GO_REPO, "AGENTS.md": "Call `AppState::gone()` and `Status::Gone`.\n"}
    found = report(tmp_path, "# A\n", files, agent_files=frozenset({"AGENTS.md"}))
    agent = {ref.text: ref.status for ref in found.docs["AGENTS.md"].references}
    assert agent == {"AppState::gone()": "unresolved", "Status::Gone": "unresolved"}


RUST_MEMBERS = """\
use std::fmt;

#[derive(Builder)]
pub struct Built;

pub struct Shown;
impl fmt::Display for Shown {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result { Ok(()) }
}

pub struct Generated;
make_methods!(Generated);

pub struct Shadowed;
fn read() -> std::io::Shadowed { todo!() }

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
"""


@pytest.mark.parametrize(
    "text",
    [
        "Built::builder()",
        "Shown::write_compact()",
        "Generated::generated_method()",
        "Shadowed::other()",
        "Embeds.HandleFunc",
        "Embeds.ServeHTTP",
        "Shares.ShutdownAll",
        "Defined.DoRequest",
    ],
)
def test_a_member_a_derive_trait_macro_or_embedding_may_give_never_fails(tmp_path: Path, text: str) -> None:
    files = {**RUST_GO_REPO, "crates/server/src/members.rs": RUST_MEMBERS, "internal/api/api.go": GO_MEMBERS}
    ref = refs(report(tmp_path, f"`{text}`\n", files))[text]
    assert ref.status == "unresolved", ref
    assert not ref.checked


@pytest.mark.parametrize("text", ["Plain::gone()", "Plain.GoneMethod"])
def test_a_member_of_a_type_that_shows_all_its_members_fails(tmp_path: Path, text: str) -> None:
    files = {**RUST_GO_REPO, "crates/server/src/members.rs": RUST_MEMBERS, "internal/api/api.go": GO_MEMBERS}
    assert refs(report(tmp_path, f"`{text}`\n", files))[text].status == "missing"


def test_a_rust_file_the_lexer_cannot_read_fails_nothing_through_it(tmp_path: Path) -> None:
    files = {**RUST_GO_REPO, "crates/server/src/broken.rs": "fn x() { /* never closed\n"}
    found = refs(report(tmp_path, "`AppState::gone()` and `never`\n", files))
    assert found["AppState::gone()"].status == "unresolved"
    assert found["never"].status == "ok"


# ── `::` only where Rust is tracked ──────────────────────────────────────

PYTHON_ONLY = {"app/main.py": "def handler():\n    return 1\n", "docs/README.md": "# Docs\n"}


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


# ── Manifests and file names ─────────────────────────────────────────────


@pytest.mark.parametrize(
    ("text", "status"),
    [
        ("Cargo.toml", "ok"),
        ("Cargo.lock", "ok"),
        ("rust-toolchain.toml", "ok"),
        ("go.mod", "ok"),
        ("go.sum", "ok"),
        ("go.work", "missing"),
        ("rust-toolchain", "missing"),
        ("crates/server/src/main.rs", "ok"),
        ("internal/server/server.go", "ok"),
        ("crates/server/src/gone.rs", "missing"),
        ("cmd/api/gone.go", "missing"),
    ],
)
def test_rust_and_go_file_names_are_path_checked(tmp_path: Path, text: str, status: str) -> None:
    found = refs(report(tmp_path, f"`{text}`\n"), "path")
    assert found[text].status == status
    assert text not in refs(report(tmp_path / "again", f"`{text}`\n"))


@pytest.mark.parametrize("text", ["Cargo.toml", "go.mod", "go.work", "rust-toolchain"])
def test_without_that_language_a_manifest_is_another_projects(tmp_path: Path, text: str) -> None:
    found = report(tmp_path, f"`{text}`\n", PYTHON_ONLY)
    assert all(ref.status != "missing" for ref in found.docs["docs/a.md"].references)


def test_a_bare_source_file_name_is_a_file_name_not_a_symbol(tmp_path: Path) -> None:
    found = report(tmp_path, "`main.rs` and `server.go`\n")
    assert not refs(found)


# ── Caching ──────────────────────────────────────────────────────────────


def test_a_second_report_reuses_the_definitions_and_sees_an_edit(tmp_path: Path) -> None:
    index = DocIndex(tmp_path / "repo")
    assert refs(report(tmp_path, "`AppState::reset()`\n", index=index))["AppState::reset()"].status == "missing"
    edited = {**RUST_GO_REPO, "crates/server/src/extra.rs": "impl AppState { pub fn reset(&mut self) {} }\n"}
    assert refs(report(tmp_path, "`AppState::reset()`\n", edited, index=index))["AppState::reset()"].status == "ok"
