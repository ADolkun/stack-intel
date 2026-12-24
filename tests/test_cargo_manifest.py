"""Cargo's files as ``cargo_manifest`` reads them (cargo 1.100): one file's
reading, and a repository's files put together from a working directory.
"""

from __future__ import annotations

import textwrap
from collections.abc import Mapping

import pytest
from conftest import TOMLLIB_READS_TOML_1_1

from stack_intel.cargo_manifest import (
    Alias,
    CargoConfig,
    CargoFile,
    CargoProject,
    Lockfile,
    Manifest,
    Targets,
    ToolchainFile,
    Workspace,
    WorkspaceTable,
    cargo_file_from_bytes,
    is_cargo_file,
)
from stack_intel.definition_files import Unreadable


def _read(rel: str, text: str) -> CargoFile | Unreadable:
    return cargo_file_from_bytes(rel, textwrap.dedent(text).encode())


def _project(files: Mapping[str, str]) -> CargoProject:
    return CargoProject(files, lambda rel: _read(rel, files[rel]))


def _crate(name: str, extra: str = "") -> str:
    return f'[package]\nname = "{name}"\nversion = "0.1.0"\nedition = "2021"\n{extra}'


def test_a_manifest_reads_its_package_targets_dependencies_and_workspace() -> None:
    manifest = _read(
        "Cargo.toml",
        """\
        [package]
        name = "app"
        edition = "2021"
        rust-version = "1.85"
        autoexamples = false
        workspace = "../root"

        [[bin]]
        name = "admin"
        path = "src/admin.rs"

        [[bin]]
        path = "src/nameless.rs"

        [dependencies]
        core = { path = "../core" }
        serde = "1"

        [target.'cfg(unix)'.dev-dependencies]
        unix-only = { path = "unix" }

        [workspace]
        members = ["crates/*"]
        exclude = ["crates/old"]
        default-members = ["crates/a"]
        package = { rust-version = "1.80" }
        """,
    )
    assert manifest == Manifest(
        name="app",
        edition="2021",
        bins=Targets(frozenset({"admin"}), frozenset({"src/admin.rs", "src/nameless.rs"}), unnamed=True),
        examples=Targets(auto=False),
        path_dependencies=("../core", "unix"),
        workspace_path="../root",
        workspace=WorkspaceTable(("crates/*",), ("crates/old",), ("crates/a",), "1.80"),
        rust_version="1.85",
    )


def test_a_virtual_manifest_has_no_package_name() -> None:
    manifest = _read("Cargo.toml", '[workspace]\nmembers = ["a"]\n')
    assert isinstance(manifest, Manifest)
    assert manifest.name is None
    assert manifest.workspace == WorkspaceTable(("a",), (), None, None)


def test_aliases_are_strings_split_on_spaces_or_arrays() -> None:
    config = _read(
        ".cargo/config.toml",
        """\
        [alias]
        xtask = "run --package xtask --"
        demo = ["run", "--example", "a b"]
        bad = 3
        """,
    )
    assert config == CargoConfig({"xtask": ("run", "--package", "xtask", "--"), "demo": ("run", "--example", "a b")})


def test_a_lockfile_lists_its_package_names() -> None:
    lock = _read("Cargo.lock", 'version = 4\n[[package]]\nname = "itoa"\n[[package]]\nname = "app"\n')
    assert lock == Lockfile(frozenset({"itoa", "app"}))


@pytest.mark.parametrize(
    ("rel", "text", "channel"),
    [
        ("rust-toolchain.toml", '[toolchain]\nchannel = "1.82.0"\ncomponents = ["clippy"]\n', "1.82.0"),
        ("rust-toolchain", "nightly-2026-11-01\n", "nightly-2026-11-01"),
        ("rust-toolchain", '[toolchain]\nchannel = "beta"\n', "beta"),
        ("rust-toolchain.toml", '[toolchain]\npath = "/opt/rust"\n', None),
    ],
)
def test_a_toolchain_file_pins_its_channel(rel: str, text: str, channel: str | None) -> None:
    assert _read(rel, text) == ToolchainFile(channel)


