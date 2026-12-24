"""Checkouts where cargo, go, just or task reads what the repository listing does not show,
or what the doc makes before it runs the command: a submodule that is not
checked out, an untracked or ignored file, a link, a file the doc generates or
tells the reader to create, go's flags and patterns, and a placeholder.

Each ``Layout`` is one real git repository. ``tests/test_cargo_go_commands.py``
checks the docs check's verdicts on it, and ``tests/command_oracle.py`` also
initializes its submodules and runs each ``run`` line with the real cargo and
go, which must succeed: none of the commands is missing.
"""

from __future__ import annotations

import os
import subprocess
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path


def _crate(name: str, extra: str = "") -> str:
    return f'[package]\nname = "{name}"\nversion = "0.1.0"\nedition = "2021"\n{extra}'


_MAIN = 'fn main() {\n    println!("ran");\n}\n'
_GO_MAIN = 'package main\n\nimport "fmt"\n\nfunc main() {\n\tfmt.Println("ran")\n}\n'
_SCAFFOLD = """package main

import (
	"os"
	"path/filepath"
)

// scaffold new <name> writes services/<name>/main.go.
func main() {
	dir := filepath.Join("services", os.Args[2])
	if err := os.MkdirAll(dir, 0o755); err != nil {
		panic(err)
	}
	src := "package main\\n\\nimport \\"fmt\\"\\n\\nfunc main() {\\n\\tfmt.Println(\\"ran " + os.Args[2] + "\\")\\n}\\n"
	if err := os.WriteFile(filepath.Join(dir, "main.go"), []byte(src), 0o644); err != nil {
		panic(err)
	}
}
"""
_STORE_TEST = 'package store\n\nimport "testing"\n\nfunc TestX(t *testing.T) {}\n'


@dataclass(frozen=True)
class Layout:
    """``files`` are committed; ``untracked`` are on disk and not ignored;
    ``ignored`` are on disk and ignored by the committed ``.gitignore``;
    ``links`` are committed symbolic links (path → target); ``submodules``
    are committed and then deinitialized (path → its files). ``verdicts``:
    each command reference of ``README.md`` with its status. ``run``:
    the shell lines that do what the doc says, in the checkout with its
    submodules initialized.
    """

    name: str
    files: Mapping[str, str]
    verdicts: tuple[tuple[str, str], ...]
    run: tuple[str, ...]
    untracked: Mapping[str, str] = field(default_factory=dict)
    ignored: Mapping[str, str] = field(default_factory=dict)
    links: Mapping[str, str] = field(default_factory=dict)
    submodules: Mapping[str, Mapping[str, str]] = field(default_factory=dict)


