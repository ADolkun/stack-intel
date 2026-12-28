"""Tests for the consumer config: parsing, defaults, strict errors and the config-check command."""

from __future__ import annotations

import argparse
import importlib.machinery
import importlib.metadata
import subprocess
import sys
import types
from argparse import Namespace
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path

import pytest
from fixture_repo import (
    BACKEND_ONLY_CONFIG,
    DOCS_ONLY_CONFIG,
    FRONTEND_ONLY_CONFIG,
    FULL_CONFIG,
    MINIMAL_CONFIG,
    git_init,
    hermetic_git,
    make_repo,
    write,
)

from stack_intel import cli, config, config_paths, config_text
from stack_intel.config import ClientSpec


def parse(text: str) -> config.Config:
    return config.parse_config(text, "cfg.toml")


def error_of(text: str) -> str:
    with pytest.raises(config.ConfigError) as caught:
        parse(text)
    return str(caught.value)


def with_section(section: str, extra: str) -> str:
    """``MINIMAL_CONFIG`` with ``extra`` appended to ``[section]``."""
    return MINIMAL_CONFIG.replace(f"[{section}]\n", f"[{section}]\n{extra}\n", 1)


def test_full_config_is_read() -> None:
    cfg = parse(FULL_CONFIG)
    assert cfg.backend == config.BackendConfig(
        root="backend",
        package="service_backend",
        app="service_backend.main:app",
        lock="backend/uv.lock",
        python_version_file="backend/.python-version",
    )
    assert cfg.require_frontend().root == "frontend"
    assert cfg.require_frontend().lockfile == "frontend/package-lock.json"
    assert cfg.require_frontend().clients == (
        ClientSpec(kind="instance", module="frontend/lib/api.ts", export="api", base_path="/api"),
        ClientSpec(kind="global", name="fetch", url_arg=0, init_arg=1, same_origin_only=True),
        ClientSpec(kind="call", module="frontend/lib/http.ts", export="request", url_arg=0, init_arg=1),
        ClientSpec(
            kind="options", module="frontend/lib/download.ts", export="download", options_arg=0, url_property="url"
        ),
    )
    assert cfg.require_frontend().pages == config.PagesConfig(
        "react-router", ("frontend/src/App.tsx",), "frontend/public"
    )
    assert cfg.symbols.primary_prefixes == ("frontend/components/", "backend/service_backend/")
    assert cfg.docs is not None
    assert cfg.docs.route_prefixes == ("/api",)
    assert cfg.docs.reachability == config.Reachability("docs/README.md", ("docs/**/*.md",), ())
    assert cfg.docs.rules == (
        config.DocRule(("docs/imported.md",), ("links",), "Imported material: only its links must resolve."),
    )
    assert cfg.docs.ignore == (
        config.DocIgnore("docs/guide.md", "route", "/api/external", "Served by another service."),
    )
    assert cfg.agents == config.AgentsConfig(
        ("skills",), True, config.InstructionMap("AGENTS.md", "Scoped instruction map")
    )


def test_a_minimal_config_takes_the_defaults() -> None:
    cfg = parse(MINIMAL_CONFIG)
    assert cfg.require_backend().lock is None
    assert cfg.require_backend().python_version_file is None
    assert cfg.require_frontend().clients == ()
    assert cfg.require_frontend().pages == config.PagesConfig("none", (), None)
    assert cfg.symbols == config.SymbolsConfig(())
    assert cfg.docs is None
    assert cfg.agents is None


def test_docs_without_reachability_has_no_orphan_check() -> None:
    cfg = parse(MINIMAL_CONFIG + '\n[docs]\nscope = ["docs/**/*.md"]\n')
    assert cfg.docs is not None
    assert cfg.docs.reachability is None
    assert cfg.docs.route_prefixes == ()
    assert cfg.docs.rules == ()


HOME_PATHS = '\n[docs]\n[docs.home_paths]\n"~/code/sample" = "."\n"~/.config/sample/rules" = "./rules/"\n'


def test_home_paths_are_read_in_file_order_and_need_no_scope() -> None:
    cfg = parse(MINIMAL_CONFIG + HOME_PATHS)
    assert cfg.docs is not None
    assert cfg.docs.home_paths == (("~/code/sample", "."), ("~/.config/sample/rules", "rules"))
    assert cfg.docs.scope == ()


def test_docs_without_home_paths_have_none() -> None:
    cfg = parse(MINIMAL_CONFIG + '\n[docs]\nscope = ["a.md"]\n')
    assert cfg.docs is not None
    assert cfg.docs.home_paths == ()


def test_home_paths_survive_render_and_parse() -> None:
    parsed = parse(MINIMAL_CONFIG + '\n[docs]\nscope = ["a.md"]\n' + HOME_PATHS.replace("[docs]\n", "", 1))
    rendered = config_text.render(parsed)
    assert parse(rendered) == parsed
    assert '[docs.home_paths]\n"~/code/sample" = "."\n"~/.config/sample/rules" = "rules"' in rendered


@pytest.mark.parametrize(
    ("entry", "reason"),
    [
        ('"code/sample" = "."', "'code/sample' in 'home_paths' of [docs] must start with '~/'"),
        ('"~/" = "."', "'~/' in 'home_paths' of [docs] must start with '~/'"),
        ('"~" = "."', "'~' in 'home_paths' of [docs] must start with '~/'"),
        ('"~/code/sample/" = "."', "'~/code/sample/' in 'home_paths'"),
        ('"~//sample" = "."', "'~//sample' in 'home_paths'"),
        ('"~/./sample" = "."', "'~/./sample' in 'home_paths'"),
        ('"~/code/../sample" = "."', "'~/code/../sample' in 'home_paths'"),
        ('"~/code/*" = "."', "'~/code/*' in 'home_paths'"),
        ('"~/code/{a,b}" = "."', "'~/code/{a,b}' in 'home_paths'"),
        ('"~/code/$X" = "."', "'~/code/$X' in 'home_paths'"),
        ('"~/code/s?" = "."', "'~/code/s?' in 'home_paths'"),
        ('"~/code/[a]" = "."', "'~/code/[a]' in 'home_paths'"),
        ('"~/code\\\\sample" = "."', "in 'home_paths' of [docs] must start with '~/'"),
        ('"~/code/sample" = 1', "'~/code/sample' in 'home_paths' of [docs] must be a repository directory"),
        ('"~/code/sample" = ""', "'~/code/sample' in 'home_paths' of [docs] must be a repository directory"),
        ('"~/code/sample" = "/abs"', "'~/code/sample' in 'home_paths' of [docs] must be a repository-relative"),
        ('"~/code/sample" = "../up"', "'~/code/sample' in 'home_paths' of [docs] must be a repository-relative"),
        ('"~/code/sample" = "a\\\\b"', "'~/code/sample' in 'home_paths' of [docs] must be a repository-relative"),
    ],
)
def test_home_paths_reject_a_malformed_entry_naming_the_key(entry: str, reason: str) -> None:
    assert reason in error_of(MINIMAL_CONFIG + f"\n[docs.home_paths]\n{entry}\n")


def test_home_paths_must_be_a_table() -> None:
    assert error_of(MINIMAL_CONFIG + '\n[docs]\nhome_paths = ["~/code"]\n') == (
        "cfg.toml: 'home_paths' in [docs] must be a table of strings"
    )


