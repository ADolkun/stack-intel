"""Repositories in languages other than Python and TypeScript, for the docs check: a Cargo
workspace beside a Go module (``RUST_GO_REPO``), and a report over one.
"""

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

DOCS_ONLY = {
    "scope": ["docs/**/*.md"],
    "route_prefixes": list[str](),
    "reachability": None,
    "rules": list[Mapping[str, object]](),
    "ignore": list[str](),
}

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
    rules: Sequence[Mapping[str, object]] = (),
) -> DocReport:
    """The docs check of ``files`` with ``doc`` as ``docs/a.md``, every file tracked, no backend or
    frontend. ``symlinks``: tracked paths that are symbolic links, to the targets given;
    ``symbols``: the Python and TypeScript symbol index's rows; ``rules``: ``[[docs.rules]]`` tables.
    """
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
        frontend_available=True,
        config=dataclasses.replace(
            doc_config(layout="", **{**DOCS_ONLY, "rules": list(rules)}), agent_files=agent_files
        ),
        pages=NoPages(),
    )


def refs(found: DocReport, kind: str = "symbol") -> dict[str, Reference]:
    return {ref.text: ref for ref in found.docs["docs/a.md"].references if ref.kind == kind}


def _crate(name: str, extra: str = "") -> str:
    return f'[package]\nname = "{name}"\nversion = "0.1.0"\nedition = "2021"\n{extra}'


_MAIN = 'fn main() {\n    println!("{:?}", std::env::args().skip(1).collect::<Vec<_>>());\n}\n'
_GO_MAIN = "package main\n\nfunc main() {}\n"

# A Cargo workspace (a default member, a non-default one, a library, an xtask crate and
# aliases) and Go modules (one with a go.work and a tool directive, one alone), each command
# form in a doc. `tests/command_oracle.py` runs these commands with the real cargo and go.
COMMANDS_REPO: dict[str, str] = {
    "Cargo.toml": textwrap.dedent(
        """\
        [workspace]
        members = ["crates/*", "xtask"]
        default-members = ["crates/app"]
        resolver = "2"

        [workspace.package]
        rust-version = "1.85"
        """
    ),
    ".cargo/config.toml": textwrap.dedent(
        """\
        [alias]
        xtask = "run --package xtask --"
        seed = "run --bin seed"
        again = "seed"
        demo = ["run", "--example", "demo"]
        gone = "run --bin gone"
        """
    ),
    "rust-toolchain.toml": '[toolchain]\nchannel = "stable"\n',
    "crates/app/Cargo.toml": _crate(
        "app", 'default-run = "app"\n\n[[bin]]\nname = "app-admin"\npath = "src/admin.rs"\n'
    ),
    "crates/app/src/main.rs": _MAIN,
    "crates/app/src/admin.rs": _MAIN,
    "crates/app/src/bin/seed.rs": _MAIN,
    "crates/app/examples/demo.rs": _MAIN,
    "crates/worker/Cargo.toml": _crate("worker"),
    "crates/worker/src/main.rs": _MAIN,
    "crates/worker/README.md": "Run `cargo run --bin worker` here, or `cargo run --bin gone`.\n",
    "crates/shared/Cargo.toml": _crate("shared"),
    "crates/shared/src/lib.rs": "pub fn shared() {}\n",
    "xtask/Cargo.toml": _crate("xtask"),
    "xtask/src/main.rs": _MAIN,
    "go/go.mod": "module example.com/shop\n\ngo 1.27\n\ntool example.com/shop/cmd/gen\n",
    "go/go.work": "go 1.27\n\nuse (\n\t.\n\t./plugins/extra\n)\n",
    "go/cmd/server/main.go": _GO_MAIN,
    "go/cmd/gen/main.go": _GO_MAIN,
    "go/internal/store/store.go": "package store\n",
    "go/empty/README.md": "No Go here.\n",
    "go/plugins/extra/go.mod": "module example.com/extra\n\ngo 1.27\n",
    "go/plugins/extra/cmd/extra/main.go": _GO_MAIN,
    "go/README.md": "Run `go run ./cmd/server`, `go run ./cmd/gone` and `go test ./...` here.\n",
    "services/api/go.mod": "module example.com/api\n\ngo 1.27\n",
    "services/api/cmd/api/main.go": _GO_MAIN,
}

