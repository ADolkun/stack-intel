"""The generators of the ``routes``, ``commands``, ``settings`` and ``env`` region
kinds: what each writes, what it refuses to write because its inputs are not
complete, and that the bytes are stable and escaped.
"""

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
from stack_intel.problems import Problem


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
    return RouteRow(method, path, "route", handler.rsplit(":", maxsplit=1)[-1], "mod.py", 1, handler_id=handler)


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
    assert isinstance(body, str)
    assert body.startswith("\n")
    assert body.endswith("\n")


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
    [{}, {"deno.lock": ""}],
    ids=["no-lockfile", "unknown-manager"],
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


def test_just_recipes_keep_file_order_with_descriptions_and_leave_out_private_ones(tmp_path: Path) -> None:
    files = {
        "tools/justfile": textwrap.dedent(
            """\
            # Build it
            build:
                echo
            [doc('Run the tests')]
            test *args:
                echo
            _helper:
            [private]
            hidden:
            lint:
            """
        )
    }
    assert lines(generate(region("commands", "file=tools/justfile"), sources(tmp_path, files))) == [
        "- `cd tools && just build`: Build it",
        "- `cd tools && just test`: Run the tests",
        "- `cd tools && just lint`",
    ]


@pytest.mark.parametrize(
    ("files", "message"),
    [
        ({"justfile": "import 'x.just'\na:\n", "x.just": "b:\n"}, "imports files or declares modules"),
        ({"justfile": "mod x\na:\n", "x.just": "b:\n"}, "imports files or declares modules"),
        ({"justfile": "set fallback\na:\n"}, "sets fallback"),
        ({"justfile": "[doc(x)]\na:\n"}, "not a plain string"),
    ],
)
def test_a_justfile_whose_recipes_are_not_all_known_is_unavailable(tmp_path: Path, files: dict, message: str) -> None:
    assert message in reason(generate(region("commands", "file=justfile"), sources(tmp_path, files)))


def test_taskfile_tasks_keep_file_order_with_descriptions_and_leave_out_internal_ones(tmp_path: Path) -> None:
    files = {
        "Taskfile.yml": "version: '3'\ntasks:\n  build:\n    desc: Build it\n    cmds: [x]\n"
        "  hidden:\n    internal: true\n  lint: x\n"
    }
    assert lines(generate(region("commands", "file=Taskfile.yml"), sources(tmp_path, files))) == [
        "- `task build`: Build it",
        "- `task lint`",
    ]


@pytest.mark.parametrize(
    ("files", "message"),
    [
        ({"Taskfile.yml": "version: 3\nincludes:\n  a: a.yml\n", "a.yml": "version: 3\n"}, "includes other"),
        ({"Taskfile.yml": "version: 3\n", "Taskfile.override.yml": "version: 3\n"}, "overrides"),
        ({"Taskfile.yml": "version: 2\n"}, "version"),
    ],
)
def test_a_taskfile_whose_tasks_are_not_all_known_is_unavailable(tmp_path: Path, files: dict, message: str) -> None:
    assert message in reason(generate(region("commands", "file=Taskfile.yml"), sources(tmp_path, files)))


