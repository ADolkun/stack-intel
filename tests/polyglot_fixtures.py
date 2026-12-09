"""Repositories in languages other than Python and TypeScript, for the docs check: a Cargo
workspace beside a Go module (``RUST_GO_REPO``), and a report over one."""

from __future__ import annotations

import dataclasses
import textwrap
from collections.abc import Mapping, Sequence
from pathlib import Path
from types import MappingProxyType

from doc_config import doc_config
from fake_repo_files import repo_files_on_disk

from stack_intel.doc_refs import DocIndex, DocReport, Reference
from stack_intel.doc_rules import NoPages

DOCS_ONLY = {"scope": ["docs/**/*.md"], "route_prefixes": [], "reachability": None, "rules": [], "ignore": []}

MAIN_RS = """\
//! The server. `GoneInComment` lives only in this comment.
use axum::{routing::get, Router};

mod config;

/* An outer comment /* with a nested one */ naming BlockOnly. */
#[derive(Debug, Clone)]
pub struct AppState {
    pub name: String,
}

impl AppState {
    pub fn new() -> Self {
        let label = r#"a "raw" string // not a comment"#;
        Self { name: label.to_string() }
    }
}

pub enum Status {
    Active,
    Stopped(u8),
}

/// vanished() was removed.
pub fn health() -> &'static str {
    "ok"
}

fn main() {
    let _app: Router = Router::new().route("/health", get(health));
}
"""

CONFIG_RS = """\
pub struct Settings {
    pub port: u16,
}

pub fn load() -> Settings {
    Settings { port: 8080 }
}
"""

SERVER_GO = """\
package server

import "net/http"

// GoneServer was removed.
type Server struct {
	Addr string
}

func NewServer(addr string) *Server {
	return &Server{Addr: addr}
}

func (s *Server) Start() error {
	return http.ListenAndServe(s.Addr, nil)
}
"""

MAIN_GO = """\
package main

import "example.com/shop/internal/server"

func main() {
	_ = server.NewServer(":8080").Start()
}
"""

RUST_GO_REPO: dict[str, str] = {
    "Cargo.toml": '[workspace]\nmembers = ["crates/server"]\n',
    "Cargo.lock": "version = 4\n",
    "rust-toolchain.toml": '[toolchain]\nchannel = "1.95"\n',
    "crates/server/Cargo.toml": '[package]\nname = "server"\nversion = "0.1.0"\n',
    "crates/server/src/main.rs": MAIN_RS,
    "crates/server/src/config.rs": CONFIG_RS,
    "go.mod": "module example.com/shop\n\ngo 1.27\n",
    "go.sum": "",
    "internal/server/server.go": SERVER_GO,
    "cmd/api/main.go": MAIN_GO,
    "docs/README.md": "# Docs\n",
}


def report(
    tmp_path: Path,
    doc: str,
    files: Mapping[str, str] = RUST_GO_REPO,
    *,
    index: DocIndex | None = None,
    agent_files: frozenset[str] = frozenset(),
    symlinks: Mapping[str, str] = MappingProxyType({}),
    symbols: Sequence[Mapping[str, object]] = (),
) -> DocReport:
    """The docs check of ``files`` with ``doc`` as ``docs/a.md``, every file tracked, no backend or
    frontend. ``symlinks``: tracked paths that are symbolic links, to the targets given;
    ``symbols``: the Python and TypeScript symbol index's rows."""
    root = tmp_path / "repo"
    for rel, text in {**files, "docs/a.md": textwrap.dedent(doc).lstrip("\n")}.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    for rel, target in symlinks.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.symlink_to(target)
    return (index or DocIndex(root)).report(
        repo_files_on_disk(root),
        [],
        [],
        [],
        symbols,
        True,
        dataclasses.replace(doc_config(layout="", **DOCS_ONLY), agent_files=agent_files),
        pages=NoPages(),
    )


def refs(found: DocReport, kind: str = "symbol") -> dict[str, Reference]:
    return {ref.text: ref for ref in found.docs["docs/a.md"].references if ref.kind == kind}
