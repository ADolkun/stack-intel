"""The generators of the ``routes``, ``commands``, ``settings`` and ``env`` region
kinds: what each writes, what it refuses to write because its inputs are not
complete, and that the bytes are stable and escaped."""

from __future__ import annotations

import textwrap
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import pytest
from fake_repo_files import repo_files_on_disk
from markdown_it import MarkdownIt

from stack_intel.doc_generate import Sources, cell, code_span, generate, prose
from stack_intel.doc_regions import Region, Unavailable
from stack_intel.doc_report import RouteRow
from stack_intel.doc_rules import FrontendPage


def region(kind: str, *args: str) -> Region:
    return Region(kind, args, 1, 2, "")


def put(root: Path, files: Mapping[str, str]) -> None:
    for rel, text in files.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(textwrap.dedent(text).lstrip("\n"))


def sources(
    root: Path, files: Mapping[str, str] | None = None, *, untracked: tuple[str, ...] = (), **kw: Any
) -> Sources:
    put(root, files or {})
    return Sources(root, repo_files_on_disk(root, untracked=untracked), ("", "src"), **kw)


def route(method: str, path: str, handler: str = "mod:handler") -> RouteRow:
    return RouteRow(method, path, "route", handler.split(":")[-1], "mod.py", 1, handler_id=handler)


def lines(text: str | Unavailable) -> list[str]:
    assert isinstance(text, str), text
    return [line for line in text.split("\n") if line]


def reason(text: str | Unavailable) -> str:
    assert isinstance(text, Unavailable), text
    return text.reason


# ── routes ───────────────────────────────────────────────────────────────


def test_routes_are_a_table_sorted_by_path_then_method_then_handler(tmp_path: Path) -> None:
    rows = (
        route("POST", "/b", "m:two"),
        route("GET", "/b", "m:two"),
        route("GET", "/b", "m:one"),
        route("GET", "/a/{id}", "m:read"),
        route("GET", "/b", "m:one"),
    )
    body = generate(region("routes"), sources(tmp_path, routes=rows))
    assert lines(body) == [
        "| Method | Path | Handler |",
        "| --- | --- | --- |",
        "| `GET` | `/a/{id}` | `m:read` |",
        "| `GET` | `/b` | `m:one` |",
        "| `GET` | `/b` | `m:two` |",
        "| `POST` | `/b` | `m:two` |",
    ]
    assert isinstance(body, str) and body.startswith("\n") and body.endswith("\n")


def test_the_prefix_keeps_the_routes_at_or_below_it(tmp_path: Path) -> None:
    rows = (route("GET", "/api/v1"), route("GET", "/api/v1/x"), route("GET", "/api/v10/x"), route("GET", "/other"))
    body = generate(region("routes", "prefix=/api/v1"), sources(tmp_path, routes=rows))
    assert [line.split("|")[2].strip() for line in lines(body)[2:]] == ["`/api/v1`", "`/api/v1/x`"]


def test_two_runs_on_one_input_give_the_same_bytes(tmp_path: Path) -> None:
    rows = tuple(route("GET", f"/p{n % 3}", f"m:h{n}") for n in range(9))
    one = sources(tmp_path, routes=rows)
    assert generate(region("routes"), one) == generate(region("routes"), sources(tmp_path, routes=rows[::-1]))


def test_a_route_without_a_handler_id_shows_its_handler_name(tmp_path: Path) -> None:
    row = RouteRow("GET", "/x", "route", "plain", "m.py", 1)
    assert lines(generate(region("routes"), sources(tmp_path, routes=(row,))))[-1] == "| `GET` | `/x` | `plain` |"


GAP = {"kind": "opaque_router_call", "file": "m.py", "line": 3}