def test_a_file_that_is_missing_untracked_unsupported_or_empty_is_unavailable(tmp_path: Path) -> None:
    src = sources(tmp_path, {"Makefile": "x:\n", "notes.txt": "", "empty/Makefile": "_a:\n"}, untracked=("Makefile",))
    assert "is not a tracked file" in reason(generate(region("commands", "file=Makefile"), src))
    assert "is not a tracked file" in reason(generate(region("commands", "file=gone/Makefile"), src))
    assert "is not a Makefile, a package.json, a mise config, a justfile or a Taskfile" in reason(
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
        ("class Settings(BaseSettings):\n    a: int = Field(alias=NAME)\n", "alias= that is not a string"),
        (
            "class Settings(BaseSettings):\n    a: int = Field(validation_alias=AliasChoices('a', P))\n",
            "validation_alias= that is not a string or an AliasChoices of strings",
        ),
        (
            "class Settings(BaseSettings):\n    a: int = Field(validation_alias=AliasPath('a', 0))\n",
            "validation_alias=",
        ),
        ("class Settings(BaseSettings):\n    a: int = Field(alias=AliasChoices('a', 'b'))\n", "alias="),
        ("class Settings(BaseSettings):\n    a: int = Field(env='A')\n", "sets env="),
        ("class Settings(BaseSettings):\n    a: Annotated[int, Field(alias='A')] = 1\n", "inside Annotated"),
        ("class Settings(BaseSettings):\n    if X:\n        a: int = 1\n", "under a condition"),
        ("class Settings(BaseSettings):\n    a: int = 1\nSettings.b = 2\n", "outside its body"),
        ("class Settings(BaseSettings):\n    a: int = 1\nSettings = other()\n", "not bound exactly once"),
        ("class Settings(Unknown):\n    a: int = 1\n", "the base class Unknown"),
        ("class Settings(BaseSettings):\n    pass\n", "has no fields"),
        ("class Other(BaseSettings):\n    a: int = 1\n", "not bound exactly once"),
        ("class Settings(BaseSettings:\n", "could not be parsed as Python"),
    ],
    ids=[
        "decorator",
        "metaclass",
        "inner-config",
        "call-config",
        "prefix-name",
        "spread-config",
        "alias-name",
        "alias-choices-not-literal",
        "alias-path",
        "alias-choices-as-alias",
        "env-keyword",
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
        ("a.py", "import os\nf = os.getenv\n", "uses getenv as a value"),
        ("a.py", "import os\nos.getenv(\n", "could not be parsed as Python"),
        ("a.ts", "const k = process.env[key];\n", "a.ts:1 reads a name that is not a string literal"),
        ("a.ts", "run({ ...process.env });\n", "uses the whole environment"),
        ("a.ts", "const e = Bun.env;\n", "uses the whole environment"),
    ],
)
def test_a_read_the_scan_cannot_name_makes_the_table_unavailable(
    tmp_path: Path, name: str, text: str, why: str
) -> None:
    files = {name: text, "ok.py": 'import os\nos.getenv("OK")\n'}
    found = reason(env(tmp_path, files))
    assert why in found
    assert "narrow the region with under=" in found


def test_a_file_that_never_reads_the_environment_is_never_parsed(tmp_path: Path) -> None:
    assert lines(env(tmp_path, {"broken.py": "def (:\n", "ok.py": 'import os\nos.getenv("OK")\n'}))[2:] == [
        "| `OK` | `ok.py` |"
    ]


def test_writes_read_nothing_and_a_shadowed_os_is_not_the_environment(tmp_path: Path) -> None:
    files = {
        "a.py": 'import os\nos.environ["A"] = "1"\nos.environ.setdefault("B", "2")\nos.environ.pop("C", None)\ndel os.environ["D"]\n',
        "b.py": 'import json as os\nos.environ["E"]\n',
        "c.py": 'import os\nimport os.path as p\np.environ["F"]\nos.getenv("G")\n',
    }
    assert lines(env(tmp_path, files))[2:] == [
        "| `B` | `a.py` |",
        "| `C` | `a.py` |",
        "| `G` | `c.py` |",
    ]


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


# ── settings: names ──────────────────────────────────────────────────────


def table_cells(found: str | Unavailable) -> list[list[str]]:
    html = MarkdownIt("commonmark").enable("table").render("\n".join(lines(found)) + "\n")
    cells = [part.split("</td>")[0] for part in html.split("<td>")[1:]]
    return [cells[i : i + 3] for i in range(0, len(cells), 3)]


def test_a_default_that_starts_with_a_parenthesis_is_one_escaped_cell(tmp_path: Path) -> None:
    source = 'class Settings(BaseSettings):\n    a: tuple[str, ...] = ("a|b",)\n    b: tuple[int, int] = (1, 2)\n    c: str = "(required)"\n'
    found = settings(tmp_path, "from pydantic_settings import BaseSettings\n" + source)
    rows = table_cells(found)
    assert [row[0] for row in rows] == ["<code>A</code>", "<code>B</code>", "<code>C</code>"]
    assert rows[0][2] == "<code>(&quot;a|b&quot;,)</code>" or rows[0][2] == '<code>("a|b",)</code>'
    assert rows[1][2] == "<code>(1, 2)</code>"
    assert rows[2][2] == '<code>"(required)"</code>' or rows[2][2] == "<code>&quot;(required)&quot;</code>"


def test_a_required_and_a_computed_default_are_the_markers_and_nothing_else_is(tmp_path: Path) -> None:
    source = "class Settings(BaseSettings):\n    a: int\n    b: int = Field(default_factory=make)\n    c: int = 1 + 1\n"
    found = settings(tmp_path, "from pydantic_settings import BaseSettings\nfrom pydantic import Field\n" + source)
    assert [row[2] for row in table_cells(found)] == ["(required)", "(computed)", "(computed)"]