def test_config_check_names_a_home_path_that_is_not_a_directory(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = git_init(tmp_path / "repo")
    write(
        repo / ".stack-intel" / "config.toml",
        '[docs.home_paths]\n"~/a" = "rules"\n"~/b" = "tool.md"\n"~/c" = "."\n"~/d" = "gone"\n',
    )
    write(repo / "rules" / "x.md", "x\n")
    write(repo / "tool.md", "x\n")
    assert config_check_errors(repo, capsys) == [
        'docs.home_paths = "tool.md" is a file, not a directory; fix the path in the config',
        'docs.home_paths = "gone" does not exist in this checkout; fix the path in the config or add it',
    ]


def test_client_defaults_by_kind() -> None:
    text = MINIMAL_CONFIG + (
        '\n[[frontend.clients]]\nkind = "global"\nname = "fetch"\n'
        '\n[[frontend.clients]]\nkind = "instance"\nmodule = "frontend/api.ts"\nexport = "api"\n'
        '\n[[frontend.clients]]\nkind = "call"\nmodule = "frontend/api.ts"\nexport = "apiFetch"\nbase_path = "/api"\n'
    )
    fetch, instance, call = parse(text).require_frontend().clients
    assert (fetch.url_arg, fetch.init_arg, fetch.same_origin_only, fetch.default_method) == (0, 1, False, "GET")
    assert instance.base_path is None
    assert instance.default_method == "GET"
    assert (call.url_arg, call.init_arg, call.base_path) == (0, 1, "/api")


METHOD_CLIENT = '\n[[frontend.clients]]\nkind = "method"\nmodule = "frontend/lib/items.ts"\nexport = "ItemsClient"\n'


def test_method_client_defaults_and_required_member() -> None:
    [client] = parse(MINIMAL_CONFIG + METHOD_CLIENT + 'member = "request"\n').require_frontend().clients
    assert (client.export, client.member) == ("ItemsClient", "request")
    assert (client.url_arg, client.init_arg, client.default_method, client.base_path) == (0, 1, "GET", None)
    assert (
        error_of(MINIMAL_CONFIG + METHOD_CLIENT) == "cfg.toml: missing required key 'member' in [[frontend.clients]] #1"
    )


def test_a_method_client_rejects_keys_of_other_kinds() -> None:
    message = error_of(MINIMAL_CONFIG + METHOD_CLIENT + 'member = "request"\npackage = "p"\n')
    assert message.startswith("cfg.toml: unknown key 'package' in [[frontend.clients]] #1")
    assert "kind 'method' takes module, export, member" in message


def test_a_method_client_survives_render_and_parse() -> None:
    text = (
        MINIMAL_CONFIG
        + METHOD_CLIENT
        + 'member = "#request"\nurl_arg = 2\ndefault_method = "POST"\nbase_path = "/api"\n'
    )
    parsed = parse(text)
    rendered = config_text.render(parsed)
    assert parse(rendered) == parsed
    assert 'member = "#request"' in rendered


# The `base_path` a client's table holds, and the one the config reads.
BASE_PATHS = {"not set": ("", None), "empty": ('base_path = ""\n', ""), "a slash": ('base_path = "/"\n', "/")}
BASE_PATH_CLIENTS = {
    "call": 'kind = "call"\nmodule = "m.ts"\nexport = "a"\n',
    "method": 'kind = "method"\nmodule = "m.ts"\nexport = "A"\nmember = "request"\n',
    "a module instance": 'kind = "instance"\nmodule = "m.ts"\nexport = "a"\n',
    "a package instance": 'kind = "instance"\npackage = "axios"\n',
}


@pytest.mark.parametrize("name", BASE_PATHS)
@pytest.mark.parametrize("kind", BASE_PATH_CLIENTS)
def test_an_empty_base_path_is_not_an_unset_one(kind: str, name: str) -> None:
    line, read = BASE_PATHS[name]
    parsed = parse(MINIMAL_CONFIG + "\n[[frontend.clients]]\n" + BASE_PATH_CLIENTS[kind] + line)
    [client] = parsed.require_frontend().clients
    assert client.base_path == read
    assert client.as_request().get("base_path") == read
    rendered = config_text.render(parsed)
    assert parse(rendered) == parsed
    assert ("base_path" in rendered) == (read is not None)


@pytest.mark.parametrize("value", ['" "', "1"])
def test_a_base_path_that_is_no_text_is_refused(value: str) -> None:
    text = MINIMAL_CONFIG + "\n[[frontend.clients]]\n" + BASE_PATH_CLIENTS["call"] + f"base_path = {value}\n"
    assert "'base_path' in [[frontend.clients]] #1 must be a non-empty string" in error_of(text)


OPTIONS_CLIENT = '\n[[frontend.clients]]\nkind = "options"\nmodule = "frontend/lib/download.ts"\nexport = "download"\n'


# Entries, and the name each one has in a list of them.
_A = ClientSpec(kind="call", module="a.ts", export="default", url_arg=0)
_GO = ClientSpec(kind="method", module="a.ts", export="A", member="go", url_arg=0)
_API = ClientSpec(kind="instance", module="a.ts", export="api")
CLIENT_NAMES = {
    "one default export": ([_A], ["default"]),
    "two modules' default exports": ([_A, replace(_A, module="b.ts")], ["default (a.ts)", "default (b.ts)"]),
    "two modules' instances": ([_API, replace(_API, module="b.ts")], ["api (a.ts)", "api (b.ts)"]),
    "two modules' methods": ([_GO, replace(_GO, module="b.ts")], ["A.go (a.ts)", "A.go (b.ts)"]),
    "two methods of one class": ([_GO, replace(_GO, member="put")], ["A.go", "A.put"]),
    "a package and a module": (
        [ClientSpec(kind="instance", package="axios", export="default"), replace(_A, export="axios")],
        ["axios", "axios (a.ts)"],
    ),
    "a global and a module": (
        [ClientSpec(kind="global", name="fetch", url_arg=0), replace(_A, export="fetch")],
        ["fetch", "fetch (a.ts)"],
    ),
    "one client written twice": ([_A, _A], ["default", "default"]),
}


@pytest.mark.parametrize("name", CLIENT_NAMES)
def test_a_list_of_clients_tells_entries_of_two_modules_apart(name: str) -> None:
    clients, names = CLIENT_NAMES[name]
    assert config.client_labels(clients) == names


def test_an_options_client_may_name_where_its_method_comes_from() -> None:
    [plain] = parse(MINIMAL_CONFIG + OPTIONS_CLIENT).require_frontend().clients
    assert plain.method_property is None
    assert "method_property" not in plain.as_request()
    text = MINIMAL_CONFIG + OPTIONS_CLIENT + 'method_property = "verb"\n'
    [client] = parse(text).require_frontend().clients
    assert client.method_property == "verb"
    assert client.as_request()["method_property"] == "verb"
    rendered = config_text.render(parse(text))
    assert parse(rendered) == parse(text)
    assert 'method_property = "verb"' in rendered
    assert "method_property" not in config_text.render(parse(MINIMAL_CONFIG + OPTIONS_CLIENT))


def test_method_property_belongs_to_options_clients_only() -> None:
    text = MINIMAL_CONFIG + '\n[[frontend.clients]]\nkind = "global"\nname = "fetch"\nmethod_property = "verb"\n'
    assert error_of(text).startswith("cfg.toml: unknown key 'method_property' in [[frontend.clients]] #1")


def test_unknown_keys_name_the_key_and_the_file() -> None:
    assert error_of(with_section("backend", "colour = 1")) == "cfg.toml: unknown key 'colour' in [backend]"
    assert error_of(MINIMAL_CONFIG + "\n[wat]\nx = 1\n") == "cfg.toml: unknown key 'wat' in the config"
    text = MINIMAL_CONFIG + '\n[[frontend.clients]]\nkind = "global"\nname = "fetch"\nbase_path = "/api"\n'
    message = error_of(text)
    assert message.startswith("cfg.toml: unknown key 'base_path' in [[frontend.clients]] #1")
    assert "kind 'global' takes" in message


def test_unknown_nested_keys_are_named_with_their_table() -> None:
    assert "unknown key 'x' in [docs.reachability]" in error_of(
        MINIMAL_CONFIG + '\n[docs]\nscope = ["a.md"]\n[docs.reachability]\nroot = "a.md"\nx = 1\n'
    )
    assert "unknown key 'x' in [[docs.rules]] #2" in error_of(
        MINIMAL_CONFIG
        + '\n[docs]\nscope = ["a.md"]\n'
        + '[[docs.rules]]\npaths = ["a.md"]\nchecks = ["links"]\nreason = "r"\n'
        + '[[docs.rules]]\npaths = ["a.md"]\nchecks = ["links"]\nreason = "r"\nx = 1\n'
    )


def test_an_unknown_client_kind_is_an_error() -> None:
    message = error_of(MINIMAL_CONFIG + '\n[[frontend.clients]]\nkind = "xhr"\nname = "x"\n')
    assert message == (
        "cfg.toml: invalid value for 'kind' in [[frontend.clients]] #1: 'xhr' is not one of "
        "call, options, instance, global, method"
    )


def test_an_instance_client_can_be_an_npm_package_export() -> None:
    text = (
        MINIMAL_CONFIG
        + '\n[[frontend.clients]]\nkind = "instance"\npackage = "axios"\n'
        + '\n[[frontend.clients]]\nkind = "instance"\npackage = "ky"\nexport = "ky"\nbase_path = "/api"\n'
    )
    default, named = parse(text).require_frontend().clients
    assert (default.package, default.module, default.export, default.base_path) == ("axios", None, "default", None)
    assert (named.package, named.module, named.export, named.base_path) == ("ky", None, "ky", "/api")
    assert default.as_request() == {
        "kind": "instance",
        "package": "axios",
        "export": "default",
        "default_method": "GET",
    }


def test_an_instance_client_names_a_module_or_a_package_not_both() -> None:
    both = '\n[[frontend.clients]]\nkind = "instance"\npackage = "axios"\nmodule = "m.ts"\nexport = "a"\n'
    assert error_of(MINIMAL_CONFIG + both) == (
        "cfg.toml: 'module' and 'package' in [[frontend.clients]] #1 are mutually exclusive"
    )
    assert "'package' in [[frontend.clients]] #1 must be a non-empty string" in error_of(
        MINIMAL_CONFIG + '\n[[frontend.clients]]\nkind = "instance"\npackage = ""\n'
    )
    assert "unknown key 'package'" in error_of(
        MINIMAL_CONFIG + '\n[[frontend.clients]]\nkind = "call"\nmodule = "m.ts"\nexport = "a"\npackage = "p"\n'
    )


def test_the_capture_table_is_optional_and_takes_its_defaults() -> None:
    assert parse(MINIMAL_CONFIG).require_backend().capture is None
    cfg = parse(MINIMAL_CONFIG + '\n[backend.capture]\npython = "backend/.venv/bin/python"\n')
    assert cfg.require_backend().capture == config.CaptureConfig(
        "backend/.venv/bin/python", ".stack-intel/library-capture.json", ()
    )


def test_the_capture_table_reads_its_file_and_a_sorted_environment() -> None:
    cfg = parse(
        MINIMAL_CONFIG + '\n[backend.capture]\npython = "py"\nfile = "x/cap.json"\nenv = { B_KEY = "2", A_KEY = "" }\n'
    )
    assert cfg.require_backend().capture == config.CaptureConfig("py", "x/cap.json", (("A_KEY", ""), ("B_KEY", "2")))


@pytest.mark.parametrize(
    ("table", "expected"),
    [
        ("", "missing required key 'python' in [backend.capture]"),
        ('python = "/abs/python"', "'python' in [backend.capture] must be a repository-relative path"),
        ('python = "../python"', "'python' in [backend.capture] must be a repository-relative path"),
        ('python = "py"\nfile = "../c.json"', "'file' in [backend.capture] must be a repository-relative path"),
        ('python = "py"\nenv = ["A=1"]', "'env' in [backend.capture] must be a table of strings"),
        ('python = "py"\nenv = { A = 1 }', "'A' in 'env' of [backend.capture] must be a string"),
        (
            'python = "py"\nenv = { "A-B" = "1" }',
            "'A-B' in 'env' of [backend.capture] is not an environment variable name",
        ),
        ('python = "py"\nvenv = "x"', "unknown key 'venv' in [backend.capture]"),
    ],
)
def test_a_bad_capture_table_is_named(table: str, expected: str) -> None:
    assert expected in error_of(MINIMAL_CONFIG + f"\n[backend.capture]\n{table}\n")


def test_missing_required_keys_are_named() -> None:
    assert error_of(MINIMAL_CONFIG.replace('app = "service_backend.main:app"\n', "")) == (
        "cfg.toml: missing required key 'app' in [backend]"
    )
    assert error_of(MINIMAL_CONFIG + "\n[[frontend.clients]]\nname = 'fetch'\n") == (
        "cfg.toml: missing required key 'kind' in [[frontend.clients]] #1"
    )
    assert error_of(MINIMAL_CONFIG + '\n[[frontend.clients]]\nkind = "instance"\nexport = "api"\n') == (
        "cfg.toml: missing required key 'module' in [[frontend.clients]] #1"
    )
    assert error_of(MINIMAL_CONFIG + '\n[docs]\nroute_prefixes = ["/api"]\n') == (
        "cfg.toml: missing required key 'scope' in [docs]"
    )


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        (with_section("backend", "lock = 3"), "'lock' in [backend] must be a non-empty string"),
        (with_section("backend", 'lock = "/abs/uv.lock"'), "'lock' in [backend] must be a repository-relative path"),
        (with_section("backend", 'lock = "../uv.lock"'), "'lock' in [backend] must be a repository-relative path"),
        (
            MINIMAL_CONFIG.replace("service_backend.main:app", "service_backend.main"),
            "'app' in [backend] must be module:attribute",
        ),
        (MINIMAL_CONFIG + '\n[symbols]\nprimary_prefixes = "a/"\n', "'primary_prefixes' in [symbols] must be a list"),
        (
            MINIMAL_CONFIG + '\n[[frontend.clients]]\nkind = "global"\nname = "fetch"\nurl_arg = -1\n',
            "'url_arg' in [[frontend.clients]] #1 must be a non-negative integer",
        ),
        (
            MINIMAL_CONFIG + '\n[[frontend.clients]]\nkind = "global"\nname = "fetch"\nsame_origin_only = "yes"\n',
            "'same_origin_only' in [[frontend.clients]] #1 must be true or false",
        ),
        (
            MINIMAL_CONFIG
            + '\n[[frontend.clients]]\nkind = "instance"\nmodule = "m.ts"\nexport = "a"\nbase_path = "api"\n',
            "'base_path' in [[frontend.clients]] #1 must start with '/'",
        ),
        (
            MINIMAL_CONFIG
            + '\n[[frontend.clients]]\nkind = "call"\nmodule = "m.ts"\nexport = "a"\nbase_path = "api"\n',
            "'base_path' in [[frontend.clients]] #1 must start with '/'",
        ),
        (
            MINIMAL_CONFIG
            + '\n[[frontend.clients]]\nkind = "call"\nmodule = "m.ts"\nexport = "a"\ndefault_method = "get"\n',
            "invalid value for 'default_method'",
        ),
        (MINIMAL_CONFIG + '\n[frontend.pages]\nkind = "react-router"\n', "'modules' in [frontend.pages] is required"),
        (
            MINIMAL_CONFIG + '\n[frontend.pages]\nkind = "next-app"\nmodules = ["a.tsx"]\n',
            "'modules' in [frontend.pages] is only for kind 'react-router'",
        ),
        (MINIMAL_CONFIG + '\n[frontend.pages]\nkind = "svelte"\n', "invalid value for 'kind' in [frontend.pages]"),
        (
            MINIMAL_CONFIG + "\n[docs]\nscope = []\n",
            "'scope' in [docs] must be a non-empty list",
        ),
        (
            MINIMAL_CONFIG + '\n[docs]\nscope = ["a.md"]\nroute_prefixes = ["api"]\n',
            "'route_prefixes' in [docs]: 'api' must start with '/'",
        ),
        (
            MINIMAL_CONFIG
            + '\n[docs]\nscope = ["a.md"]\n[[docs.rules]]\npaths = ["a.md"]\nchecks = ["spelling"]\nreason = "r"\n',
            (
                "invalid value for 'checks' in [[docs.rules]] #1: 'spelling' is not one of links, paths, routes, "
                "symbols, commands"
            ),
        ),
        (
            MINIMAL_CONFIG + '\n[docs]\nscope = ["a.md"]\n[[docs.rules]]\npaths = ["a.md"]\nreason = "r"\n',
            "missing required key 'checks' in [[docs.rules]] #1",
        ),
        (
            MINIMAL_CONFIG + '\n[docs]\nscope = ["a.md"]\n[[docs.rules]]\npaths = ["a.md"]\nchecks = []\n',
            "missing required key 'reason' in [[docs.rules]] #1",
        ),
        (
            MINIMAL_CONFIG
            + '\n[docs]\nscope = ["a.md"]\n[[docs.rules]]\npaths = ["a.md"]\nchecks = []\nreason = " "\n',
            "'reason' in [[docs.rules]] #1 must be a non-empty string",
        ),
        (
            MINIMAL_CONFIG
            + '\n[docs]\nscope = ["a.md"]\n[[docs.ignore]]\nfile = "a.md"\nkind = "word"\ntext = "t"\nreason = "r"\n',
            "invalid value for 'kind' in [[docs.ignore]] #1: 'word' is not one of link, path, route, symbol",
        ),
        (
            MINIMAL_CONFIG + '\n[docs]\nscope = ["a.md"]\n[[docs.ignore]]\nfile = "a.md"\nkind = "route"\ntext = "t"\n',
            "missing required key 'reason' in [[docs.ignore]] #1",
        ),
        ("agents = 3\n" + MINIMAL_CONFIG, "[agents] must be a table"),
    ],
)
def test_invalid_values_are_errors(text: str, expected: str) -> None:
    message = error_of(text)
    assert message.startswith("cfg.toml: ")
    assert expected in message