@pytest.mark.parametrize(
    "gap",
    [
        GAP,
        {"kind": "unresolved_include", "file": "m.py", "line": 3, "prefix": None},
        {"kind": "unresolved_include", "file": "m.py", "line": 3, "prefix": "/api/v1/admin"},
        {"kind": "unresolved_include", "file": "m.py", "line": 3, "prefix": "/api"},
        {"kind": "asgi_mount", "file": "m.py", "line": 3, "prefix": None},
        {"kind": "asgi_mount", "file": "m.py", "line": 3, "prefix": "/"},
        {"kind": "unresolved_app", "file": None, "line": None},
    ],
    ids=["opaque", "include-no-prefix", "include-below", "include-above", "mount-no-path", "mount-root", "no-app"],
)
def test_a_gap_that_may_hide_a_route_under_the_prefix_makes_the_region_unavailable(tmp_path: Path, gap: dict) -> None:
    found = generate(
        region("routes", "prefix=/api/v1"), sources(tmp_path, routes=(route("GET", "/api/v1/x"),), route_gaps=(gap,))
    )
    assert "cannot see every route under /api/v1" in reason(found)


@pytest.mark.parametrize(
    "gap",
    [
        {"kind": "asgi_mount", "file": "m.py", "line": 3, "prefix": "/assets"},
        {"kind": "unresolved_include", "file": "m.py", "line": 3, "prefix": "/admin"},
        {"kind": "mount_shadows_route", "file": "m.py", "line": 3},
        {"kind": "conditional_router_mount", "file": "m.py", "line": 3},
    ],
    ids=["static-elsewhere", "include-elsewhere", "shadow", "unregistered-kind"],
)
def test_a_gap_elsewhere_or_one_that_leaves_every_route_listed_does_not_block(tmp_path: Path, gap: dict) -> None:
    found = generate(
        region("routes", "prefix=/api/v1"), sources(tmp_path, routes=(route("GET", "/api/v1/x"),), route_gaps=(gap,))
    )
    assert len(lines(found)) == 3


def test_a_region_without_a_prefix_is_blocked_by_any_gap_that_can_hide_a_route(tmp_path: Path) -> None:
    gap = {"kind": "asgi_mount", "file": "m.py", "line": 3, "prefix": "/assets"}
    found = generate(region("routes"), sources(tmp_path, routes=(route("GET", "/x"),), route_gaps=(gap,)))
    assert "in the table" in reason(found)


def test_the_reason_names_the_gaps_in_a_fixed_order_and_caps_them(tmp_path: Path) -> None:
    gaps = tuple({"kind": "opaque_router_call", "file": f"f{n}.py", "line": n} for n in (5, 4, 3, 2, 1))
    text = reason(generate(region("routes"), sources(tmp_path, routes=(route("GET", "/x"),), route_gaps=gaps)))
    assert (
        "opaque_router_call at f1.py:1, opaque_router_call at f2.py:2, opaque_router_call at f3.py:3 and 2 more" in text
    )


def test_routes_without_a_backend_or_without_any_route_are_unavailable(tmp_path: Path) -> None:
    assert "no [backend] table" in reason(generate(region("routes"), sources(tmp_path, backend_configured=False)))
    assert "no route is found under /api" in reason(generate(region("routes", "prefix=/api"), sources(tmp_path)))


def test_frontend_pages_are_a_table_of_path_and_file(tmp_path: Path) -> None:
    pages = (FrontendPage(("b",), "/b", "app/b/page.tsx"), FrontendPage(("a",), "/a", "app/a/page.tsx"))
    body = generate(region("routes", "side=frontend"), sources(tmp_path, pages=pages, pages_kind="next-app"))
    assert lines(body) == [
        "| Path | File |",
        "| --- | --- |",
        "| `/a` | `app/a/page.tsx` |",
        "| `/b` | `app/b/page.tsx` |",
    ]


@pytest.mark.parametrize(
    ("kw", "message"),
    [
        ({"pages_kind": None}, "no [frontend] table"),
        ({"pages_kind": "none"}, "kind is `none`"),
        ({"pages_kind": "react-router", "pages_available": False}, "could not be read"),
        ({"pages_kind": "next-app"}, "no page is found"),
    ],
)
def test_frontend_pages_that_are_not_known_are_unavailable(tmp_path: Path, kw: dict, message: str) -> None:
    assert message in reason(generate(region("routes", "side=frontend"), sources(tmp_path, **kw)))