def test_a_manifest_that_does_not_parse_is_unreadable_with_the_toml_1_1_hint() -> None:
    found = _read("crates/a/Cargo.toml", "[package\n")
    assert isinstance(found, Unreadable)
    assert found.file == "crates/a/Cargo.toml"
    hint = "; if the file uses TOML 1.1 syntax, run stack-intel with Python 3.15"
    assert found.error.endswith(hint) is not TOMLLIB_READS_TOML_1_1


@pytest.mark.parametrize(
    ("rel", "expected"),
    [
        ("Cargo.toml", True),
        ("a/Cargo.lock", True),
        ("rust-toolchain", True),
        ("a/.cargo/config.toml", True),
        (".cargo/config", True),
        ("a/cargo/config.toml", False),
        ("Cargo.json", False),
    ],
)
def test_which_files_are_cargo_files(rel: str, expected: bool) -> None:
    assert is_cargo_file(rel) is expected


WORKSPACE = {
    "Cargo.toml": (
        '[workspace]\nmembers = ["crates/*"]\nexclude = ["crates/old"]\n[workspace.package]\nrust-version = "1.85"\n'
    ),
    "crates/app/Cargo.toml": _crate(
        "app", 'rust-version.workspace = true\n[dependencies]\nlib = { path = "../../lib" }\n'
    ),
    "crates/app/src/main.rs": "",
    "crates/app/src/bin/seed.rs": "",
    "crates/app/src/bin/tool/main.rs": "",
    "crates/app/src/bin/tool/helper.rs": "",
    "crates/app/examples/demo.rs": "",
    "crates/app/examples/big/main.rs": "",
    "crates/worker/Cargo.toml": _crate("worker"),
    "crates/worker/src/main.rs": "",
    "crates/old/Cargo.toml": _crate("old"),
    "lib/Cargo.toml": _crate("lib"),
    "lib/src/lib.rs": "",
    "rust-toolchain": "1.82\n",
    "rust-toolchain.toml": '[toolchain]\nchannel = "stable"\n',
}


def test_members_expand_globs_minus_exclude_plus_path_dependencies() -> None:
    project = _project(WORKSPACE)
    assert project.workspace("crates/app") == Workspace(
        "", ("crates/app", "crates/worker", "lib"), ("crates/app", "crates/worker", "lib")
    )


def test_an_excluded_package_is_its_own_workspace() -> None:
    assert _project(WORKSPACE).workspace("crates/old") == Workspace("crates/old", ("crates/old",), ("crates/old",))


def test_targets_are_declared_and_discovered() -> None:
    package = _project(WORKSPACE).package("crates/app")
    assert not isinstance(package, str)
    assert package.sure_bins == package.possible_bins == {"app", "seed", "tool"}
    assert package.sure_examples == package.possible_examples == {"demo", "big"}


@pytest.mark.parametrize(
    ("extra", "sure", "possible"),
    [
        ('autobins = false\n[[bin]]\nname = "x"\npath = "src/x.rs"\n', {"x"}, {"x", "app", "seed"}),
        ('[[bin]]\nname = "x"\npath = "src/main.rs"\n', {"x", "seed"}, {"x", "app", "seed"}),
        ('[[bin]]\npath = "src/y.rs"\n', {"app", "seed"}, None),
    ],
)
def test_what_switches_discovery_off_leaves_the_names_uncertain(
    extra: str, sure: set[str], possible: set[str] | None
) -> None:
    files = {"Cargo.toml": _crate("app", extra), "src/main.rs": "", "src/bin/seed.rs": ""}
    package = _project(files).package("")
    assert not isinstance(package, str)
    assert (package.sure_bins, package.possible_bins) == (sure, possible)