def test_invalid_toml_names_the_file() -> None:
    assert error_of("[backend\n").startswith("cfg.toml: invalid TOML: ")


@pytest.mark.os_dependent
def test_load_config_reads_the_default_file_and_an_explicit_one(tmp_path: Path) -> None:
    repo = make_repo(tmp_path / "repo")
    default = config.load_config(repo)
    assert default.path == (repo / ".stack-intel" / "config.toml").resolve()
    other = tmp_path / "other.toml"
    other.write_text(MINIMAL_CONFIG, encoding="utf-8")
    explicit = config.load_config(repo, other)
    assert explicit.path == other.resolve()
    assert explicit.docs is None


NO_CONFIG = (
    ".stack-intel/config.toml: there is none in this repository; run uvx stack-intel@latest init to set it up "
    "(--dry-run shows what it would write)"
)


def test_load_config_names_the_file_it_cannot_read(tmp_path: Path) -> None:
    with pytest.raises(config.ConfigError) as caught:
        config.load_config(tmp_path)
    assert str(caught.value) == NO_CONFIG
    missing = tmp_path / "nope.toml"
    with pytest.raises(config.ConfigError, match=f"^{missing}: cannot read the config"):
        config.load_config(tmp_path, missing)
    binary = tmp_path / "binary.toml"
    binary.write_bytes(b"\xff\xfe\x00")
    with pytest.raises(config.ConfigError, match="not UTF-8"):
        config.load_config(tmp_path, binary)