# The root README's cargo commands and docs/go.md's go commands: each its own code span, so
# each runs from wherever the reader is. Apart, so no `cargo build` before a go command
# may have made its directory.
CARGO_COMMANDS: tuple[str, ...] = (
    "cargo run --bin app",
    "cargo run --bin app-admin",
    "cargo run --bin seed",
    "cargo run --bin worker",
    "cargo run --bin gone",
    "cargo run --bin app_admin",
    "cargo run --example demo",
    "cargo run --example nope",
    "cargo run -p worker",
    "cargo run -p ghost",
    "cargo run -p app@0.1.0",
    "cargo run -p shared",
    "cargo run --package=xtask -- hello",
    "cargo xtask hello",
    "cargo seed",
    "cargo again",
    "cargo demo",
    "cargo gone",
    "cargo r --bin seed",
    "cargo r --bin gone",
    "cargo fmt",
    "cargo +nightly run --bin gone",
    "cargo --config alias.x=1 run --bin gone",
    "cargo run --manifest-path crates/app/Cargo.toml --bin gone",
    "cargo run -Z unstable-options --bin gone",
    "cargo -C crates/worker run --bin gone",
    "cargo run -p 'g*'",
    "CARGO_TARGET_DIR=out cargo run --bin gone",
    "(cd crates/worker && cargo run --bin worker)",
    "(cd crates/worker && cargo run --bin app-admin)",
    # Last: `build` is a producer word, after which a missing name may have been made.
    "cargo build -p shared",
    "cargo build -p serde",
    "cargo test -p ghost",
)
GO_COMMANDS: tuple[str, ...] = (
    "go run ./cmd/server",
    "go run ./cmd/gone",
    "go -C go run ./cmd/server",
    "go run -C go ./cmd/server",
    "go -C go run ./cmd/gone",
    "go -C go test ./...",
    "go -C go build ./cmd/...",
    "go -C go build ./nope/...",
    "go -C go test ./nope",
    "go -C go vet ./internal/store",
    "go -C go run ./cmd/server/main.go",
    "go -C go run ./cmd/gone/main.go",
    "go -C go run ./empty",
    "go -C go run ./plugins/extra/cmd/extra",
    "go -C go tool gen",
    "go -C go tool vet",
    "go -C go tool nope",
    "go -C services/api run ./cmd/api",
    "go -C services/api run ./cmd/server",
    "go install ./cmd/server",
    "go run example.com/shop/cmd/server",
    "go run cmd/server",
    "GOFLAGS=-mod=mod go -C go run ./cmd/gone",
    "go -C go test -coverprofile ./cover.out ./...",
    "go -C go test -mystery ./nope",
)


def _listing(title: str, commands: Sequence[str]) -> str:
    return f"# {title}\n\n" + "".join(f"- `{command}`\n" for command in commands)


def commands_repo() -> dict[str, str]:
    """``COMMANDS_REPO`` with ``README.md`` listing ``CARGO_COMMANDS`` and ``docs/go.md`` ``GO_COMMANDS``."""
    return {
        **COMMANDS_REPO,
        "README.md": _listing("Cargo", CARGO_COMMANDS),
        "docs/go.md": _listing("Go", GO_COMMANDS),
    }


# A justfile with an import, two modules, an alias, private and parameter recipes, and text at
# column 0 inside a string; a second justfile below it; a Taskfile with a wildcard task, an
# internal one, a namespaced include with an alias and an exclude, and a flattened include; a
# second Taskfile below it. Every recipe and task only echoes, so `tests/command_oracle.py` runs
# the docs' commands with the real just and task.
JUST_TASK_REPO: dict[str, str] = {
    "justfile": textwrap.dedent(
        """\
        import 'just/extra.just'
        mod db
        mod site 'site/site.just'

        alias b := build

        version := "1.0"

        # Build everything
        build:
            @echo build

        [doc('Run the tests')]
        test *args:
            @echo test {{args}}

        deploy env='staging':
            @echo deploy {{env}}

        _helper:
            @echo helper

        [private]
        hidden:
            @echo hidden

        [linux]
        linux-only:
            @echo linux

        notes := '''
        notarecipe:
        '''
        """
    ),
    "just/extra.just": "lint:\n    @echo lint\n",
    "db.just": "migrate:\n    @echo migrate\n\nseed count:\n    @echo seed {{count}}\n",
    "site/site.just": "serve:\n    @echo serve\n",
    "backend/justfile": "worker:\n    @echo worker\n",
    "Taskfile.yml": textwrap.dedent(
        """\
        version: '3'

        includes:
          tools:
            taskfile: ./tools
            aliases: [t]
            excludes: [secret]
          flat:
            taskfile: ./flat/Taskfile.yml
            flatten: true

        tasks:
          default: echo default
          build:
            desc: Build it
            aliases: [b]
            cmds:
              - echo build
          gen-*:
            cmds:
              - echo gen
          private:
            internal: true
            cmds:
              - echo private
        """
    ),
    "tools/Taskfile.yml": "version: '3'\n\ntasks:\n  default: echo tools\n  fmt: echo fmt\n  secret: echo secret\n",
    "flat/Taskfile.yml": "version: '3'\n\ntasks:\n  flatty: echo flatty\n",
    "web/Taskfile.yml": "version: '3'\n\ntasks:\n  dev: echo dev\n",
    "web/README.md": "Run `task dev` here, or `task build`.\n",
}