def test_edition_2015_with_a_declared_bin_makes_discovery_uncertain() -> None:
    files = {
        "Cargo.toml": '[package]\nname = "old"\nversion = "0.1.0"\n[[bin]]\nname = "x"\npath = "x.rs"\n',
        "src/bin/seed.rs": "",
    }
    package = _project(files).package("")
    assert not isinstance(package, str)
    assert (package.sure_bins, package.possible_bins) == ({"x"}, {"x", "seed"})


def test_default_run_is_the_package_there_else_the_default_members() -> None:
    files = {
        "Cargo.toml": '[workspace]\nmembers = ["a", "b"]\ndefault-members = ["b"]\n',
        "a/Cargo.toml": _crate("a"),
        "b/Cargo.toml": _crate("b"),
    }
    project = _project(files)
    assert _names(project.default_run("")) == ["b"]
    assert _names(project.default_run("a/src")) == ["a"]


def _names(found: object) -> list[str]:
    assert isinstance(found, list)
    return [package.name for package in found]


def test_without_default_members_a_virtual_root_runs_every_member_and_a_package_root_itself() -> None:
    virtual = {
        "Cargo.toml": '[workspace]\nmembers = ["a", "b"]\n',
        "a/Cargo.toml": _crate("a"),
        "b/Cargo.toml": _crate("b"),
    }
    assert _names(_project(virtual).default_run("")) == ["a", "b"]
    rooted = {"Cargo.toml": _crate("root", '[workspace]\nmembers = ["a"]\n'), "a/Cargo.toml": _crate("a")}
    assert _names(_project(rooted).default_run("")) == ["root"]


def test_no_manifest_above_the_directory_is_no_project() -> None:
    assert _project({"rust/Cargo.toml": _crate("a")}).default_run("") is None


@pytest.mark.parametrize(
    ("files", "start", "reason"),
    [
        (
            {"Cargo.toml": '[workspace]\nmembers = ["../outside"]\n'},
            "",
            "Cargo.toml lists a member outside the repository",
        ),
        (
            {"Cargo.toml": '[workspace]\nmembers = ["crates/**"]\n'},
            "",
            "Cargo.toml lists the members pattern 'crates/**', which the docs check does not expand",
        ),
        (
            {"Cargo.toml": '[workspace]\nmembers = ["crates/*"]\n', "crates/notes/a.txt": ""},
            "",
            "Cargo.toml lists the member crates/notes, which has no Cargo.toml",
        ),
        (
            {"Cargo.toml": '[workspace]\nmembers = ["gone"]\n'},
            "",
            "Cargo.toml lists the member gone, which has no Cargo.toml",
        ),
        (
            {"Cargo.toml": _crate("a", 'workspace = "../up"\n')},
            "",
            "Cargo.toml names a workspace outside the repository",
        ),
        (
            {"Cargo.toml": "[workspace]\nmembers = []\n", "a/Cargo.toml": _crate("a")},
            "a",
            "the workspace at Cargo.toml does not list a as a member, so cargo rejects it",
        ),
        (
            {"Cargo.toml": _crate("a", '[dependencies]\nb = { path = "b" }\n[workspace]\n'), "b/x.rs": ""},
            "",
            "Cargo.toml depends on b, which has no Cargo.toml",
        ),
        (
            {"Cargo.toml": '[workspace]\nmembers = ["a"]\ndefault-members = ["z"]\n', "a/Cargo.toml": _crate("a")},
            "",
            "default-members of Cargo.toml names z, which is no member",
        ),
    ],
)
def test_a_workspace_the_reader_cannot_settle_says_why(files: dict[str, str], start: str, reason: str) -> None:
    assert _project(files).workspace(start) == reason


def test_an_unparsable_manifest_is_the_reason() -> None:
    found = _project({"Cargo.toml": "[package\n"}).default_run("")
    assert isinstance(found, str)
    assert found.startswith("Cargo.toml could not be read: ")