def test_load_config_points_a_repository_on_the_old_layout_at_the_rename(tmp_path: Path) -> None:
    old = tmp_path / ".code-intel" / "config.toml"
    old.parent.mkdir()
    old.write_text(MINIMAL_CONFIG, encoding="utf-8")
    with pytest.raises(config.ConfigError) as caught:
        config.load_config(tmp_path)
    assert str(caught.value).startswith(".stack-intel/config.toml: cannot read the config (FileNotFoundError")
    assert str(caught.value).endswith(
        "; found .code-intel/config.toml: code-intel was renamed stack-intel in 0.3.0; rename the directory to "
        ".stack-intel/ and the CODE_INTEL_* environment variables to STACK_INTEL_*"
    )
    with pytest.raises(config.ConfigError) as explicit:
        config.load_config(tmp_path, tmp_path / "nope.toml")
    assert "found .code-intel" not in str(explicit.value)


def test_load_config_error_names_the_file_as_given(tmp_path: Path) -> None:
    bad = tmp_path / "bad.toml"
    bad.write_text(with_section("backend", "colour = 1"), encoding="utf-8")
    with pytest.raises(config.ConfigError) as caught:
        config.load_config(tmp_path, bad)
    assert str(caught.value) == f"{bad}: unknown key 'colour' in [backend]"


def create_configured_paths(repo: Path, text: str) -> None:
    """A git work tree holding every path ``text`` names: a file, or a file inside a directory key."""
    git_init(repo)
    for key, rel in config_paths.configured_paths(parse(text)):
        path = repo / rel
        if path.is_dir() and key in config_paths.DIRECTORY_KEYS:
            path /= ".keep"
        elif path.exists():
            continue
        elif key in config_paths.DIRECTORY_KEYS:
            path /= ".keep"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.touch()