# ── commands ─────────────────────────────────────────────────────────────


def test_make_commands_keep_definition_order_with_descriptions_and_leave_out_private_ones(tmp_path: Path) -> None:
    src = sources(
        tmp_path,
        {
            "Makefile": ".PHONY: test\ntest: ## Run   tests\n\tpytest\n_hidden:\n\t:\nlint:\n\truff\nbuild: ## Build <b> now\n"
        },
    )
    assert lines(generate(region("commands", "file=Makefile"), src)) == [
        "- `make test`: Run tests",
        "- `make lint`",
        "- `make build`: Build &lt;b> now",
    ]


def test_a_command_in_a_subdirectory_is_run_from_it(tmp_path: Path) -> None:
    src = sources(tmp_path, {"web/Makefile": "dev:\n\t:\n"})
    assert lines(generate(region("commands", "file=web/Makefile"), src)) == ["- `cd web && make dev`"]


@pytest.mark.parametrize(
    "text",
    ["include other.mk\nlint:\n", "%.o: %.c\nlint:\n", "$(eval X := 1)\nlint:\n"],
    ids=["include", "pattern", "eval"],
)
def test_a_makefile_that_can_define_targets_it_does_not_show_is_unavailable(tmp_path: Path, text: str) -> None:
    found = generate(region("commands", "file=Makefile"), sources(tmp_path, {"Makefile": text}))
    assert "so its targets may not all be listed" in reason(found)


def test_package_scripts_use_the_declared_package_manager(tmp_path: Path) -> None:
    files = {"package.json": '{"packageManager": "bun@1.4.5", "scripts": {"dev": "x", "build": "y"}}'}
    assert lines(generate(region("commands", "file=package.json"), sources(tmp_path, files))) == [
        "- `bun run dev`",
        "- `bun run build`",
    ]


def test_package_scripts_fall_back_to_the_one_lockfile_beside_the_manifest(tmp_path: Path) -> None:
    files = {"web/package.json": '{"scripts": {"dev": "x"}}', "web/pnpm-lock.yaml": "", "pnpm-lock.yaml": ""}
    assert lines(generate(region("commands", "file=web/package.json"), sources(tmp_path, files))) == [
        "- `cd web && pnpm run dev`"
    ]


@pytest.mark.parametrize(
    "extra",
    [{}, {"package-lock.json": "", "yarn.lock": ""}, {"deno.lock": ""}],
    ids=["no-lockfile", "two-lockfiles", "unknown-manager"],
)
def test_package_scripts_without_a_known_package_manager_are_unavailable(tmp_path: Path, extra: dict) -> None:
    files = {"package.json": '{"scripts": {"dev": "x"}}', **extra}
    assert "does not say which package manager" in reason(
        generate(region("commands", "file=package.json"), sources(tmp_path, files))
    )
    files = {"package.json": '{"packageManager": "deno@2", "scripts": {"dev": "x"}}'}
    assert "does not say which package manager" in reason(
        generate(region("commands", "file=package.json"), sources(tmp_path / "d", files))
    )


def test_mise_tasks_keep_file_order_with_descriptions_and_leave_out_hidden_ones(tmp_path: Path) -> None:
    files = {"mise.toml": '[tasks.b]\ndescription = "Bee"\n[tasks.a]\nrun = "x"\n[tasks.h]\nhide = true\n'}
    assert lines(generate(region("commands", "file=mise.toml"), sources(tmp_path, files))) == [
        "- `mise run b`: Bee",
        "- `mise run a`",
    ]