NAMES = """
from pydantic import AliasChoices, Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="P_")
    plain: int = 0
    both: int = Field(0, alias="AL", validation_alias="VA")
    choices: int = Field(0, validation_alias=AliasChoices("B1", "b2"))
    aliased: int = Field(0, alias="Cc")
"""


def test_a_validation_alias_wins_over_an_alias_and_neither_takes_the_prefix(tmp_path: Path) -> None:
    variables = [line.split("|")[1].strip() for line in lines(settings(tmp_path, NAMES))[2:]]
    assert variables == ["`P_PLAIN`", "`VA`", "`B1`", "`B2`", "`CC`"]


def test_a_case_sensitive_class_keeps_the_case_of_aliases_and_prefixed_names(tmp_path: Path) -> None:
    source = NAMES.replace('env_prefix="P_"', 'env_prefix="P_", case_sensitive=True')
    variables = [line.split("|")[1].strip() for line in lines(settings(tmp_path, source))[2:]]
    assert variables == ["`P_plain`", "`VA`", "`B1`", "`b2`", "`Cc`"]


@pytest.mark.parametrize(
    ("config", "key"),
    [
        ('env_nested_delimiter="__"', "env_nested_delimiter"),
        ("env_nested_max_split=1", "env_nested_max_split"),
        ('env_prefix_target="all"', "env_prefix_target"),
        ("populate_by_name=True", "populate_by_name"),
        ("validate_by_name=True", "validate_by_name"),
        ("alias_generator=str.upper", "alias_generator"),
    ],
)
def test_a_config_key_that_adds_or_renames_variables_makes_the_class_unavailable(
    tmp_path: Path, config: str, key: str
) -> None:
    source = f"from pydantic_settings import BaseSettings, SettingsConfigDict\nclass Settings(BaseSettings):\n    model_config = SettingsConfigDict({config})\n    a: int = 1\n"
    assert f"sets {key} in its model_config" in reason(settings(tmp_path, source))


def test_a_config_key_of_a_base_class_makes_the_subclass_unavailable(tmp_path: Path) -> None:
    base = "from pydantic_settings import BaseSettings, SettingsConfigDict\nclass Base(BaseSettings):\n    model_config = SettingsConfigDict(env_nested_delimiter='__')\n"
    source = "from .base import Base\nclass Settings(Base):\n    a: int = 1\n"
    assert "env_nested_delimiter" in reason(settings(tmp_path, source, **{"app/base.py": base}))


def test_a_field_whose_type_is_a_nested_model_is_one_variable_without_a_delimiter(tmp_path: Path) -> None:
    source = (
        "from pydantic import BaseModel\nfrom pydantic_settings import BaseSettings\n"
        "class Db(BaseModel):\n    url: str = 'x'\n"
        "class Settings(BaseSettings):\n    db: Db = Db()\n"
    )
    assert lines(settings(tmp_path, source))[2:] == ["| `DB` | `Db` | (computed) |"]


def test_a_class_that_customises_its_sources_is_unavailable(tmp_path: Path) -> None:
    source = (
        "from pydantic_settings import BaseSettings\nclass Settings(BaseSettings):\n    a: int = 1\n"
        "    @classmethod\n    def settings_customise_sources(cls, *args):\n        return args\n"
    )
    assert "settings_customise_sources" in reason(settings(tmp_path, source))


def test_a_pydantic_v1_settings_class_is_unavailable(tmp_path: Path) -> None:
    source = "from pydantic import BaseSettings\nclass Settings(BaseSettings):\n    a: int = 1\n    class Config:\n        env_prefix = 'X_'\n"
    assert "pydantic v1 settings are not read" in reason(settings(tmp_path, source))


# ── Input that is not UTF-8 never reaches the text ───────────────────────


@pytest.mark.parametrize(
    ("kind_args", "files"),
    [
        ("file=Makefile", {"Makefile": b"lint: ## Caf\xe9\n\truff\n"}),
        ("file=package.json", {"package.json": b'{"packageManager": "npm@10", "scripts": {"caf\xe9": "x"}}'}),
        ("file=mise.toml", {"mise.toml": b'[tasks.a]\ndescription = "Caf\xe9"\n'}),
    ],
    ids=["makefile", "package", "mise"],
)
def test_a_command_file_that_is_not_utf8_makes_the_commands_unavailable(
    tmp_path: Path, kind_args: str, files: dict[str, bytes]
) -> None:
    for rel, data in files.items():
        (tmp_path / rel).write_bytes(data)
    src = Sources(tmp_path, repo_files_on_disk(tmp_path), ("", "src"))
    found = generate(region("commands", kind_args), src)
    assert reason(found) == f"{kind_args.removeprefix('file=')} is not UTF-8"