# The root README's just commands and docs/task.md's task commands, with the verdict of each
# command reference. `just test unit integration` is one reference: its other words are arguments.
# A span of plain words whose first is no recipe or task (`just nope`) reads as English: no reference.
JUST_COMMANDS: tuple[tuple[str, tuple[tuple[str, str], ...]], ...] = (
    ("just build", (("just build", "ok"),)),
    ("just b", (("just b", "ok"),)),
    ("just -n build", (("just -n build", "ok"),)),
    ("just test unit integration", (("just test", "ok"),)),
    ("just deploy prod", (("just deploy", "ok"),)),
    ("just lint", (("just lint", "ok"),)),
    ("just db migrate", (("just db", "ok"), ("just db migrate", "ok"))),
    ("just db::migrate", (("just db::migrate", "ok"),)),
    ("just db seed 3", (("just db", "ok"), ("just db seed", "ok"))),
    ("just site serve", (("just site", "ok"), ("just site serve", "ok"))),
    ("just _helper", (("just _helper", "ok"),)),
    ("just hidden", (("just hidden", "ok"),)),
    ("just version=2 build", (("just version=2 build", "ok"),)),
    ("just ./build", (("just ./build", "ok"),)),
    ("just backend/worker", (("just backend/worker", "ok"),)),
    ("just nope", ()),
    ("just -n nope", (("just -n nope", "unresolved"),)),
    ("just -n notarecipe", (("just -n notarecipe", "unresolved"),)),
    ("just db nope", (("just db", "ok"), ("just db nope", "unresolved"))),
    ("just db::nope", (("just db::nope", "unresolved"),)),
    ("just build nope", (("just build", "ok"), ("just build nope", "unresolved"))),
    ("just build --verbose", (("just build", "ok"), ("just build --verbose", "unresolved"))),
    ("just build 8080", (("just build", "ok"), ("just build 8080", "unresolved"))),
    ("just build v1.2.3", (("just build", "ok"), ("just build v1.2.3", "unresolved"))),
    ("just build FOO=1", (("just build", "ok"), ("just build FOO=1", "skipped"))),
    ("just build foo=1", (("just build", "ok"), ("just build foo=1", "unresolved"))),
    ("just db::", (("just db::", "ok"),)),
    ("just db:: migrate", (("just db::", "unresolved"),)),
    ("just -n nope build", (("just -n nope", "unresolved"),)),
    ("just now", ()),
    ("just backend/build", (("just backend/build", "unresolved"),)),
    ("just worker", (("just worker", "not_checked"),)),
    ("just linux-only", (("just linux-only", "not_checked"),)),
    ("just nothere=1 build", (("just nothere=1 build", "not_checked"),)),
    ("just nope::build", (("just nope::build", "not_checked"),)),
    ("just --set version 2 build", (("just --set version 2 build", "not_checked"),)),
    ("just -f justfile build", (("just -f justfile build", "not_checked"),)),
    ("just --unknown build", (("just --unknown build", "not_checked"),)),
    ("just ../build", (("just ../build", "not_checked"),)),
    ("JUST_UNSTABLE=1 just build", (("just build", "not_checked"),)),
    ("just --list", ()),
    ("just", ()),
)
TASK_COMMANDS: tuple[tuple[str, tuple[tuple[str, str], ...]], ...] = (
    ("task build", (("task build", "ok"),)),
    ("task b", (("task b", "ok"),)),
    ("task -n build", (("task -n build", "ok"),)),
    ("task gen-docs", (("task gen-docs", "ok"),)),
    ("task gen-a:b", (("task gen-a:b", "ok"),)),
    ("task tools", (("task tools", "ok"),)),
    ("task tools:fmt", (("task tools:fmt", "ok"),)),
    ("task t:fmt", (("task t:fmt", "ok"),)),
    ("task t", (("task t", "ok"),)),
    ("task flatty", (("task flatty", "ok"),)),
    ("task VAR=1 build", (("task VAR=1 build", "ok"),)),
    ("task build -- extra", (("task build -- extra", "ok"),)),
    ("task nope", ()),
    ("task -n nope", (("task -n nope", "unresolved"),)),
    ("task tools:nope", (("task tools:nope", "unresolved"),)),
    ("task flat:flatty", (("task flat:flatty", "unresolved"),)),
    ("task build nope", (("task build", "ok"), ("task build nope", "unresolved"))),
    ("task build ./x", (("task build", "ok"), ("task build ./x", "unresolved"))),
    ("task private", (("task private", "not_checked"),)),
    ("task tools:secret", (("task tools:secret", "not_checked"),)),
    ("task dev", (("task dev", "not_checked"),)),
    ("task -o group build", (("task -o group build", "not_checked"),)),
    ("task -t Taskfile.yml build", (("task -t Taskfile.yml build", "not_checked"),)),
    ("task --mystery build", (("task --mystery build", "not_checked"),)),
    ("TASK_X_REMOTE_TASKFILES=1 task build", (("task build", "not_checked"),)),
    ("task --list", ()),
    ("task", ()),
)


def just_task_repo() -> dict[str, str]:
    """``JUST_TASK_REPO`` with ``README.md`` listing ``JUST_COMMANDS`` and ``docs/task.md`` ``TASK_COMMANDS``."""
    return {
        **JUST_TASK_REPO,
        "README.md": _listing("Just", [command for command, _ in JUST_COMMANDS]),
        "docs/task.md": _listing("Task", [command for command, _ in TASK_COMMANDS]),
    }
