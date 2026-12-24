"""``[[registries]]``: what the config accepts, each mistake's message, and the caches it leaves alone."""

from __future__ import annotations

from pathlib import Path

import pytest
from fixture_repo import git_init
from mcp_fixtures import FakeAnalyzers, FakeSymbolResult, make_repo, make_runtime, write_config

from stack_intel import cli, config_text
from stack_intel.config import ConfigError, NotConfigured, RegistryConfig, parse_config, table_names

PLUGIN = '[[registries]]\nname = "plugin"\nconstructor = "PluginSpec"\nkey = "name"\n'
TARGET = "a class name (PluginSpec, Outer.Inner) or module:Qualname (pkg.plugins:PluginSpec)"
EXPORTER = '[[registries]]\nname = "exporter"\nprotocol = "pkg.export:Exporter"\nkey = "format"\n'


def error_of(text: str) -> str:
    with pytest.raises(ConfigError) as caught:
        parse_config(text, "cfg.toml")
    return str(caught.value)


def test_a_config_of_registries_alone_is_valid() -> None:
    config = parse_config(PLUGIN + EXPORTER, "cfg.toml")
    assert config.registries == (
        RegistryConfig("plugin", "constructor", "PluginSpec", "name"),
        RegistryConfig("exporter", "protocol", "pkg.export:Exporter", "format"),
    )
    assert config.tables == ("registries",)
    assert config.missing("registries") == ()
    assert config.missing("backend", "registries") == ("backend",)


def test_registries_come_last_among_the_tables() -> None:
    config = parse_config('[agents]\n[docs]\nscope = ["a.md"]\n' + PLUGIN, "cfg.toml")
    assert config.tables == ("docs", "agents", "registries")


def test_a_config_without_registries_is_not_configured_for_them() -> None:
    config = parse_config("[agents]\n", "cfg.toml")
    assert config.registries == ()
    with pytest.raises(NotConfigured) as caught:
        config.require("registries")
    assert caught.value.describe("registry_lookup") == (
        "registry_lookup needs the [[registries]] table, and cfg.toml has none. "
        "Fix: add a [[registries]] entry with name, constructor or protocol, and key."
    )
    assert table_names(("backend", "registries"), "or") == "[backend] or [[registries]]"


def test_an_inline_table_entry_is_an_entry() -> None:
    config = parse_config('registries = [{ name = "p", constructor = "C", key = "k" }]\n', "cfg.toml")
    assert config.registries == (RegistryConfig("p", "constructor", "C", "k"),)


@pytest.mark.parametrize("target", ["PluginSpec", "Outer.Inner", "pkg.plugins:PluginSpec", "pkg:Outer.Inner", "Spéc"])
def test_a_target_is_a_qualname_or_module_and_qualname(target: str) -> None:
    text = f'[[registries]]\nname = "p"\nconstructor = "{target}"\nkey = "name"\n'
    assert parse_config(text, "cfg.toml").registries[0].target == target


@pytest.mark.parametrize("name", ["plugin", "my-plugins_2", "a.b"])
def test_a_name_takes_letters_digits_dashes_underscores_and_dots(name: str) -> None:
    text = f'[[registries]]\nname = "{name}"\nconstructor = "C"\nkey = "k"\n'
    assert parse_config(text, "cfg.toml").registries[0].name == name


def test_a_registry_survives_rendering_and_parsing() -> None:
    config = parse_config("[agents]\n\n" + PLUGIN + "\n" + EXPORTER, "cfg.toml", Path("/repo/cfg.toml"))
    rendered = config_text.render(config)
    assert rendered == "[agents]\n\n" + PLUGIN + "\n" + EXPORTER
    assert parse_config(rendered, "cfg.toml", Path("/repo/cfg.toml")) == config