def test_a_settings_module_that_is_not_utf8_is_unavailable(tmp_path: Path) -> None:
    (tmp_path / "app").mkdir()
    (tmp_path / "app/__init__.py").write_text("")
    (tmp_path / "app/config.py").write_bytes(
        b"from pydantic_settings import BaseSettings\nclass Settings(BaseSettings):\n    a: str = 'Caf\xe9'\n"
    )
    src = Sources(tmp_path, repo_files_on_disk(tmp_path), ("", "src"))
    assert "is not UTF-8" in reason(generate(region("settings", "class=app.config:Settings"), src))


def test_an_env_file_that_is_not_utf8_makes_the_table_unavailable(tmp_path: Path) -> None:
    (tmp_path / "a.ts").write_bytes(b"const a = process.env.A; // caf\xe9\n")
    src = Sources(tmp_path, repo_files_on_disk(tmp_path), ("", "src"))
    assert "a.ts:1 is not UTF-8" in reason(generate(region("env"), src))


def test_a_name_that_is_a_lone_surrogate_in_the_code_never_becomes_text(tmp_path: Path) -> None:
    files = {"package.json": '{"packageManager": "npm@10", "scripts": {"a\\ud800": "x"}}'}
    found = generate(region("commands", "file=package.json"), sources(tmp_path, files))
    assert "cannot be written as UTF-8" in reason(found)
    found = env(tmp_path / "e", {"a.py": 'import os\nos.getenv("\\ud800")\n'})
    assert "cannot be written as UTF-8" in reason(found)


# ── Commands: directories and package managers ───────────────────────────


def test_a_directory_with_a_space_is_quoted_in_the_cd(tmp_path: Path) -> None:
    src = sources(tmp_path, {"my web/Makefile": "dev:\n\t:\n", "it's/Makefile": "dev:\n\t:\n"})
    assert lines(generate(region("commands", "file=my web/Makefile"), src)) == ["- `cd 'my web' && make dev`"]
    assert lines(generate(region("commands", "file=it's/Makefile"), src)) == ["- `cd 'it'\"'\"'s' && make dev`"]


def test_a_workspace_package_takes_its_manager_from_the_nearest_ancestor_that_names_one(tmp_path: Path) -> None:
    files = {
        "package.json": '{"packageManager": "bun@1.4.5", "workspaces": ["apps/*"]}',
        "apps/web/package.json": '{"scripts": {"dev": "x"}}',
        "apps/web/pnpm-lock.yaml": "",
        "apps/api/package.json": '{"scripts": {"start": "x"}}',
        "apps/api/src/package.json": '{"scripts": {"inner": "x"}}',
        "pnpm-lock.yaml": "",
    }
    src = sources(tmp_path, files)
    assert lines(generate(region("commands", "file=apps/web/package.json"), src)) == ["- `cd apps/web && pnpm run dev`"]
    assert lines(generate(region("commands", "file=apps/api/package.json"), src)) == [
        "- `cd apps/api && bun run start`"
    ]
    assert lines(generate(region("commands", "file=apps/api/src/package.json"), src)) == [
        "- `cd apps/api/src && bun run inner`"
    ]


def test_a_workspace_package_takes_the_one_lockfile_of_the_nearest_ancestor_that_has_one(tmp_path: Path) -> None:
    files = {"package.json": "{}", "yarn.lock": "", "web/package.json": '{"scripts": {"dev": "x"}}'}
    assert lines(generate(region("commands", "file=web/package.json"), sources(tmp_path, files))) == [
        "- `cd web && yarn run dev`"
    ]


def test_two_lockfiles_at_one_level_make_the_commands_unavailable(tmp_path: Path) -> None:
    files = {
        "package.json": '{"scripts": {"dev": "x"}}',
        "package-lock.json": "",
        "yarn.lock": "",
    }
    found = reason(generate(region("commands", "file=package.json"), sources(tmp_path, files)))
    assert "holds lockfiles of npm and yarn" in found
    files = {
        "package.json": "{}",
        "package-lock.json": "",
        "yarn.lock": "",
        "web/package.json": '{"scripts": {"d": "x"}}',
    }
    found = reason(generate(region("commands", "file=web/package.json"), sources(tmp_path / "w", files)))
    assert "the repository root holds lockfiles of npm and yarn" in found


def test_an_unreadable_ancestor_manifest_makes_the_commands_unavailable(tmp_path: Path) -> None:
    files = {"package.json": "{", "web/package.json": '{"scripts": {"dev": "x"}}'}
    assert "package.json" in reason(generate(region("commands", "file=web/package.json"), sources(tmp_path, files)))


