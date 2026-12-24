"""``go.mod`` and ``go.work`` as ``go_modules`` reads them (go 1.27), and a
repository's module files put together from a working directory.
"""

from __future__ import annotations

import textwrap
from collections.abc import Mapping

import pytest

from stack_intel.definition_files import Unreadable
from stack_intel.go_modules import GoContext, GoFile, GoMod, GoProject, GoWork, go_file_from_bytes, is_go_file


def _read(rel: str, text: str) -> GoFile | Unreadable:
    return go_file_from_bytes(rel, textwrap.dedent(text).encode())


def _project(files: Mapping[str, str]) -> GoProject:
    return GoProject(files, lambda rel: _read(rel, files[rel]))


def test_go_mod_reads_single_lines_blocks_quotes_and_comments() -> None:
    found = _read(
        "go.mod",
        """\
        // The shop.
        module "example.com/shop" // quoted
        go 1.27
        toolchain go1.27.4

        require (
            golang.org/x/text v0.20.0 // indirect
        )
        tool example.com/shop/cmd/gen
        tool (
            golang.org/x/tools/cmd/stringer
            // a comment line inside the block
        )
        ignore ./third_party
        ignore (
            node_modules
        )
        replace example.com/old => ./old
        """,
    )
    assert found == GoMod(
        "example.com/shop",
        "1.27",
        "go1.27.4",
        ("example.com/shop/cmd/gen", "golang.org/x/tools/cmd/stringer"),
        ("./third_party", "node_modules"),
    )


def test_go_work_reads_use_go_and_toolchain() -> None:
    found = _read("go.work", "go 1.27.4\ntoolchain go1.27.4\n\nuse (\n\t.\n\t./sub/mod2 // second\n)\nuse ./tools\n")
    assert found == GoWork("1.27.4", "go1.27.4", (".", "./sub/mod2", "./tools"))


@pytest.mark.parametrize(
    ("rel", "text", "error"),
    [
        ("go.mod", "module a\nfrobnicate x\n", "line 2: unknown directive 'frobnicate'"),
        ("go.work", "go 1.27\nmodule a\n", "line 2: unknown directive 'module'"),
    ],
)
def test_an_unknown_directive_makes_the_file_unreadable(rel: str, text: str, error: str) -> None:
    assert _read(rel, text) == Unreadable(rel, error)


def test_a_file_that_is_not_utf8_is_unreadable() -> None:
    found = go_file_from_bytes("go.mod", b"module \xff\n")
    assert isinstance(found, Unreadable)
    assert found.error.startswith("not UTF-8")


@pytest.mark.parametrize(("rel", "expected"), [("go.mod", True), ("a/go.work", True), ("go.sum", False)])
def test_which_files_are_go_module_files(rel: str, expected: bool) -> None:
    assert is_go_file(rel) is expected


WORKSPACE = {
    "go.work": "go 1.27\nuse (\n\t.\n\t./plugins/extra\n)\n",
    "go.mod": "module example.com/shop\ngo 1.27\ntool example.com/shop/cmd/gen\n",
    "plugins/extra/go.mod": (
        "module example.com/extra\ngo 1.26\ntoolchain go1.27.1\ntool golang.org/x/tools/cmd/stringer\n"
    ),
    "services/api/go.mod": "module example.com/api\ngo 1.27\n",
}


def test_the_context_is_the_nearest_module_and_the_go_work_above_it() -> None:
    project = _project(WORKSPACE)
    assert project.context("cmd/server") == GoContext("", "go.work", ("", "plugins/extra"))
    assert project.context("plugins/extra/cmd") == GoContext("plugins/extra", "go.work", ("", "plugins/extra"))
    # go.work above a module it does not use: go refuses a relative path there.
    assert project.context("services/api") == GoContext(None, "go.work", ("", "plugins/extra"))
    assert _project({"svc/go.mod": "module a\n"}).context("") is None
    assert _project({"svc/go.mod": "module a\n"}).context("svc/x") == GoContext("svc", None, ())


@pytest.mark.parametrize(
    ("files", "reason"),
    [
        ({"go.work": "use ./ghost\n"}, "go.work uses ./ghost, which has no tracked go.mod, so go fails every command"),
        ({"go.work": "use ../outside\n"}, "go.work uses ../outside, outside the repository"),
        ({"go.mod": "module a\nbogus\n"}, "go.mod could not be read: line 2: unknown directive 'bogus'"),
    ],
)
def test_a_context_the_reader_cannot_settle_says_why(files: dict[str, str], reason: str) -> None:
    assert _project(files).context("") == reason


def test_tools_count_every_used_module_by_path_and_last_element() -> None:
    project = _project(WORKSPACE)
    context = project.context("")
    assert isinstance(context, GoContext)
    assert project.tools(context) == {
        "example.com/shop/cmd/gen": "go.mod",
        "gen": "go.mod",
        "golang.org/x/tools/cmd/stringer": "plugins/extra/go.mod",
        "stringer": "plugins/extra/go.mod",
    }


def test_status_lists_the_modules_the_root_workspace_and_the_go_and_toolchain_pins() -> None:
    assert _project(WORKSPACE).status() == {
        "modules": [
            {"directory": "", "module": "example.com/shop"},
            {"directory": "plugins/extra", "module": "example.com/extra"},
            {"directory": "services/api", "module": "example.com/api"},
        ],
        "workspace": "go.work",
        "pins": [
            {"file": "go.mod", "kind": "go", "value": "1.27"},
            {"file": "go.work", "kind": "go", "value": "1.27"},
            {"file": "plugins/extra/go.mod", "kind": "go", "value": "1.26"},
            {"file": "plugins/extra/go.mod", "kind": "toolchain", "value": "go1.27.1"},
            {"file": "services/api/go.mod", "kind": "go", "value": "1.27"},
        ],
    }
    assert _project({"Cargo.toml": ""}).status() is None