@pytest.mark.parametrize(
    ("text", "message"),
    [
        (
            '[[registries]]\nconstructor = "C"\nkey = "k"\n',
            "missing required key 'name' in [[registries]] #1",
        ),
        (
            '[[registries]]\nname = "p"\nconstructor = "C"\n',
            "missing required key 'key' in [[registries]] #1",
        ),
        (
            '[[registries]]\nname = "p"\nkey = "k"\n',
            "[[registries]] #1 sets neither of 'constructor' and 'protocol'; set exactly one",
        ),
        (
            '[[registries]]\nname = "p"\nconstructor = "C"\nprotocol = "P"\nkey = "k"\n',
            "[[registries]] #1 sets both of 'constructor' and 'protocol'; set exactly one",
        ),
        (
            PLUGIN + PLUGIN.replace("PluginSpec", "Other"),
            "'name' in [[registries]] #2: 'plugin' is already the name of [[registries]] #1",
        ),
        (
            '[[registries]]\nname = "my plugin"\nconstructor = "C"\nkey = "k"\n',
            "'name' in [[registries]] #1 must be letters, digits, '-', '_' and '.', not 'my plugin'",
        ),
        (
            '[[registries]]\nname = "p"\nconstructor = "C"\nkey = "plugin-name"\n',
            "'key' in [[registries]] #1 must be a Python identifier, not 'plugin-name'",
        ),
        (
            '[[registries]]\nname = "p"\nconstructor = "C"\nkey = "class"\n',
            "'key' in [[registries]] #1 must be a Python identifier, not 'class'",
        ),
        (
            '[[registries]]\nname = "p"\nprotocol = "pkg:mod:Exporter"\nkey = "k"\n',
            f"'protocol' in [[registries]] #1 must be {TARGET}, not 'pkg:mod:Exporter'",
        ),
        (
            '[[registries]]\nname = "p"\nconstructor = "pkg/plugins.Spec"\nkey = "k"\n',
            f"'constructor' in [[registries]] #1 must be {TARGET}, not 'pkg/plugins.Spec'",
        ),
        (
            '[[registries]]\nname = "p"\nconstructor = "PluginSpec()"\nkey = "k"\n',
            f"'constructor' in [[registries]] #1 must be {TARGET}, not 'PluginSpec()'",
        ),
        (
            '[[registries]]\nname = "p"\nconstructor = ""\nkey = "k"\n',
            "'constructor' in [[registries]] #1 must be a non-empty string",
        ),
        (
            PLUGIN + 'paths = ["src"]\n',
            "unknown key 'paths' in [[registries]] #1 (it takes name, constructor, protocol, key)",
        ),
        (
            '[registries]\nname = "p"\n',
            "'registries' in the config must be an array of tables",
        ),
        (
            PLUGIN + PLUGIN.replace('"plugin"', '"Plugin"'),
            "'name' in [[registries]] #2: 'Plugin' differs only in case from 'plugin', the name of [[registries]] #1",
        ),
        (
            '[[registries]]\nname = "p"\nconstructor = "pkg.class:Spec"\nkey = "k"\n',
            f"'constructor' in [[registries]] #1 must be {TARGET}, not 'pkg.class:Spec'",
        ),
        (
            '[[registries]]\nname = "p"\nprotocol = "Outer.None"\nkey = "k"\n',
            f"'protocol' in [[registries]] #1 must be {TARGET}, not 'Outer.None'",
        ),
        (
            '[[registries]]\nname = "p"\nconstructor = "C"\nkey = "\ufb01le"\n',
            "'key' in [[registries]] #1 must be NFKC-normal, as Python reads identifiers: write 'file', not '\ufb01le'",
        ),
        (
            "registries = []\n",
            (
                "the config configures nothing: add at least one of [backend], [frontend], [docs], [agents] "
                "or [[registries]]"
            ),
        ),
        (
            'registries = [{ name = "p", constructor = "C", key = "k", extra = 1 }]\n',
            "unknown key 'extra' in [[registries]] #1 (it takes name, constructor, protocol, key)",
        ),
        (
            '[[registries]]\nname = 5\nconstructor = "C"\nkey = "k"\n',
            "'name' in [[registries]] #1 must be a non-empty string",
        ),
    ],
    ids=[
        "no-name",
        "no-key",
        "neither-target",
        "both-targets",
        "duplicate-name",
        "bad-name",
        "key-not-identifier",
        "key-is-keyword",
        "two-colons",
        "slash-in-target",
        "call-as-target",
        "empty-target",
        "unknown-key",
        "not-an-array",
        "name-differs-in-case",
        "keyword-in-module",
        "keyword-in-qualname",
        "key-not-nfkc",
        "empty-array-alone",
        "inline-table-unknown-key",
        "name-not-a-string",
    ],
)
def test_each_mistake_names_its_key_and_entry(text: str, message: str) -> None:
    assert error_of(text) == f"cfg.toml: {message}"


@pytest.mark.os_dependent
def test_config_check_lists_registries_among_the_tables(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    (tmp_path / "spec.py").write_text("class PluginSpec:\n    def __init__(self, name: str) -> None: ...\n")
    git_init(tmp_path)
    explicit = tmp_path / "explicit.toml"
    explicit.write_text(PLUGIN, encoding="utf-8")
    assert cli.main(["config-check", "--repo-root", str(tmp_path), "--config", str(explicit)]) == 0
    assert capsys.readouterr().out == f"ok: {explicit.resolve()}\ntables: registries\n"


def test_a_registries_edit_keeps_the_symbol_index(tmp_path: Path) -> None:
    repo = make_repo(tmp_path / "repo")
    fakes = FakeAnalyzers()
    fakes.symbols = FakeSymbolResult([])
    rt = make_runtime(repo, fakes)
    rt.resolve_symbol("X", side="backend", kind=None, file_hint=None)

    text = (repo / ".stack-intel" / "config.toml").read_text(encoding="utf-8")
    write_config(repo, text + "\n" + PLUGIN, 6000)
    rt.resolve_symbol("X", side="backend", kind=None, file_hint=None)
    assert rt.config("symbol_resolve").registries[0].name == "plugin", "the edit was read"
    assert fakes.calls["make_symbol_index"] == 1

    write_config(repo, text.replace('root = "frontend"', 'root = "web"') + "\n" + PLUGIN, 7000)
    rt.resolve_symbol("X", side="backend", kind=None, file_hint=None)
    assert fakes.calls["make_symbol_index"] == 2, "a layout edit still replaces it"