def test_a_description_with_a_character_reference_renders_as_written() -> None:
    assert prose("Fish &amp; chips &#38; &copy; AT&T &x") == "Fish &amp;amp; chips &amp;#38; &amp;copy; AT&T &x"
    html = MarkdownIt("commonmark").render(f"- {prose('Fish &amp; chips')}\n")
    assert "Fish &amp;amp; chips" in html


# ── Frontend pages that are not all listed ───────────────────────────────


def page_problem(kind: str = "read_failed", file: str = "web/App.tsx", line: int | None = None) -> Problem:
    from stack_intel.problems import diagnostic

    return diagnostic(kind, stage="frontend routes", step="read file", file=file, line=line, message="m")


def test_a_page_problem_makes_the_frontend_table_unavailable_and_names_at_most_three(tmp_path: Path) -> None:
    pages = (FrontendPage(("a",), "/a", "app/a/page.tsx"),)
    problems = tuple(page_problem(file=f"web/{n}.tsx", line=n) for n in range(1, 6))
    found = generate(
        region("routes", "side=frontend"),
        sources(tmp_path, pages=pages, pages_kind="react-router", page_problems=problems),
    )
    text = reason(found)
    assert "read_failed at web/1.tsx:1, read_failed at web/2.tsx:2, read_failed at web/3.tsx:3 and 2 more" in text
    assert "web/4.tsx" not in text


def test_a_route_the_reader_skipped_makes_the_frontend_table_unavailable(tmp_path: Path) -> None:
    pages = (FrontendPage(("a",), "/a", "app/a/page.tsx"),)
    skipped = ("web/App.tsx:7 a <Route> whose path is not a string literal",)
    found = generate(
        region("routes", "side=frontend"),
        sources(tmp_path, pages=pages, pages_kind="react-router", page_skipped=skipped),
    )
    assert "web/App.tsx:7 a <Route> whose path is not a string literal" in reason(found)


def test_a_problem_that_names_no_page_still_blocks_a_prefixed_frontend_table(tmp_path: Path) -> None:
    pages = (FrontendPage(("a",), "/a", "app/a/page.tsx"),)
    found = generate(
        region("routes", "side=frontend", "prefix=/a"),
        sources(tmp_path, pages=pages, pages_kind="next-app", page_problems=(page_problem("parse_failed"),)),
    )
    assert "parse_failed at web/App.tsx" in reason(found)


# ── An analysis that raised ──────────────────────────────────────────────


def test_a_route_analysis_that_raised_is_a_failure_not_an_incomplete_input(tmp_path: Path) -> None:
    found = generate(region("routes"), sources(tmp_path, routes_error="bad root"))
    assert isinstance(found, Unavailable)
    assert found.failed
    assert "the route analysis failed: bad root" in found.reason
    other = generate(region("routes"), sources(tmp_path / "o", route_gaps=({"kind": "opaque_router_call"},)))
    assert isinstance(other, Unavailable)
    assert not other.failed


# ── env: settings classes, other readers, other languages ────────────────

SETTINGS_FILE = """
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="APP_")
    url: str = "x"
    debug: bool = False
"""


def test_a_settings_class_in_scope_adds_its_variables_with_the_file_that_defines_it(tmp_path: Path) -> None:
    files = {
        "app/__init__.py": "",
        "app/config.py": SETTINGS_FILE,
        "app/main.py": 'import os\nos.getenv("APP_URL")\nos.getenv("OTHER")\n',
    }
    assert lines(env(tmp_path, files))[2:] == [
        "| `APP_DEBUG` | `app/config.py` |",
        "| `APP_URL` | `app/config.py`, `app/main.py` |",
        "| `OTHER` | `app/main.py` |",
    ]


def test_a_settings_subclass_in_another_file_is_found_through_its_base(tmp_path: Path) -> None:
    files = {
        "app/__init__.py": "",
        "app/base.py": SETTINGS_FILE,
        "app/prod.py": "from .base import Settings\n\n\nclass Prod(Settings):\n    token: str = 'x'\n",
    }
    found = lines(env(tmp_path, files))[2:]
    assert "| `APP_TOKEN` | `app/prod.py` |" in found
    assert "| `APP_URL` | `app/base.py`, `app/prod.py` |" in found