def test_an_alias_is_read_from_the_directory_and_above() -> None:
    files = {
        "Cargo.toml": _crate("a"),
        ".cargo/config.toml": '[alias]\nroot = "build"\n',
        "sub/.cargo/config": '[alias]\nsub = "test"\n',
        "sub/.cargo/config.toml": '[alias]\nignored = "test"\n',
    }
    project = _project(files)
    assert project.alias("sub/x", "root") == Alias(("build",), ".cargo/config.toml")
    assert project.alias("sub", "sub") == Alias(("test",), "sub/.cargo/config")
    assert project.alias("sub", "ignored") is None
    assert project.alias("", "sub") is None


def test_an_alias_two_configs_define_is_not_settled() -> None:
    files = {".cargo/config.toml": '[alias]\nx = ["run"]\n', "a/.cargo/config.toml": '[alias]\nx = ["--bin", "b"]\n'}
    assert _project(files).alias("a", "x") == (
        "a/.cargo/config.toml and .cargo/config.toml both define the alias 'x', which cargo merges"
    )


def test_pins_take_the_legacy_toolchain_file_and_both_rust_versions() -> None:
    project = _project(WORKSPACE)
    assert project.pins() == [
        {"file": "rust-toolchain", "kind": "toolchain", "value": "1.82"},
        {"file": "Cargo.toml", "kind": "workspace rust-version", "value": "1.85"},
    ]
    files = {
        "Cargo.toml": _crate("a", 'rust-version = "1.80"\n'),
        "rust-toolchain.toml": '[toolchain]\nchannel = "stable"\n',
    }
    assert _project(files).pins() == [
        {"file": "rust-toolchain.toml", "kind": "toolchain", "value": "stable"},
        {"file": "Cargo.toml", "kind": "rust-version", "value": "1.80"},
    ]


def test_status_names_the_top_workspace_and_its_pins() -> None:
    assert _project(WORKSPACE).status() == {
        "root": "",
        "members": ["crates/app", "crates/worker", "lib"],
        "reason": None,
        "pins": _project(WORKSPACE).pins(),
    }
    assert _project({"README.md": ""}).status() is None


def test_a_path_dependency_taken_from_the_workspace_makes_a_member() -> None:
    files = {
        "Cargo.toml": '[workspace]\nmembers = ["app"]\n[workspace.dependencies]\ncore = { path = "libs/core" }\n',
        "app/Cargo.toml": _crate("app", "[dependencies]\ncore = { workspace = true }\n"),
        "libs/core/Cargo.toml": _crate("core"),
    }
    assert _project(files).workspace("app") == Workspace("", ("app", "libs/core"), ("app", "libs/core"))


def test_a_member_in_a_submodule_not_checked_out_is_not_settled() -> None:
    files = {"Cargo.toml": '[workspace]\nmembers = ["crates/*"]\n', "crates/a/Cargo.toml": _crate("a")}
    project = CargoProject(files, lambda rel: _read(rel, files[rel]), unseen=["crates/ext"])
    assert project.workspace("") == (
        "Cargo.toml lists the member crates/ext: the submodule crates/ext is not checked out"
    )
    assert project.unseen("crates/ext/src") == "the submodule crates/ext is not checked out"


def test_a_linked_target_folder_leaves_every_name_possible() -> None:
    files = {"Cargo.toml": _crate("app"), "src/main.rs": "", "src/bin": "../tools"}
    project = CargoProject(files, lambda rel: _read(rel, files[rel]), is_link=lambda rel: rel == "src/bin")
    package = project.package("")
    assert not isinstance(package, str)
    assert (package.sure_bins, package.possible_bins) == (frozenset(), None)


def test_a_linked_member_matches_the_members_glob() -> None:
    files = {"Cargo.toml": '[workspace]\nmembers = ["crates/*"]\n', "crates/linked": "", "crates/notes.md": ""}
    project = CargoProject(files, lambda rel: _read(rel, files[rel]), is_link=lambda rel: rel == "crates/linked")
    assert project.workspace("") == (
        "Cargo.toml lists the member crates/linked: crates/linked is a link, whose target the docs check does "
        "not follow"
    )