@pytest.mark.os_dependent
def test_config_check_accepts_a_valid_config(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    repo = make_repo(tmp_path / "repo")
    create_configured_paths(repo, FULL_CONFIG)
    assert cli.main(["config-check", "--repo-root", str(repo)]) == 0
    assert capsys.readouterr().out == (
        f"ok: {(repo / '.stack-intel' / 'config.toml').resolve()}\ntables: backend, frontend, docs, agents\n"
    )


NO_TSCONFIG = '[frontend]\nroot = "frontend"\n'


@pytest.mark.os_dependent
def test_a_frontend_without_a_tsconfig_parses_renders_and_passes_the_paths_check(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    parsed = parse(NO_TSCONFIG)
    assert parsed.require_frontend().tsconfig is None
    rendered = config_text.render(parsed)
    assert "tsconfig" not in rendered
    assert parse(rendered) == parsed
    assert [key for key, _ in config_paths.configured_paths(parsed)] == ["frontend.root"]
    repo = tmp_path / "repo"
    repo.mkdir()
    create_configured_paths(repo, NO_TSCONFIG)
    explicit = tmp_path / "explicit.toml"
    explicit.write_text(NO_TSCONFIG, encoding="utf-8")
    assert cli.main(["config-check", "--repo-root", str(repo), "--config", str(explicit)]) == 0
    assert capsys.readouterr().out == f"ok: {explicit.resolve()}\ntables: frontend\n"


@pytest.mark.os_dependent
def test_config_check_takes_an_explicit_config(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    create_configured_paths(repo, MINIMAL_CONFIG)
    explicit = tmp_path / "explicit.toml"
    explicit.write_text(MINIMAL_CONFIG, encoding="utf-8")
    assert cli.main(["config-check", "--repo-root", str(repo), "--config", str(explicit)]) == 0
    assert capsys.readouterr().out == f"ok: {explicit.resolve()}\ntables: backend, frontend\n"


def test_config_check_rejects_a_bad_config_naming_key_and_file(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    bad = tmp_path / "bad.toml"
    bad.write_text(with_section("frontend", "colour = 1"), encoding="utf-8")
    assert cli.main(["config-check", "--repo-root", str(tmp_path), "--config", str(bad)]) == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err == f"stack-intel: {bad}: unknown key 'colour' in [frontend]\n"


CAPTURE_CONFIG = MINIMAL_CONFIG.replace(
    'app = "service_backend.main:app"\n',
    'app = "service_backend.main:app"\nsource = "capture"\n\n[backend.capture]\npython = ".venv/bin/python"\n',
)


def test_config_check_requires_a_lock_for_captured_routes(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    repo = make_repo(tmp_path / "repo", CAPTURE_CONFIG)
    create_configured_paths(repo, CAPTURE_CONFIG)
    assert cli.main(["config-check", "--repo-root", str(repo)]) == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err == (
        f'stack-intel: {config.CONFIG_REL}: backend.lock is not set, which source = "capture" needs; '
        "set lock in [backend] to the uv.lock the capture interpreter is synced from\n"
    )
    with_lock = CAPTURE_CONFIG.replace('source = "capture"\n', 'source = "capture"\nlock = "uv.lock"\n')
    make_repo(repo, with_lock)
    create_configured_paths(repo, with_lock)
    assert cli.main(["config-check", "--repo-root", str(repo)]) == 0


@pytest.mark.os_dependent
def test_config_check_finds_the_repo_root_from_git(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    hermetic_git(monkeypatch, tmp_path / "home")
    repo = make_repo(tmp_path / "repo")
    create_configured_paths(repo, FULL_CONFIG)
    import subprocess

    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    monkeypatch.chdir(repo / "frontend" / "components")
    assert cli.main(["config-check"]) == 0
    assert capsys.readouterr().out.splitlines()[0] == f"ok: {(repo / '.stack-intel' / 'config.toml').resolve()}"


@pytest.mark.os_dependent
def test_a_repo_root_whose_name_ends_in_a_space_is_found_from_git(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    hermetic_git(monkeypatch, tmp_path / "home")
    repo = make_repo(tmp_path / "repo ")
    create_configured_paths(repo, FULL_CONFIG)
    import subprocess

    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    monkeypatch.chdir(repo)
    assert cli.main(["config-check"]) == 0
    assert capsys.readouterr().out.splitlines()[0] == f"ok: {(repo / '.stack-intel' / 'config.toml').resolve()}"


def test_control_characters_in_a_message_are_printed_escaped(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    missing = tmp_path / "a\x1b[2Jb\r::error::x\u2028.toml"
    assert cli.main(["config-check", "--repo-root", str(tmp_path), "--config", str(missing)]) == 1
    err = capsys.readouterr().err
    assert "a\\u001b[2Jb\\r::error::x\\u2028.toml" in err
    assert not {"\x1b", "\r", "\u2028"} & set(err)


def test_a_line_break_in_an_error_message_stays_on_one_line(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    missing = tmp_path / "a\n::error::x ##[add-mask]y.toml"
    assert cli.main(["config-check", "--repo-root", str(tmp_path), "--config", str(missing)]) == 1
    err = capsys.readouterr().err
    assert len(err.splitlines()) == 1
    assert "a\\n::error::x ##\\u005badd-mask]y.toml" in err


def test_outside_a_git_work_tree_needs_a_repo_root(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    hermetic_git(monkeypatch, tmp_path / "home")
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path))
    plain = tmp_path / "plain"
    plain.mkdir()
    monkeypatch.chdir(plain)
    assert cli.main(["config-check"]) == 2
    assert "pass --repo-root" in capsys.readouterr().err


class _FakeCommand(types.ModuleType):
    add_arguments: Callable[[argparse.ArgumentParser], object]
    run: Callable[[argparse.Namespace, cli.Context], int]


def fake_command(monkeypatch: pytest.MonkeyPatch, name: str, calls: list[tuple[str | None, Path, str | None]]) -> None:
    module = _FakeCommand(f"stack_intel.{name}")
    module.__spec__ = importlib.machinery.ModuleSpec(f"stack_intel.{name}", None)
    module.add_arguments = lambda parser: parser.add_argument("--flag")

    def run(args: Namespace, context: cli.Context) -> int:
        assert context.config is not None
        assert context.config.backend is not None
        calls.append((args.flag, context.repo_root, context.config.backend.package))
        return 7

    module.run = run
    monkeypatch.setitem(sys.modules, f"stack_intel.{name}", module)


def test_only_commands_with_a_module_are_offered(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setitem(cli.COMMANDS, "ghost", ("no_such_module", "a command without a module"))
    with pytest.raises(SystemExit) as caught:
        cli.main(["--help"])
    assert caught.value.code == 0
    out = capsys.readouterr().out
    assert "config-check" in out
    assert "ghost" not in out


@pytest.mark.parametrize(
    ("argv", "loaded", "not_loaded"),
    [
        (["--help"], [], ["doc_check", "server", "summary"]),
        (["doc-check", "--help"], ["doc_check"], ["server", "summary", "verify"]),
        (["dump", "routes", "--help"], ["route_map"], ["server", "doc_check", "jsx_usage"]),
    ],
)
def test_only_the_chosen_command_module_is_imported(argv: list[str], loaded: list[str], not_loaded: list[str]) -> None:
    code = (
        "import sys\n"
        "from stack_intel import cli\n"
        f"try: cli.main({argv!r})\n"
        "except SystemExit: pass\n"
        "print(*sorted(m for m in sys.modules if m.startswith('stack_intel.')))"
    )
    proc = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True)
    modules = set(proc.stdout.rsplit("\n", 2)[-2].split())
    assert {f"stack_intel.{m}" for m in loaded} <= modules
    assert not {f"stack_intel.{m}" for m in not_loaded} & modules


def test_version_prints_the_distribution_version(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as caught:
        cli.main(["--version"])
    assert caught.value.code == 0
    assert capsys.readouterr().out == f"stack-intel {importlib.metadata.version('stack-intel')}\n"


def test_version_without_installed_metadata_says_so(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    real_version = importlib.metadata.version

    def without_stack_intel(name: str) -> str:
        if name == "stack-intel":
            raise importlib.metadata.PackageNotFoundError(name)
        return real_version(name)

    monkeypatch.setattr(importlib.metadata, "version", without_stack_intel)
    assert cli.build_parser().parse_args(["config-check"]).command == "config-check"
    with pytest.raises(SystemExit) as caught:
        cli.main(["--version"])
    assert caught.value.code == 0
    assert capsys.readouterr().out == "stack-intel (version unknown: the stack-intel distribution is not installed)\n"


@pytest.mark.os_dependent
def test_a_command_module_gets_its_options_and_the_loaded_context(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[tuple[str | None, Path, str | None]] = []
    fake_command(monkeypatch, "fake_dump", calls)
    fake_command(monkeypatch, "fake_top", calls)
    monkeypatch.setitem(cli.COMMANDS, "dump fake", ("fake_dump", "a fake dump"))
    monkeypatch.setitem(cli.COMMANDS, "fake", ("fake_top", "a fake command"))
    repo = make_repo(tmp_path / "repo")
    assert cli.main(["dump", "fake", "--repo-root", str(repo), "--flag", "x"]) == 7
    assert cli.main(["fake", "--repo-root", str(repo), "--flag", "y"]) == 7
    assert calls == [("x", repo.resolve(), "service_backend"), ("y", repo.resolve(), "service_backend")]


def test_an_uncaught_exception_exits_2_with_its_traceback_escaped(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    fake_command(monkeypatch, "fake_crash", [])

    def crash(args: Namespace, context: cli.Context) -> int:
        raise ValueError("x\n::error file=a::forged ##[warning]legacy")

    monkeypatch.setattr(sys.modules["stack_intel.fake_crash"], "run", crash)
    monkeypatch.setitem(cli.COMMANDS, "crash", ("fake_crash", "a crashing command"))
    assert cli.main(["crash", "--repo-root", str(make_repo(tmp_path / "repo"))]) == 2
    err = capsys.readouterr().err
    assert "in crash" in err
    assert "\\u003a:error file=a::forged ##\\u005bwarning]legacy" in err
    assert "##[" not in err
    assert not [line for line in err.splitlines() if line.lstrip().startswith("::")]


def test_a_command_with_a_bad_config_exits_2(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    calls: list[tuple[str | None, Path, str | None]] = []
    fake_command(monkeypatch, "fake_top", calls)
    monkeypatch.setitem(cli.COMMANDS, "fake", ("fake_top", "a fake command"))
    assert cli.main(["fake", "--repo-root", str(tmp_path)]) == 2
    assert calls == []
    assert capsys.readouterr().err == f"stack-intel: {NO_CONFIG}\n"
    (tmp_path / ".stack-intel").mkdir()
    (tmp_path / ".stack-intel" / "config.toml").write_text("[docs\n", encoding="utf-8")
    assert cli.main(["fake", "--repo-root", str(tmp_path)]) == 2
    assert "invalid TOML" in capsys.readouterr().err


def test_without_a_config_each_command_names_init_and_keeps_its_exit_code(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    hermetic_git(monkeypatch, tmp_path / "home")
    repo = git_init(tmp_path / "repo")
    for argv, code in ((["config-check"], 1), (["doc-check"], 2), (["doc-sync"], 2), (["summary"], 2)):
        assert cli.main([*argv, "--repo-root", str(repo)]) == code, argv
        assert capsys.readouterr().err == f"stack-intel: {NO_CONFIG}\n", argv
    assert cli.main(["doc-impact", "--repo-root", str(repo)]) == 0
    assert capsys.readouterr().err == (
        "stack-intel: doc-impact: .stack-intel/config.toml does not exist, so there is nothing to check; "
        "run uvx stack-intel@latest init to set it up\n"
    )


def test_without_a_config_the_mcp_tools_name_init(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from stack_intel.analysis_runtime import AnalysisFailed, AnalysisRuntime

    hermetic_git(monkeypatch, tmp_path / "home")
    repo = git_init(tmp_path / "repo")
    with pytest.raises(AnalysisFailed) as caught:
        AnalysisRuntime(repo, config.ConfigFile.locate(repo), []).config("doc_refs")
    assert NO_CONFIG in caught.value.message
    assert caught.value.missing == config.CONFIG_REL


@pytest.mark.parametrize(
    ("docs", "expected"),
    [
        (
            '[[docs.rules]]\npaths = ["a.md"]\nchecks = ["links", "scripts"]\nreason = "r"\n',
            "cfg.toml: 'scripts' in [[docs.rules]] #1 was renamed to 'commands' in 0.3",
        ),
        (
            (
                '[[docs.ignore]]\nfile = "a.md"\nkind = "route"\ntext = "t"\nreason = "r"\n'
                '[[docs.ignore]]\nfile = "a.md"\nkind = "script"\ntext = "npm run x"\nreason = "r"\n'
            ),
            "cfg.toml: 'script' in [[docs.ignore]] #2 was renamed to 'command' in 0.3",
        ),
    ],
)
def test_the_old_scripts_names_fail_with_the_rename(docs: str, expected: str) -> None:
    assert error_of(MINIMAL_CONFIG + '\n[docs]\nscope = ["a.md"]\n' + docs) == expected


def test_the_commands_check_and_kind_are_accepted() -> None:
    text = (
        MINIMAL_CONFIG
        + '\n[docs]\nscope = ["a.md"]\n[[docs.rules]]\npaths = ["a.md"]\nchecks = ["commands"]\nreason = "r"\n'
        + '[[docs.ignore]]\nfile = "a.md"\nkind = "command"\ntext = "make deploy"\nreason = "r"\n'
    )
    docs = config.parse_config(text, "cfg.toml", Path("/repo/cfg.toml")).docs
    assert docs is not None
    assert (docs.rules[0].checks, docs.ignore[0].kind) == (("commands",), "command")


def test_a_rule_may_turn_every_check_off() -> None:
    text = MINIMAL_CONFIG + '\n[docs]\nscope = ["a.md"]\n[[docs.rules]]\npaths = ["a.md"]\nchecks = []\nreason = "r"\n'
    docs = config.parse_config(text, "cfg.toml", Path("/repo/cfg.toml")).docs
    assert docs is not None
    assert docs.rules[0].checks == ()


def test_an_empty_agents_table_takes_the_defaults() -> None:
    assert parse(MINIMAL_CONFIG + "\n[agents]\n").agents == config.AgentsConfig((), False, None)


@pytest.mark.parametrize("tools", ["mcp", "cli"])
def test_agents_tools_names_what_the_generated_texts_route_to(tools: config.AgentTools) -> None:
    assert parse(MINIMAL_CONFIG + "\n[agents]\n").agents == config.AgentsConfig(tools="mcp")
    assert parse(f'{MINIMAL_CONFIG}\n[agents]\ntools = "{tools}"\n').agents == config.AgentsConfig(tools=tools)


def test_agents_skill_dirs_are_normalized() -> None:
    cfg = parse(MINIMAL_CONFIG + '\n[agents]\nskill_dirs = ["skills/", "./more/skills"]\n')
    assert cfg.agents == config.AgentsConfig(("skills", "more/skills"))


@pytest.mark.parametrize(
    ("table", "expected"),
    [
        (
            'rules_dir = ".claude/rules"',
            (
                "cfg.toml: 'rules_dir' in [agents] was removed in 0.3: .claude/rules is checked automatically. "
                "Delete the key; add strict = true to keep requiring 'paths' in every rule."
            ),
        ),
        (
            'rules_dir = ".claude/rules"\nskills_dir = "skills"',
            (
                "cfg.toml: 'rules_dir' in [agents] was removed in 0.3: .claude/rules is checked automatically. "
                "Delete the key; add strict = true to keep requiring 'paths' in every rule."
            ),
        ),
        (
            'skills_dir = ".claude/skills"',
            (
                "cfg.toml: 'skills_dir' in [agents] was removed in 0.3: .claude/skills is checked automatically. "
                "Delete the key; add strict = true to keep requiring a SKILL.md with a matching name in every "
                "skill directory."
            ),
        ),
        (
            'skills_dir = ".github/skills/"',
            (
                "cfg.toml: 'skills_dir' in [agents] was removed in 0.3: .github/skills is checked automatically. "
                "Delete the key; add strict = true to keep requiring a SKILL.md with a matching name in every "
                "skill directory."
            ),
        ),
        (
            'skills_dir = ".agents/skills"',
            (
                "cfg.toml: 'skills_dir' in [agents] was removed in 0.3: .agents/skills is checked automatically. "
                "Delete the key; add strict = true to keep requiring a SKILL.md with a matching name in every "
                "skill directory."
            ),
        ),
        (
            'skills_dir = "skills"',
            "cfg.toml: 'skills_dir' in [agents] was removed in 0.3: use skill_dirs = [\"skills\"].",
        ),
    ],
    ids=["rules-dir", "rules-dir-first", "claude-skills", "github-skills", "agents-skills", "other"],
)
def test_the_removed_agents_keys_say_what_to_do(table: str, expected: str) -> None:
    assert error_of(f"{MINIMAL_CONFIG}\n[agents]\n{table}\n") == expected


@pytest.mark.parametrize(
    ("table", "expected"),
    [
        (
            'skill_dirs = [".claude/skills"]',
            "cfg.toml: 'skill_dirs' in [agents]: .claude/skills is checked automatically; remove it from the list",
        ),
        (
            'skill_dirs = ["skills", ".agents/skills/"]',
            "cfg.toml: 'skill_dirs' in [agents]: .agents/skills is checked automatically; remove it from the list",
        ),
        ('skill_dirs = "skills"', "cfg.toml: 'skill_dirs' in [agents] must be a list of non-empty strings"),
        ('skill_dirs = ["../skills"]', "cfg.toml: 'skill_dirs' in [agents] must be a repository-relative path"),
        ('strict = "yes"', "cfg.toml: 'strict' in [agents] must be true or false"),
        ("colour = 1", "cfg.toml: unknown key 'colour' in [agents]"),
        ('tools = "both"', "cfg.toml: invalid value for 'tools' in [agents]: 'both' is not one of mcp, cli"),
        ("tools = true", "cfg.toml: invalid value for 'tools' in [agents]: True is not one of mcp, cli"),
    ],
    ids=[
        "conventional-root",
        "conventional-root-with-slash",
        "string",
        "outside",
        "strict-type",
        "unknown-key",
        "tools-value",
        "tools-type",
    ],
)
def test_invalid_agents_values_name_the_key_and_the_file(table: str, expected: str) -> None:
    assert error_of(f"{MINIMAL_CONFIG}\n[agents]\n{table}\n").startswith(expected)


def test_agents_skill_dirs_count_a_directory_once() -> None:
    cfg = parse(MINIMAL_CONFIG + '\n[agents]\nskill_dirs = ["skills", "skills/", "./skills"]\n')
    assert cfg.agents == config.AgentsConfig(("skills",))


@pytest.mark.parametrize("root", [".", "./"])
def test_agents_skill_dirs_reject_the_repository_root(root: str) -> None:
    assert error_of(f'{MINIMAL_CONFIG}\n[agents]\nskill_dirs = ["{root}"]\n') == (
        "cfg.toml: 'skill_dirs' in [agents]: '.' is the repository root; list the directory holding the skills"
    )


NOTHING = (
    "cfg.toml: the config configures nothing: add at least one of [backend], [frontend], [docs], [agents] "
    "or [[registries]]"
)


@pytest.mark.parametrize(
    ("text", "tables"),
    [
        (BACKEND_ONLY_CONFIG, ("backend", "docs")),
        (FRONTEND_ONLY_CONFIG, ("frontend", "docs")),
        (DOCS_ONLY_CONFIG, ("docs",)),
        ("[agents]\n", ("agents",)),
    ],
    ids=["backend-only", "frontend-only", "docs-only", "agents-only"],
)
def test_a_partial_config_parses(text: str, tables: tuple[str, ...]) -> None:
    cfg = parse(text)
    assert cfg.tables == tables
    assert cfg.display == "cfg.toml"


@pytest.mark.parametrize("text", ["", '[symbols]\nprimary_prefixes = ["src/"]\n'], ids=["empty", "symbols-only"])
def test_a_config_must_configure_something(text: str) -> None:
    assert error_of(text) == NOTHING


def test_an_unknown_key_is_named_before_an_empty_config() -> None:
    assert error_of("colour = 1\n") == "cfg.toml: unknown key 'colour' in the config"


def test_each_accessor_names_the_table_it_lacks() -> None:
    cfg = parse(DOCS_ONLY_CONFIG)
    for accessor, tables in (
        (cfg.require_backend, ("backend",)),
        (cfg.require_frontend, ("frontend",)),
        (cfg.require_capture, ("backend",)),
    ):
        with pytest.raises(config.NotConfigured) as caught:
            accessor()
        assert (caught.value.tables, caught.value.config) == (tables, "cfg.toml")
    assert cfg.require_docs() is cfg.docs
    with pytest.raises(config.NotConfigured) as caught:
        parse(BACKEND_ONLY_CONFIG).require_capture()
    assert caught.value.tables == ("backend.capture",)
    with pytest.raises(config.NotConfigured) as caught:
        parse(FRONTEND_ONLY_CONFIG.split("[docs]")[0]).require_docs()
    assert caught.value.tables == ("docs",)


def test_require_names_every_missing_table_in_order() -> None:
    cfg = parse(DOCS_ONLY_CONFIG)
    assert cfg.missing("backend", "docs", "frontend", "backend.capture") == ("backend", "frontend")
    assert cfg.missing("backend.capture") == ("backend",)
    assert parse(BACKEND_ONLY_CONFIG).missing("backend.capture") == ("backend.capture",)
    assert cfg.missing("frontend.clients") == ("frontend",)
    assert parse(MINIMAL_CONFIG).missing("backend", "frontend", "frontend.clients") == ("frontend.clients",)
    assert parse(FULL_CONFIG).missing("frontend.clients") == ()
    assert config.table_names(("frontend", "frontend.clients"), "or") == "[frontend] or [[frontend.clients]]"
    with pytest.raises(config.NotConfigured) as caught:
        cfg.require("backend", "frontend")
    exc = caught.value
    assert str(exc) == "cfg.toml has no [backend] or [frontend] table"
    assert exc.describe("route_match") == (
        "route_match needs the [backend] and [frontend] tables, and cfg.toml has neither. "
        "Fix: add [backend] with root and app; add [frontend] with root and tsconfig."
    )
    assert exc.fields() == {
        "tables": ["backend", "frontend"],
        "config": "cfg.toml",
        "fix": "add [backend] with root and app; add [frontend] with root and tsconfig",
    }


@pytest.mark.os_dependent
@pytest.mark.parametrize(
    ("text", "tables"),
    [
        (DOCS_ONLY_CONFIG, "docs"),
        (BACKEND_ONLY_CONFIG, "backend, docs"),
        (FULL_CONFIG, "backend, frontend, docs, agents"),
        ("[agents]\n", "agents"),
    ],
    ids=["docs-only", "backend-only", "full", "empty-agents-table"],
)
def test_config_check_lists_the_configured_tables(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], text: str, tables: str
) -> None:
    explicit = tmp_path / "explicit.toml"
    explicit.write_text(text, encoding="utf-8")
    create_configured_paths(tmp_path, text)
    assert cli.main(["config-check", "--repo-root", str(tmp_path), "--config", str(explicit)]) == 0
    assert capsys.readouterr().out == f"ok: {explicit.resolve()}\ntables: {tables}\n"


def test_config_check_names_a_configured_path_the_checkout_lacks(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    text = with_section("frontend", 'lockfile = "frontend/bun.lock"')
    repo = git_init(make_repo(tmp_path / "repo", text))
    assert cli.main(["config-check", "--repo-root", str(repo)]) == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err == (
        'stack-intel: .stack-intel/config.toml: frontend.lockfile = "frontend/bun.lock" does not exist in this '
        "checkout; fix the path in the config or add it\n"
    )


def test_config_check_names_every_missing_path_in_the_order_of_the_docs(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = git_init(make_repo(tmp_path / "repo"))
    assert cli.main(["config-check", "--repo-root", str(repo)]) == 1
    assert [line.split(" = ")[0].split(": ")[-1] for line in capsys.readouterr().err.splitlines()] == [
        "backend.lock",
        "frontend.lockfile",
        "frontend.pages.modules",
        "frontend.pages.public_dir",
        "docs.reachability.root",
        "agents.skill_dirs",
        "agents.instruction_map.file",
    ]


def config_check_errors(repo: Path, capsys: pytest.CaptureFixture[str]) -> list[str]:
    code = cli.main(["config-check", "--repo-root", str(repo)])
    err = capsys.readouterr().err.splitlines()
    assert (code == 1) == bool(err)
    return [line.removeprefix("stack-intel: .stack-intel/config.toml: ") for line in err]


DOCS_READMES = (
    '[docs]\nscope = ["docs/**/*.md"]\n\n[docs.reachability]\nroot = "docs/README.md"\ninclude = []\nexclude = []\n'
)


def test_config_check_matches_a_path_in_its_own_letter_case(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    repo = git_init(tmp_path / "repo")
    write(repo / ".stack-intel" / "config.toml", DOCS_READMES)
    write(repo / "docs" / "readme.md", "# Docs\n")
    assert config_check_errors(repo, capsys) == [
        (
            'docs.reachability.root = "docs/README.md" does not exist in this checkout; '
            "fix the path in the config or add it"
        )
    ]


def test_config_check_treats_a_git_ignored_file_as_missing(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    repo = git_init(tmp_path / "repo")
    write(repo / ".stack-intel" / "config.toml", DOCS_READMES)
    write(repo / ".gitignore", "docs/README.md\n")
    write(repo / "docs" / "README.md", "# Docs\n")
    assert config_check_errors(repo, capsys) == [
        (
            'docs.reachability.root = "docs/README.md" does not exist in this checkout; '
            "fix the path in the config or add it"
        )
    ]


def test_config_check_treats_an_empty_directory_as_missing(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    repo = git_init(tmp_path / "repo")
    write(repo / ".stack-intel" / "config.toml", '[agents]\nskill_dirs = ["skills"]\n')
    (repo / "skills").mkdir()
    assert config_check_errors(repo, capsys) == [
        'agents.skill_dirs = "skills" does not exist in this checkout; fix the path in the config or add it'
    ]


def test_config_check_names_a_path_of_the_wrong_kind(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    text = MINIMAL_CONFIG.replace('tsconfig = "frontend/tsconfig.json"', 'tsconfig = "frontend/lib"').replace(
        'root = "backend"', 'root = "backend/.python-version"', 1
    )
    repo = git_init(make_repo(tmp_path / "repo", text))
    assert config_check_errors(repo, capsys) == [
        'backend.root = "backend/.python-version" is a file, not a directory; fix the path in the config',
        'frontend.tsconfig = "frontend/lib" is a directory, not a file; fix the path in the config',
    ]


def test_config_check_accepts_the_repository_root_as_the_backend_root(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    text = MINIMAL_CONFIG.replace('root = "backend"', 'root = "."')
    repo = git_init(make_repo(tmp_path / "repo", text))
    assert config_check_errors(repo, capsys) == []


def test_config_check_names_a_checkout_git_cannot_list(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    hermetic_git(monkeypatch, tmp_path / "home")
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path))
    repo = make_repo(tmp_path / "repo")
    assert cli.main(["config-check", "--repo-root", str(repo)]) == 2
    assert "git" in capsys.readouterr().err


def test_config_check_does_not_need_the_capture_interpreter_to_exist(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    text = MINIMAL_CONFIG + '\n[backend.capture]\npython = ".venv/bin/python"\n'
    repo = git_init(make_repo(tmp_path / "repo", text))
    assert cli.main(["config-check", "--repo-root", str(repo)]) == 0
    assert "ok:" in capsys.readouterr().out


def test_config_check_refuses_a_config_that_configures_nothing(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    empty = tmp_path / "empty.toml"
    empty.write_text("[symbols]\n", encoding="utf-8")
    assert cli.main(["config-check", "--repo-root", str(tmp_path), "--config", str(empty)]) == 1
    assert capsys.readouterr().err == (
        f"stack-intel: {empty}: the config configures nothing: add at least one of [backend], [frontend], "
        "[docs], [agents] or [[registries]]\n"
    )


def test_unread_clients_survive_render_and_parse() -> None:
    text = MINIMAL_CONFIG + '\n[[frontend.unread]]\nclient = "ky"\nfile = "frontend/src/api.ts"\n'
    parsed = parse(text)
    assert parsed.require_frontend().unread == (config.UnreadClient("ky", "frontend/src/api.ts"),)
    assert parse(config_text.render(parsed)) == parsed
    missing = MINIMAL_CONFIG + '\n[[frontend.unread]]\nclient = "ky"\n'
    assert error_of(missing) == "cfg.toml: missing required key 'file' in [[frontend.unread]] #1"