def test_a_settings_class_the_reader_cannot_read_blocks_the_table(tmp_path: Path) -> None:
    source = SETTINGS_FILE.replace('env_prefix="APP_"', 'env_nested_delimiter="__"')
    found = reason(
        env(tmp_path, {"app/__init__.py": "", "app/config.py": source, "ok.py": 'import os\nos.getenv("A")\n'})
    )
    assert "app/config.py" in found
    assert "env_nested_delimiter" in found


def test_a_class_that_is_not_a_settings_class_is_not_read(tmp_path: Path) -> None:
    files = {
        "app/__init__.py": "",
        "app/m.py": "from pydantic import BaseModel\nfrom external import BaseSettings as Other\nclass M(BaseModel):\n    a: int = 1\nclass N(Other):\n    b: int = 2\n",
        "ok.py": 'import os\nos.getenv("A")\n',
    }
    assert lines(env(tmp_path, files))[2:] == ["| `A` | `ok.py` |"]


HEADER = "from pydantic_settings import BaseSettings\n"
PLAIN = 'import os\nos.getenv("OK")\n'


def test_a_settings_class_whose_base_lies_outside_under_is_read(tmp_path: Path) -> None:
    files = {
        "lib/__init__.py": "",
        "lib/base.py": HEADER + "class Common(BaseSettings):\n    secret_key: str\n",
        "app/__init__.py": "",
        "app/sub/__init__.py": "",
        "app/sub/conf.py": "from lib.base import Common\n\n\nclass AppConf(Common):\n    db_url: str\n",
    }
    assert lines(env(tmp_path, files, "under=app"))[2:] == [
        "| `DB_URL` | `app/sub/conf.py` |",
        "| `SECRET_KEY` | `app/sub/conf.py` |",
    ]


def test_a_base_settings_re_exported_through_a_package_is_followed(tmp_path: Path) -> None:
    files = {
        "app/__init__.py": "",
        "app/core/__init__.py": "from pydantic_settings import BaseSettings\n",
        "app/reexp.py": "from app.core import BaseSettings\n\n\nclass R(BaseSettings):\n    reexp_var: str\n",
        "app/chain/__init__.py": "from .inner import *\n",
        "app/chain/inner.py": "from app.core import BaseSettings as Base\n\n\nclass Chained(Base):\n    chained: int\n",
        "app/viamod.py": "import app.core as core\n\n\nclass ViaModule(core.BaseSettings):\n    via_module: int\n",
        "app/aliased.py": "from pydantic_settings import BaseSettings\nBase = BaseSettings\n\n\nclass A(Base):\n    aliased: int\n",
    }
    found = [line.split("|")[1].strip() for line in lines(env(tmp_path, files))[2:]]
    assert found == ["`ALIASED`", "`CHAINED`", "`REEXP_VAR`", "`VIA_MODULE`"]


@pytest.mark.parametrize(
    "source",
    [
        HEADER + "def get():\n    class Inner(BaseSettings):\n        token: str\n    return Inner()\n",
        HEADER + "class Outer:\n    class Inner(BaseSettings):\n        token: str\n",
        HEADER + "if True:\n    class Inner(BaseSettings):\n        token: str\n",
        HEADER + "def get():\n    class Base(BaseSettings):\n        a: int\n    class Inner(Base):\n        b: int\n",
    ],
    ids=["function", "class", "compound-statement", "nested-chain"],
)
def test_a_settings_class_that_no_module_class_names_blocks_the_table_with_its_line(
    tmp_path: Path, source: str
) -> None:
    found = reason(env(tmp_path, {"app/__init__.py": "", "app/nested.py": source, "ok.py": PLAIN}))
    assert "app/nested.py:" in found
    assert "is not at the top of its module" in found


@pytest.mark.parametrize(
    ("source", "why"),
    [
        (
            "from pydantic import BaseSettings\n\n\nclass S(BaseSettings):\n    a: int\n",
            "pydantic v1 settings are not read",
        ),
        ("import pydantic\n\n\nclass S(pydantic.BaseSettings):\n    a: int\n", "pydantic v1 settings are not read"),
        ("from pydantic.v1 import BaseSettings\n\n\nclass S(BaseSettings):\n    a: int\n", "pydantic v1"),
        (
            "from shapes import make\nfrom pydantic_settings import BaseSettings\n\n\nclass S(make(BaseSettings)):\n    a: int\n",
            "cannot be resolved",
        ),
        ("def build():\n    return object\n\n\nclass S(build()):\n    a: int\n", "cannot be resolved"),
        ("class S(*bases):\n    a: int\n", "cannot be resolved"),
        ("class S(Missing):\n    a: int\n", "Missing is not bound"),
        ("from .nowhere import Base\n\n\nclass S(Base):\n    a: int\n", "is not a tracked module"),
        ("from wild import *\n\n\nclass S(Base):\n    a: int\n", "may come from `from wild import *`"),
        (
            "try:\n    from a import Base\nexcept ImportError:\n    Base = object\n\n\nclass S(Base):\n    a: int\n",
            "bound more than once",
        ),
        ("def f(Base):\n    class S(Base):\n        a: int\n", "is not a class, an import or a plain assignment"),
    ],
)
def test_a_base_that_cannot_be_followed_blocks_the_table_with_its_line(tmp_path: Path, source: str, why: str) -> None:
    found = reason(env(tmp_path, {"app/__init__.py": "", "app/m.py": source, "ok.py": PLAIN}))
    assert "app/m.py:" in found
    assert why in found