LAYOUTS: tuple[Layout, ...] = (
    Layout(
        "an alias defined below the root",
        {
            "rust/Cargo.toml": _crate("app", '[workspace]\nmembers = ["xtask"]\n'),
            "rust/src/main.rs": _MAIN,
            "rust/xtask/Cargo.toml": _crate("xtask"),
            "rust/xtask/src/main.rs": _MAIN,
            "rust/.cargo/config.toml": '[alias]\nxtask = "run --package xtask --"\n',
            "README.md": "Package it with `cargo xtask dist`.\n",
        },
        (("cargo xtask dist", "not_checked"),),
        ("cd rust && cargo xtask dist",),
    ),
    Layout(
        "cargo's own aliases with the package below the root",
        {
            "src-tauri/Cargo.toml": _crate("app"),
            "src-tauri/src/main.rs": _MAIN,
            "README.md": "Build with `cargo b`, test with `cargo t`.\n",
        },
        (("cargo b", "not_checked"), ("cargo t", "not_checked")),
        ("cd src-tauri && cargo b", "cd src-tauri && cargo t"),
    ),
    Layout(
        "a member and a directory in submodules that are not checked out",
        {
            "Cargo.toml": '[workspace]\nmembers = ["crates/*"]\nexclude = ["third_party"]\nresolver = "2"\n',
            "crates/app/Cargo.toml": _crate("app"),
            "crates/app/src/main.rs": _MAIN,
            "README.md": (
                "Run `cargo run -p ext` or `cargo run --bin ext`, and the helper with "
                "`cd third_party/tool && cargo run --bin helper`.\n"
            ),
        },
        (
            ("cargo run -p ext", "not_checked"),
            ("cargo run --bin ext", "not_checked"),
            ("cargo run --bin helper", "not_checked"),
        ),
        ("cargo run -p ext", "cargo run --bin ext", "cd third_party/tool && cargo run --bin helper"),
        submodules={
            "crates/ext": {"Cargo.toml": _crate("ext"), "src/main.rs": _MAIN},
            "third_party/tool": {"Cargo.toml": _crate("helper", "[workspace]\n"), "src/main.rs": _MAIN},
        },
    ),
    Layout(
        "untracked targets and packages",
        {
            "Cargo.toml": '[workspace]\nmembers = ["crates/*"]\nresolver = "2"\n',
            "crates/app/Cargo.toml": _crate("app"),
            "crates/app/src/main.rs": _MAIN,
            "README.md": "Run `cargo run --bin newtool` and `cargo run -p fresh`.\n",
        },
        (("cargo run --bin newtool", "ok"), ("cargo run -p fresh", "ok")),
        ("cargo run --bin newtool", "cargo run -p fresh"),
        untracked={
            "crates/app/src/bin/newtool.rs": _MAIN,
            "crates/fresh/Cargo.toml": _crate("fresh"),
            "crates/fresh/src/main.rs": _MAIN,
        },
    ),
    Layout(
        "ignored and generated targets",
        {
            "Cargo.toml": _crate("app"),
            "src/main.rs": _MAIN,
            ".gitignore": "/src/bin/local.rs\n/src/bin/gen_schema.rs\n",
            "Makefile": "codegen:\n\tmkdir -p src/bin && printf 'fn main() {}\\n' > src/bin/gen_schema.rs\n",
            "README.md": ("Run `cargo run --bin local`.\n\n```sh\nmake codegen\ncargo run --bin gen_schema\n```\n"),
        },
        (
            ("cargo run --bin local", "local_only"),
            ("make codegen", "ok"),
            ("cargo run --bin gen_schema", "not_checked"),
        ),
        ("cargo run --bin local", "make codegen && cargo run --bin gen_schema"),
        ignored={"src/bin/local.rs": _MAIN},
    ),
    Layout(
        "targets a fresh clone lacks and git ignores",
        {
            "Cargo.toml": _crate("app"),
            "src/main.rs": _MAIN,
            "go.mod": "module example.com/shop\n\ngo 1.27\n",
            "gen/doc.go": "package gen\n",
            ".gitignore": "/src/bin/schema.rs\n/gen/api/\n",
            "README.md": "Run `cargo run --bin schema` and `go run ./gen/api`.\n",
        },
        (("cargo run --bin schema", "local_only"), ("go run ./gen/api", "local_only")),
        (
            "mkdir -p src/bin && printf 'fn main() {}\\n' > src/bin/schema.rs && cargo run --bin schema",
            "mkdir -p gen/api && printf 'package main\\n\\nfunc main() {}\\n' > gen/api/main.go && go run ./gen/api",
        ),
    ),
    Layout(
        "a linked target directory",
        {
            "Cargo.toml": _crate("app"),
            "src/main.rs": _MAIN,
            "tools/dump.rs": _MAIN,
            "README.md": "Dump it with `cargo run --bin dump`.\n",
        },
        (("cargo run --bin dump", "unresolved"),),
        ("cargo run --bin dump",),
        links={"src/bin": "../tools"},
    ),
    Layout(
        "a target the prose says to create",
        {
            "Cargo.toml": _crate("app"),
            "src/main.rs": _MAIN,
            "README.md": "Create `src/bin/report.rs`, then run `cargo run --bin report`.\n",
        },
        (("cargo run --bin report", "not_checked"),),
        ("mkdir -p src/bin && printf 'fn main() {}\\n' > src/bin/report.rs && cargo run --bin report",),
    ),
    Layout(
        "a path dependency the workspace declares",
        {
            "Cargo.toml": (
                '[workspace]\nmembers = ["app"]\nresolver = "2"\n\n'
                '[workspace.dependencies]\ncore = { path = "libs/core" }\n'
            ),
            "app/Cargo.toml": _crate("app", "\n[dependencies]\ncore = { workspace = true }\n"),
            "app/src/main.rs": _MAIN,
            "libs/core/Cargo.toml": _crate("core"),
            "libs/core/src/lib.rs": "",
            "README.md": "Run `cargo run --bin app` and `cargo run -p core`.\n",
        },
        (("cargo run --bin app", "ok"), ("cargo run -p core", "ok")),
        ("cargo run --bin app",),
    ),
    Layout(
        "a placeholder with spaces",
        {
            "Cargo.toml": _crate("app"),
            "src/main.rs": _MAIN,
            "examples/demo.rs": _MAIN,
            "README.md": "Run one with `cargo run --release --example <example name>`.\n",
        },
        (("cargo run --release --example <example name>", "skipped"),),
        ("cargo run --release --example demo",),
    ),
    Layout(
        "go's patterns, test arguments, overlays and a generator",
        {
            "go.mod": "module example.com/shop\n\ngo 1.27\n",
            "internal/store/store.go": "package store\n",
            "internal/store/store_test.go": _STORE_TEST,
            "overlay.json": '{"Replace": {"virtual/main.go": "overlay/main.go.txt"}}\n',
            "overlay/main.go.txt": _GO_MAIN,
            "tools/scaffold/main.go": _SCAFFOLD,
            "README.md": (
                "Check `go vet ./int...`, test `go test ./internal/store -run TestX -v ./fixtures-arg`, "
                "build `go build -overlay overlay.json ./virtual`.\n\n"
                "```sh\ngo run ./tools/scaffold new billing\ngo run ./services/billing\n```\n"
            ),
        },
        (
            ("go vet ./int...", "skipped"),
            ("go test ./internal/store -run TestX -v ./fixtures-arg", "ok"),
            ("go build -overlay overlay.json ./virtual", "not_checked"),
            ("go run ./tools/scaffold new billing", "ok"),
            ("go run ./services/billing", "not_checked"),
        ),
        (
            "go vet ./int...",
            "go test ./internal/store -run TestX -v ./fixtures-arg",
            "go build -overlay overlay.json ./virtual",
            "go run ./tools/scaffold new billing && go run ./services/billing",
        ),
    ),
    Layout(
        "go paths written as examples",
        {
            "go.mod": "module example.com/shop\n\ngo 1.27\n",
            "main.go": _GO_MAIN,
            "README.md": "Test a package with `go test ./path/to/package`, or run a file with `go run hello.go`.\n",
        },
        (("go test ./path/to/package", "skipped"), ("go run hello.go", "not_checked")),
        ("printf 'package main\\n\\nfunc main() {}\\n' > hello.go && go run hello.go",),
    ),
    Layout(
        "program arguments after cargo run's first positional",
        {
            "Cargo.toml": '[workspace]\nmembers = ["app", "xtask"]\ndefault-members = ["app"]\nresolver = "2"\n',
            ".cargo/config.toml": '[alias]\nxt = "run -p xtask"\n',
            "app/Cargo.toml": _crate("app", 'default-run = "app"\n'),
            "app/src/main.rs": _MAIN,
            "app/src/bin/admin.rs": _MAIN,
            "xtask/Cargo.toml": _crate("xtask"),
            "xtask/src/main.rs": _MAIN,
            "README.md": (
                "Serve with `cargo run serve -p 8080` or `cargo run --bin admin serve -p 8080`; "
                "`cargo run serve --bin gone92` passes the flag on. Ship with `cargo xt dist -p gone33`.\n"
            ),
        },
        (("cargo run --bin admin serve -p 8080", "ok"), ("cargo xt dist -p gone33", "ok")),
        (
            "cargo run serve -p 8080",
            "cargo run --bin admin serve -p 8080",
            "cargo run serve --bin gone92",
            "cargo xt dist -p gone33",
        ),
    ),
    Layout(
        "a go package whose files git ignores",
        {
            "go.mod": "module example.com/shop\n\ngo 1.27\n",
            "main.go": _GO_MAIN,
            ".gitignore": "*.pb.go\n",
            "README.md": "Check the generated code with `go vet ./internal/pb/...` and `go build ./internal/pb`.\n",
        },
        (("go vet ./internal/pb/...", "skipped"), ("go build ./internal/pb", "skipped")),
        ("go vet ./internal/pb/...", "go build ./internal/pb"),
        ignored={"internal/pb/api.pb.go": "package pb\n"},
    ),
    Layout(
        "an ignored generated crate a member glob takes",
        {
            "Cargo.toml": '[workspace]\nmembers = ["crates/*"]\nresolver = "2"\n',
            "crates/app/Cargo.toml": _crate("app"),
            "crates/app/src/main.rs": _MAIN,
            ".gitignore": "/crates/generated/\n",
            "README.md": (
                "Run `cargo run --bin api-dump`, `cargo run -p generated-models` "
                "and `cargo run --bin generated-models`.\n"
            ),
        },
        (
            ("cargo run --bin api-dump", "unresolved"),
            ("cargo run -p generated-models", "unresolved"),
            ("cargo run --bin generated-models", "unresolved"),
        ),
        ("cargo run --bin api-dump", "cargo run -p generated-models", "cargo run --bin generated-models"),
        ignored={
            "crates/generated/Cargo.toml": _crate("generated-models", 'default-run = "generated-models"\n'),
            "crates/generated/src/main.rs": _MAIN,
            "crates/generated/src/bin/api-dump.rs": _MAIN,
        },
    ),
    Layout(
        "commands of another repository",
        {
            "Cargo.toml": _crate("app"),
            "src/main.rs": _MAIN,
            "go.mod": "module example.com/shop\n\ngo 1.27\n",
            "main.go": _GO_MAIN,
            "README.md": (
                "[widgets](https://github.com/acme/widgets): `go run ./cmd/widgetd` and "
                "`cargo run --bin widgetd`.\n\n"
                "The upstream runs `go build ./cmd/upstreamd` and `cargo run --example upstreamd`.\n"
            ),
        },
        (
            ("go run ./cmd/widgetd", "skipped"),
            ("cargo run --bin widgetd", "unresolved"),
            ("go build ./cmd/upstreamd", "skipped"),
            ("cargo run --example upstreamd", "unresolved"),
        ),
        (),
    ),
)