@pytest.mark.parametrize(
    ("files", "message"),
    [
        ({"mise.toml": '[tasks.a]\nrun = "x"\n[tasks.b]\nextends = "a"\n'}, "extends another task"),
        ({"mise.toml": '[tasks.a]\nrun = "x"\n[task_config]\nincludes = ["t.toml"]\n'}, "sets [task_config] includes"),
        ({"mise.toml": '[tasks.a]\nrun = "x"\n', "mise-tasks/build": "#!/bin/sh\n"}, "also holds file tasks"),
        ({"mise.toml": "["}, "could not be read"),
    ],
)
def test_a_mise_config_whose_tasks_are_not_all_in_it_is_unavailable(tmp_path: Path, files: dict, message: str) -> None:
    assert message in reason(generate(region("commands", "file=mise.toml"), sources(tmp_path, files)))


def test_a_file_that_is_missing_untracked_unsupported_or_empty_is_unavailable(tmp_path: Path) -> None:
    src = sources(tmp_path, {"Makefile": "x:\n", "notes.txt": "", "empty/Makefile": "_a:\n"}, untracked=("Makefile",))
    assert "is not a tracked file" in reason(generate(region("commands", "file=Makefile"), src))
    assert "is not a tracked file" in reason(generate(region("commands", "file=gone/Makefile"), src))
    assert "is not a Makefile, a package.json or a mise config" in reason(
        generate(region("commands", "file=notes.txt"), src)
    )
    assert "defines no public commands" in reason(generate(region("commands", "file=empty/Makefile"), src))


# ── settings ─────────────────────────────────────────────────────────────

SETTINGS = """
from typing import ClassVar
from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="APP_", env_file=".env")
    url: str = "sqlite:///x.db"
    debug: bool = False
    workers: int = 2 * 2
    token: str
    mode: "Literal['a', 'b']" = Field("a", description="Mode")
    renamed: int = Field(default=3, alias="Custom_Name")
    made: list[int] = Field(default_factory=list)
    needed: int = Field(...)
    _private: int = 1
    kind: ClassVar[str] = "x"
"""


def settings(tmp_path: Path, source: str, spec: str = "app.config:Settings", **files: str) -> str | Unavailable:
    src = sources(tmp_path, {"app/__init__.py": "", "app/config.py": source, **files})
    return generate(region("settings", f"class={spec}"), src)


def test_a_settings_class_is_a_table_of_variable_type_and_default_in_field_order(tmp_path: Path) -> None:
    assert lines(settings(tmp_path, SETTINGS)) == [
        "| Variable | Type | Default |",
        "| --- | --- | --- |",
        '| `APP_URL` | `str` | `"sqlite:///x.db"` |',
        "| `APP_DEBUG` | `bool` | `False` |",
        "| `APP_WORKERS` | `int` | (computed) |",
        "| `APP_TOKEN` | `str` | (required) |",
        "| `APP_MODE` | `\"Literal['a', 'b']\"` | `\"a\"` |",
        "| `CUSTOM_NAME` | `int` | `3` |",
        "| `APP_MADE` | `list[int]` | (computed) |",
        "| `APP_NEEDED` | `int` | (required) |",
    ]


def test_case_sensitive_settings_keep_the_letter_case(tmp_path: Path) -> None:
    source = SETTINGS.replace('env_prefix="APP_"', 'env_prefix="app_", case_sensitive=True')
    assert lines(settings(tmp_path, source))[2].startswith("| `app_url` |")


def test_a_base_class_in_the_same_or_another_tracked_module_gives_its_fields_first(tmp_path: Path) -> None:
    base = """
    from pydantic_settings import BaseSettings, SettingsConfigDict
    class Common(BaseSettings):
        model_config = SettingsConfigDict(env_prefix="X_")
        shared: int = 1
    """
    source = """
    from pydantic_settings import BaseSettings
    from .base import Common
    class Mixin(Common):
        extra: int = 2
    class Settings(Mixin):
        own: str = "s"
        shared: int = 9
    """
    found = settings(tmp_path, source, **{"app/base.py": base})
    assert [line.split("|")[1].strip() for line in lines(found)[2:]] == ["`X_SHARED`", "`X_EXTRA`", "`X_OWN`"]
    assert lines(found)[2].endswith("`9` |")