def test_a_tracked_class_that_is_not_settings_is_followed_and_blocks_when_its_own_base_cannot_be_resolved(
    tmp_path: Path,
) -> None:
    files = {
        "lib/__init__.py": "",
        "lib/plain.py": "class Plain:\n    pass\n\n\nclass Broken(Missing):\n    pass\n",
        "app/__init__.py": "",
        "app/m.py": "from lib.plain import Plain\n\n\nclass Child(Plain):\n    a: int = 1\n",
        "app/ok.py": PLAIN,
    }
    assert lines(env(tmp_path, files, "under=app"))[2:] == ["| `OK` | `app/ok.py` |"]
    files["app/m.py"] = "from lib.plain import Broken\n\n\nclass Child(Broken):\n    a: int = 1\n"
    found = reason(env(tmp_path, files, "under=app"))
    assert "lib/plain.py:5" in found
    assert "Missing is not bound" in found


@pytest.mark.parametrize(
    "source",
    [
        "from sqlalchemy.orm import DeclarativeBase\n\n\nclass Base(DeclarativeBase):\n    pass\n\n\nclass User(Base):\n    id: int\n",
        "from sqlalchemy.orm import declarative_base\nBase = declarative_base()\n\n\nclass User(Base):\n    id: int\n",
        "from typing import Generic, TypeVar\nT = TypeVar('T')\n\n\nclass Box(Generic[T]):\n    pass\n",
        "import enum\n\n\nclass Color(enum.Enum):\n    RED = 1\n\n\nclass E(Exception, dict):\n    pass\n",
        "from pydantic import BaseModel\n\n\nclass M(BaseModel):\n    a: int\n\n\nclass N(M):\n    b: int\n",
        "from pydantic_settings import PydanticBaseSettingsSource\n\n\nclass Src(PydanticBaseSettingsSource):\n    pass\n",
        "class Plain:\n    pass\n\n\nclass Child(Plain):\n    pass\n",
    ],
    ids=[
        "external-base",
        "external-factory",
        "generic",
        "builtins",
        "pydantic-model",
        "settings-source",
        "tracked-plain",
    ],
)
def test_a_class_that_cannot_reach_settings_does_not_block(tmp_path: Path, source: str) -> None:
    found = env(tmp_path, {"app/__init__.py": "", "app/m.py": source, "ok.py": PLAIN})
    assert lines(found)[2:] == ["| `OK` | `ok.py` |"]


def test_a_submodule_named_by_its_package_is_followed(tmp_path: Path) -> None:
    files = {
        "app/__init__.py": "",
        "app/models.py": HEADER + "class Base(BaseSettings):\n    shared: int\n",
        "app/x.py": "from app import models\n\n\nclass S(models.Base):\n    own: int\n",
    }
    found = [line.split("|")[1].strip() for line in lines(env(tmp_path, files))[2:]]
    assert found == ["`OWN`", "`SHARED`"]


def test_a_name_in_a_class_body_is_not_visible_to_a_method(tmp_path: Path) -> None:
    source = (
        HEADER + "\n\nclass Outer:\n    BaseSettings = object\n\n    def f(self):\n"
        "        class Inner(BaseSettings):\n            token: str\n"
    )
    found = reason(env(tmp_path, {"app/__init__.py": "", "app/m.py": source, "ok.py": PLAIN}))
    assert "app/m.py:8" in found
    assert "is not at the top of its module" in found