# Layouts whose commands run just or task; the oracle runs them with those tools.
JUST_TASK_LAYOUTS: tuple[Layout, ...] = (
    Layout(
        "an ignored justfile below the root",
        {
            "justfile": "build:\n    @echo build\n",
            ".gitignore": "/backend/justfile\n",
            "backend/main.py": "",
            "README.md": "Run `cd backend && just worker`.\n",
        },
        (("just worker", "local_only"),),
        ("cd backend && just worker",),
        ignored={"backend/justfile": "worker:\n    @echo worker\n"},
    ),
    Layout(
        "an ignored justfile in another letter case below the root",
        {
            "justfile": "build:\n    @echo build\n",
            ".gitignore": "/sub/Justfile\n/lib/JUSTFILE\n",
            "sub/main.py": "",
            "lib/main.py": "",
            "README.md": "Run `cd sub && just local` and `cd lib && just shout`.\n",
        },
        (("just local", "local_only"), ("just shout", "local_only")),
        ("cd sub && just local", "cd lib && just shout"),
        ignored={"sub/Justfile": "local:\n    @echo local\n", "lib/JUSTFILE": "shout:\n    @echo shout\n"},
    ),
    Layout(
        "an ignored Taskfile before the tracked one of an included directory",
        {
            "Taskfile.yml": "version: '3'\n\nincludes:\n  a: ./a\n\ntasks:\n  build: echo build\n",
            "a/Taskfile.dist.yml": "version: '3'\n\ntasks:\n  dist: echo dist\n",
            ".gitignore": "/a/Taskfile.yml\n",
            "README.md": "Run `task a:local`.\n",
        },
        (("task a:local", "local_only"),),
        ("task a:local",),
        ignored={"a/Taskfile.yml": "version: '3'\n\ntasks:\n  local: echo local\n"},
    ),
    Layout(
        "an untracked Taskfile below the root",
        {
            "Taskfile.yml": "version: '3'\n\ntasks:\n  build: echo build\n",
            "web/index.html": "",
            "README.md": "Run `cd web && task dev`.\n",
        },
        (("task dev", "not_checked"),),
        ("cd web && task dev",),
        untracked={"web/Taskfile.yml": "version: '3'\n\ntasks:\n  dev: echo dev\n"},
    ),
    Layout(
        "a justfile and a Taskfile the doc writes",
        {
            "tools/justfile": "lint:\n    @echo lint\n",
            "tools/Taskfile.yml": "version: '3'\n\ntasks:\n  lint: echo lint\n",
            "README.md": (
                "```sh\nprintf 'hello:\\n    @echo hello\\n' > justfile\njust hello\n"
                "printf 'version: 3\\ntasks:\\n  hi: echo hi\\n' > Taskfile.yml\ntask hi\n```\n"
            ),
        },
        (("just hello", "not_checked"), ("task hi", "not_checked")),
        (
            "printf 'hello:\\n    @echo hello\\n' > justfile && just hello",
            "printf 'version: 3\\ntasks:\\n  hi: echo hi\\n' > Taskfile.yml && task hi",
        ),
    ),
)