@pytest.mark.parametrize(
    ("source", "message"),
    [
        ("@dataclass\nclass Settings(BaseSettings):\n    a: int = 1\n", "decorator or class keyword"),
        ("class Settings(BaseSettings, metaclass=M):\n    a: int = 1\n", "decorator or class keyword"),
        (
            "class Settings(BaseSettings):\n    class Config:\n        env_prefix = 'A_'\n    a: int = 1\n",
            "inner Config",
        ),
        ("class Settings(BaseSettings):\n    model_config = make()\n    a: int = 1\n", "model_config of Settings"),
        (
            "class Settings(BaseSettings):\n    model_config = SettingsConfigDict(env_prefix=P)\n    a: int = 1\n",
            "env_prefix",
        ),
        ("class Settings(BaseSettings):\n    model_config = dict(**x)\n    a: int = 1\n", "model_config of Settings"),
        ("class Settings(BaseSettings):\n    a: int = Field(alias=NAME)\n", "alias that is not a string literal"),
        (
            "class Settings(BaseSettings):\n    a: int = Field(validation_alias=AliasChoices('a', 'b'))\n",
            "validation_alias",
        ),
        ("class Settings(BaseSettings):\n    a: Annotated[int, Field(alias='A')] = 1\n", "inside Annotated"),
        ("class Settings(BaseSettings):\n    if X:\n        a: int = 1\n", "under a condition"),
        ("class Settings(BaseSettings):\n    a: int = 1\nSettings.b = 2\n", "outside its body"),
        ("class Settings(BaseSettings):\n    a: int = 1\nSettings = other()\n", "not bound exactly once"),
        ("class Settings(Unknown):\n    a: int = 1\n", "Unknown is not bound exactly once"),
        ("class Settings(BaseSettings):\n    pass\n", "has no fields"),
        ("class Other(BaseSettings):\n    a: int = 1\n", "not bound exactly once"),
        ("class Settings(BaseSettings:\n", "could not be read as Python"),
    ],
    ids=[
        "decorator",
        "metaclass",
        "inner-config",
        "call-config",
        "prefix-name",
        "spread-config",
        "alias-name",
        "alias-choices",
        "annotated-alias",
        "conditional",
        "attribute-assigned",
        "rebound",
        "unknown-base",
        "no-fields",
        "other-class",
        "syntax",
    ],
)
def test_a_class_the_reader_cannot_fully_see_is_unavailable(tmp_path: Path, source: str, message: str) -> None:
    header = "from pydantic_settings import BaseSettings, SettingsConfigDict\n"
    assert message in reason(settings(tmp_path, header + source))


def test_a_module_that_is_missing_or_ambiguous_is_unavailable(tmp_path: Path) -> None:
    assert "is not a tracked Python file" in reason(settings(tmp_path, SETTINGS, "app.nope:Settings"))
    found = settings(tmp_path, SETTINGS, "app.config:Settings", **{"src/app/config.py": SETTINGS})
    assert "is app/config.py and src/app/config.py" in reason(found)


# ── env ──────────────────────────────────────────────────────────────────

PY_READS = """
import os
LEVEL = os.environ.get("LOG_LEVEL", "info")
KEY = os.environ["API_KEY"]
HOME = os.getenv("HOME_DIR")
if "FLAG" in os.environ:
    pass
os.environ["WRITTEN"] = "1"
"""
TS_READS = """
const url = process.env.API_URL; // process.env.IN_COMMENT
const key = process.env["API_KEY"] + `${import.meta.env.VITE_X}` + "process.env.IN_STRING";
process.env.WRITTEN = "1";
"""


def env(tmp_path: Path, files: dict[str, str], *args: str) -> str | Unavailable:
    return generate(region("env", *args), sources(tmp_path, files))