def test_a_class_passed_to_an_external_call_decides_whether_the_base_is_settings(tmp_path: Path) -> None:
    files = {
        "app/__init__.py": "",
        "app/p.py": HEADER + "class Plain:\n    pass\n\n\nclass Real(BaseSettings):\n    a: int\n",
        "app/m.py": "from external import make\nfrom .p import Plain\n\n\nclass S(make(Plain)):\n    b: int = 1\n",
        "ok.py": PLAIN,
    }
    assert [line.split("|")[1].strip() for line in lines(env(tmp_path, files))[2:]] == ["`A`", "`OK`"]
    files["app/m.py"] = "from external import make\nfrom .p import Real\n\n\nclass S(make(Real)):\n    b: int = 1\n"
    assert "app/m.py:5" in reason(env(tmp_path, files))


def test_a_settings_class_in_a_file_outside_every_import_root_blocks_the_table(tmp_path: Path) -> None:
    put(tmp_path, {"scripts/x.py": HEADER + "class S(BaseSettings):\n    a: int\n", "ok.py": PLAIN})
    given = Sources(tmp_path, repo_files_on_disk(tmp_path), ("src",))
    assert "scripts/x.py:2 S is not under an import root" in reason(generate(region("env"), given))


@pytest.mark.parametrize(
    ("name", "text", "why"),
    [
        ("a.py", "import environs\nenv = environs.Env()\nenv.str('A')\n", "a.py:1 imports environs"),
        ("a.py", "from decouple import config\nconfig('A')\n", "imports decouple"),
        ("a.py", "from starlette.config import Config\nConfig()('A')\n", "imports starlette.config"),
        ("a.py", "import environ\nenviron.Env()\n", "imports environ"),
        ("a.py", "from os import *\ngetenv('A')\n", "imports * from os"),
        ("a.py", "import os\nos.environb.items()\n", "uses the whole environment"),
        ("a.py", "import os\nx = {**os.environ}\n", "uses the whole environment"),
        ("a.py", "import os\nos.environ.pop(k)\n", "reads a name that is not a string literal"),
        ("a.ts", "const { env } = process;\n", "uses process as a value"),
        ("a.ts", "process['env'].A;\n// env\n", "indexes process"),
        ("a.ts", "globalThis.process.env;\n", "uses the whole environment"),
        ("a.ts", "const { A, ...r } = process.env;\n", "rest or computed key"),
        ("a.vue", "<template/>\n<script>\nconst a = process.env[k]\n</script>\n", "a.vue:3 reads a name"),
        ("a.astro", "---\n---\n<p>{import.meta.env.A}</p>\n", "a.astro:3 reads the environment outside its <script>"),
        ("a.svelte", "<script>\nimport { A } from '$env/static/private';\n</script>\n", "imports $env/static/private"),
        ("a.go", 'package main\nfunc f() { os.Getenv("A") }\n', "a.go:2 reads the environment, and Go and Rust"),
        ("a.rs", 'fn f() { std::env::var("A"); }\n', "a.rs:1 reads the environment, and Go and Rust"),
    ],
)
def test_every_other_way_to_read_the_environment_in_scope_blocks_the_table(
    tmp_path: Path, name: str, text: str, why: str
) -> None:
    found = reason(env(tmp_path, {name: text, "ok.py": 'import os\nos.getenv("OK")\n'}))
    assert why in found
    assert "narrow the region with under=" in found


def test_a_blocking_file_outside_under_does_not_block(tmp_path: Path) -> None:
    files = {"a/x.py": 'import os\nos.getenv("A")\n', "b/y.py": "import os\nx = os.environ\n"}
    assert lines(env(tmp_path, files, "under=a"))[2:] == ["| `A` | `a/x.py` |"]


def test_the_reads_in_vue_svelte_and_astro_files_are_listed(tmp_path: Path) -> None:
    files = {
        "a.vue": "<template><p>Process</p></template>\n<script setup>\nconst a = import.meta.env.VUE_A\n</script>\n",
        "b.svelte": "<script>\n  const b = import.meta.env.SVELTE_B;\n</script>\n",
        "c.astro": "---\nconst c = import.meta.env.ASTRO_C;\n---\n<h1>x</h1>\n",
    }
    assert [line.split("|")[1].strip() for line in lines(env(tmp_path, files))[2:]] == [
        "`ASTRO_C`",
        "`SVELTE_B`",
        "`VUE_A`",
    ]


def test_the_environment_that_this_repository_hands_to_git_blocks_the_table_with_its_line(tmp_path: Path) -> None:
    text = (Path(__file__).parent.parent / "src/stack_intel/code_paths.py").read_text()
    lineno = next(i for i, line in enumerate(text.splitlines(), 1) if "{**os.environ" in line)
    found = reason(env(tmp_path, {"code_paths.py": text}))
    assert f"code_paths.py:{lineno} uses the whole environment" in found