def _git(root: Path, *args: str) -> None:
    subprocess.run(
        ["git", "-c", "protocol.file.allow=always", *args], cwd=root, check=True, capture_output=True, env=git_env()
    )


def git_env() -> dict[str, str]:
    return {
        **os.environ,
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_AUTHOR_NAME": "t",
        "GIT_AUTHOR_EMAIL": "t@example.com",
        "GIT_COMMITTER_NAME": "t",
        "GIT_COMMITTER_EMAIL": "t@example.com",
    }


def _write(root: Path, files: Mapping[str, str]) -> None:
    for rel, text in files.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")


def write_layout(base: Path, layout: Layout) -> Path:
    """``layout`` as a git repository under ``base`` (its submodules' sources beside it), as the
    docs check sees it: the submodules are not checked out. Returns the repository's root.
    """
    root = base / "repo"
    root.mkdir(parents=True)
    _git(root, "init", "-q")
    _write(root, layout.files)
    for rel, target in layout.links.items():
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).symlink_to(target)
    for index, (path, files) in enumerate(layout.submodules.items()):
        source = base / f"submodule-{index}"
        source.mkdir()
        _git(source, "init", "-q")
        _write(source, files)
        _git(source, "add", "-A")
        _git(source, "commit", "-q", "-m", "submodule")
        _git(root, "submodule", "add", "-q", str(source), path)
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", "layout")
    for path in layout.submodules:
        _git(root, "submodule", "deinit", "-q", "-f", path)
    _write(root, {**layout.untracked, **layout.ignored})
    return root


def check_out_submodules(root: Path) -> None:
    _git(root, "submodule", "update", "-q", "--init")