def test_env_lists_literal_reads_by_name_with_the_files_that_read_them(tmp_path: Path) -> None:
    found = env(tmp_path, {"a/x.py": PY_READS, "web/y.ts": TS_READS, "b/z.py": 'import os\nos.getenv("LOG_LEVEL")\n'})
    assert lines(found) == [
        "| Variable | Read in |",
        "| --- | --- |",
        "| `API_KEY` | `a/x.py`, `web/y.ts` |",
        "| `API_URL` | `web/y.ts` |",
        "| `FLAG` | `a/x.py` |",
        "| `HOME_DIR` | `a/x.py` |",
        "| `LOG_LEVEL` | `a/x.py`, `b/z.py` |",
        "| `VITE_X` | `web/y.ts` |",
    ]


def test_the_files_a_variable_is_read_in_do_not_change_when_a_line_is_inserted_above_a_read(tmp_path: Path) -> None:
    before = env(tmp_path, {"a.py": PY_READS})
    after = env(tmp_path, {"a.py": "# a new comment\n\n" + PY_READS})
    assert before == after


def test_under_limits_the_files_read(tmp_path: Path) -> None:
    files = {
        "a/x.py": PY_READS,
        "b/y.py": 'import os\nos.getenv("OTHER")\n',
        "ab/z.py": 'import os\nos.getenv("NEAR")\n',
    }
    found = env(tmp_path, files, "under=b")
    assert lines(found)[2:] == ["| `OTHER` | `b/y.py` |"]


@pytest.mark.parametrize(
    ("name", "text", "why"),
    [
        ("a.py", "import os\nos.getenv(key)\n", "a.py:2 reads a name that is not a string literal"),
        ("a.py", "import os\nos.environ[key]\n", "reads a name that is not a string literal"),
        ("a.py", "import os\nx = os.environ.get(key)\n", "reads a name that is not a string literal"),
        ("a.py", "import os\nx = dict(os.environ)\n", "a.py:2 uses the whole environment"),
        ("a.py", "import os\nfor k in os.environ: pass\n", "uses the whole environment"),
        ("a.py", "import os\nx = os.environ.copy()\n", "uses the whole environment"),
        ("a.py", "from os import environ\nx = environ.items()\n", "uses the whole environment"),
        ("a.py", "import os\nf = os.getenv\n", "uses the whole environment"),
        ("a.py", "import os\nos.getenv(\n", "could not be parsed as Python"),
        ("a.ts", "const k = process.env[key];\n", "a.ts:1 reads a name that is not a string literal"),
        ("a.ts", "const { A } = process.env;\n", "a.ts:1 uses the whole environment"),
        ("a.ts", "run({ ...process.env });\n", "uses the whole environment"),
        ("a.ts", "const e = Bun.env;\n", "uses the whole environment"),
    ],
)
def test_a_read_the_scan_cannot_name_makes_the_table_unavailable(
    tmp_path: Path, name: str, text: str, why: str
) -> None:
    files = {name: text, "ok.py": 'import os\nos.getenv("OK")\n'}
    found = reason(env(tmp_path, files))
    assert why in found and "narrow the region with under=" in found


def test_a_file_that_never_reads_the_environment_is_never_parsed(tmp_path: Path) -> None:
    assert lines(env(tmp_path, {"broken.py": "def (:\n", "ok.py": 'import os\nos.getenv("OK")\n'}))[2:] == [
        "| `OK` | `ok.py` |"
    ]


def test_writes_and_a_shadowed_os_read_nothing(tmp_path: Path) -> None:
    files = {
        "a.py": 'import os\nos.environ["A"] = "1"\nos.environ.setdefault("B", "2")\nos.environ.pop("C", None)\ndel os.environ["D"]\n',
        "b.py": 'import json as os\nos.environ["E"]\n',
        "c.py": 'import os\nimport os.path as p\np.environ["F"]\nos.getenv("G")\n',
    }
    assert lines(env(tmp_path, files))[2:] == ["| `G` | `c.py` |"]


def test_untracked_code_is_not_read(tmp_path: Path) -> None:
    src = sources(
        tmp_path, {"a.py": 'import os\nos.getenv("A")\n', "b.py": "import os\nos.getenv(x)\n"}, untracked=("b.py",)
    )
    assert lines(generate(region("env"), src))[2:] == ["| `A` | `a.py` |"]


def test_no_reads_at_all_is_unavailable_not_an_empty_table(tmp_path: Path) -> None:
    assert "no environment variable is read through a literal" in reason(env(tmp_path, {"a.py": "x = 1\n"}))


# ── escaping ─────────────────────────────────────────────────────────────

NASTY = ["a|b", "a`b", "``", "`lead", "trail`", "a\nb\r\nc", "  spaced   out  ", "x | `y` | z", "a\\|b"]


@pytest.mark.parametrize("text", NASTY)
def test_a_table_cell_holds_its_text_as_one_code_span_whatever_it_contains(text: str) -> None:
    html = MarkdownIt("commonmark").enable("table").render(f"| H | I |\n| --- | --- |\n| {cell(text)} | x |\n")
    assert html.count("<td>") == 2, html
    inner = html.split("<td>")[1].split("</td>")[0]
    assert inner.startswith("<code>") and inner.endswith("</code>") and inner.count("<code>") == 1, inner
    shown = (
        inner.removeprefix("<code>")
        .removesuffix("</code>")
        .replace("&amp;", "&")
        .replace("&lt;", "<")
        .replace("&gt;", ">")
    )
    assert shown == " ".join(text.split())


def test_a_blank_cell_is_empty_and_a_description_cannot_open_a_tag_or_comment() -> None:
    assert cell("  ") == ""
    assert "<" not in prose("see <!-- x and <b>")
    assert code_span("a`b") == "``a`b``"


def test_a_routes_row_with_a_pipe_and_backticks_keeps_three_cells(tmp_path: Path) -> None:
    rows = (route("GET", "/a|b/`x`", "m:h|`1`"),)
    html = (
        MarkdownIt("commonmark").enable("table").render(str(generate(region("routes"), sources(tmp_path, routes=rows))))
    )
    assert html.count("<td>") == 3


def test_template_text_is_not_code_but_an_expression_in_it_is(tmp_path: Path) -> None:
    text = "const a = `process.env.IN_TEMPLATE it's ${process.env.REAL} and process.env.AFTER`;\nconst b = process.env.NEXT;\n"
    assert lines(env(tmp_path, {"a.ts": text}))[2:] == ["| `NEXT` | `a.ts` |", "| `REAL` | `a.ts` |"]


def test_a_regex_literal_with_quotes_and_jsx_text_with_an_apostrophe_do_not_hide_a_read(tmp_path: Path) -> None:
    text = "const re = /['\"]/g;\nconst t = <p>Don't {process.env.SHOWN}</p>;\nconst u = <i>a</i> {process.env.AFTER_CLOSE} <b>c</b>;\n"
    assert [line.split("|")[1].strip() for line in lines(env(tmp_path, {"a.tsx": text}))[2:]] == [
        "`AFTER_CLOSE`",
        "`SHOWN`",
    ]


def test_the_leftmost_base_wins_where_bases_share_a_field_and_a_config_key(tmp_path: Path) -> None:
    source = """
    from pydantic_settings import BaseSettings, SettingsConfigDict
    class A(BaseSettings):
        model_config = SettingsConfigDict(env_prefix="A_")
        shared: int = 1
        only_a: int = 1
    class B(BaseSettings):
        model_config = SettingsConfigDict(env_prefix="B_")
        shared: int = 2
        only_b: int = 2
    class Settings(A, B):
        own: int = 3
    """
    found = settings(tmp_path, source)
    rows = [line.split("|")[1:4] for line in lines(found)[2:]]
    assert [(r[0].strip(), r[2].strip()) for r in rows] == [
        ("`A_SHARED`", "`1`"),
        ("`A_ONLY_B`", "`2`"),
        ("`A_ONLY_A`", "`1`"),
        ("`A_OWN`", "`3`"),
    ]
