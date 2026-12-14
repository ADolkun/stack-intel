"""``registries``: every binding of a ``[[registries]]`` entry is an entry with a proven key or unresolved."""

from __future__ import annotations

import textwrap
import time
from pathlib import Path

import pytest
import scaling_check
from fixture_repo import Clock, git_init, write

from stack_intel import cli, fact_store, registries, repo_modules, symbol_resolve, ts_facts
from stack_intel.analysis_runtime import AnalysisRuntime, Analyzers
from stack_intel.config import ConfigFile, NotConfigured, RegistryConfig

pytestmark = pytest.mark.usefixtures("module_git")

LAYOUT = symbol_resolve.SymbolLayout(None, None, ())
PLUGIN = RegistryConfig("plugin", "constructor", "PluginSpec", "name")
EXPORTER = RegistryConfig("exporter", "protocol", "Exporter", "format")
BUILTIN = "pkg/plugins/builtin.py"
INIT = "pkg/plugins/__init__.py"
EXPORTERS = "pkg/export/exporters.py"

SPEC = """\
from dataclasses import dataclass


@dataclass
class PluginSpec:
    name: str
    version: int = 1


class SubSpec(PluginSpec):
    pass
"""

NAMES = """\
SEARCH = "search"
EXPORT = "export"
JSON = "json"
"""

PLUGINS_INIT = """\
from .names import *
from .spec import PluginSpec


def plugin(name, version=1):
    return PluginSpec(name=name, version=version)


def wrap(n):
    return plugin(n)


def h1(n):
    return PluginSpec(name=n)


def h2(n):
    return h1(n)


def h3(n):
    return h2(n)


def h4(n):
    return h3(n)


class Factory:
    def make(self, n):
        return PluginSpec(name=n)
"""

BUILTIN_PY = """\
import os

from pkg.missing import PluginSpec as Lost
from pkg.plugins import SEARCH, PluginSpec, h3, h4, plugin, wrap
from pkg.plugins.names import EXPORT
from pkg.plugins.spec import SubSpec as Sub

Spec = PluginSpec
FLAG = os.environ.get("FLAG")
if FLAG:
    KIND = "left"
else:
    KIND = "right"

A = PluginSpec(name="alpha")
B = PluginSpec("beta")
C = PluginSpec(**{"name": "gamma"})
D = Spec(name=SEARCH)
E = PluginSpec(name=EXPORT, version=2)
F = plugin("delta")
G = wrap("epsilon")
H = PluginSpec(name=f"{SEARCH}-x")
I = PluginSpec(name=KIND)
J = PluginSpec(name=f"x-{os.getpid()}")
K = Sub(name="kappa")
L = Lost(name="lost")
M = h3("three")
N = h4("four")
REGISTRY = [A, B]
make = plugin


def local():
    n = "zeta"
    return PluginSpec(name=n)


def handlers():
    return [make]
"""

PROTOCOL = """\
from typing import Protocol


class Exporter(Protocol):
    @property
    def format(self) -> str: ...

    def export(self, data: str) -> str: ...
"""

EXPORTERS_PY = """\
from dataclasses import dataclass

from pkg.plugins.names import JSON

from .protocol import Exporter


class JsonExporter:
    format = JSON

    def export(self, data):
        return data


class XmlExporter:
    @property
    def format(self) -> str:
        \"\"\"The format.\"\"\"
        return "xml"

    def export(self, data: str) -> str:
        return data


@dataclass
class CsvExporter:
    format: str = "csv"

    def export(self, data: str) -> str:
        return data


class Custom:
    def __init__(self, fmt: str) -> None:
        self.format = fmt

    def export(self, data: str) -> str:
        return data


class BaseExporter(Exporter):
    def export(self, data: str) -> str:
        return data


class PdfExporter(BaseExporter):
    format = "pdf"


class Odd:
    format = "odd"

    @some_decorator
    def export(self, data: str) -> str:
        return data


EXPORTERS = [CsvExporter(), CsvExporter(format="tsv"), Custom("yaml")]
"""

REPO = {
    "pkg/__init__.py": "",
    INIT: PLUGINS_INIT,
    "pkg/plugins/spec.py": SPEC,
    "pkg/plugins/names.py": NAMES,
    BUILTIN: BUILTIN_PY,
    "pkg/export/__init__.py": "from .exporters import PdfExporter\n\nALL = [PdfExporter()]\n",
    "pkg/export/protocol.py": PROTOCOL,
    EXPORTERS: EXPORTERS_PY,
    "scripts/gen.py": 'from pkg.plugins import PluginSpec\n\nGEN = PluginSpec(name="gen")\n',
    "tools/gen.py": "",
    "tests/test_plugins.py": 'from pkg.plugins import PluginSpec\n\nFAKE = PluginSpec(name="fake")\n',
}


def _index(root: Path, files: dict[str, str]) -> symbol_resolve.SymbolIndex:
    for rel, text in files.items():
        write(root / rel, textwrap.dedent(text))
    git_init(root)

    def no_toolchain() -> ts_facts.Toolchain:
        raise AssertionError("no TypeScript here")

    return symbol_resolve.SymbolIndex(root, ts_facts.FactsCache(root, no_toolchain), LAYOUT, clock=Clock())


def _resolve(index: symbol_resolve.SymbolIndex, *wanted: RegistryConfig) -> list[registries.Resolved]:
    modules = repo_modules.RepoModules(index, clock=Clock()).load()
    return list(registries.resolve(index, modules, wanted).registries)


@pytest.fixture(scope="module")
def answer(tmp_path_factory: pytest.TempPathFactory, module_git: None) -> dict[str, registries.Resolved]:
    index = _index(tmp_path_factory.mktemp("repo"), REPO)
    return {found.checked.registry.name: found for found in _resolve(index, PLUGIN, EXPORTER)}


def _keys(found: registries.Resolved) -> list[tuple[str, int, str]]:
    return [
        (e.provider.file, e.provider.line, e.key if e.key is not None else f"pattern {e.pattern and e.pattern.text}")
        for e in found.entries
    ]


def test_every_constructor_call_is_an_entry_or_unresolved(answer: dict[str, registries.Resolved]) -> None:
    plugin = answer["plugin"]
    assert plugin.checked.error is None
    assert _keys(plugin) == [
        (BUILTIN, 15, "alpha"),
        (BUILTIN, 16, "beta"),
        (BUILTIN, 17, "gamma"),
        (BUILTIN, 18, "search"),
        (BUILTIN, 19, "export"),
        (BUILTIN, 20, "delta"),
        (BUILTIN, 21, "epsilon"),
        (BUILTIN, 22, "search-x"),
        (BUILTIN, 24, "pattern x-{os.getpid()}"),
        (BUILTIN, 25, "kappa"),
        (BUILTIN, 27, "three"),
        (BUILTIN, 35, "zeta"),
        ("tests/test_plugins.py", 3, "fake"),
    ]
    assert [(u.file, u.line, u.reason) for u in plugin.unresolved] == [
        (INIT, 26, "n is a parameter of h4(), past 3 helpers"),
        (INIT, 31, "n is a parameter of Factory.make(), whose callers are not followed"),
        (BUILTIN, 23, 'KIND has 2 values: "right" (pkg/plugins/builtin.py:13), "left" (pkg/plugins/builtin.py:11)'),
        (BUILTIN, 26, "callee not resolved: missing name"),
        (BUILTIN, 39, f"plugin() is handed on at {BUILTIN}:39, so its calls are not all known"),
        (
            "scripts/gen.py",
            0,
            "PluginSpec or SubSpec may be called there: 2 files share the module name (scripts/gen.py, tools/gen.py)",
        ),
    ]
    assert all(not e.is_test for e in plugin.entries[:-1]) and plugin.entries[-1].is_test


def test_a_key_through_a_constant_names_it(answer: dict[str, registries.Resolved]) -> None:
    by_key = {e.key: e for e in answer["plugin"].entries}
    assert by_key["search"].constant == registries.Constant("SEARCH", "pkg/plugins/names.py", 1)
    assert by_key["search"].provider == registries.Provider("call", "Spec", BUILTIN, 18, "D")
    assert by_key["search"].value == registries.Place(BUILTIN, 18, "name=SEARCH")
    assert by_key["export"].constant == registries.Constant("EXPORT", "pkg/plugins/names.py", 2)
    assert by_key["beta"].value.text == '"beta"'
    assert by_key["alpha"].constant is None


def test_a_helper_parameter_is_followed_to_each_call(answer: dict[str, registries.Resolved]) -> None:
    by_key = {e.key: e for e in answer["plugin"].entries}
    assert by_key["delta"].via == (registries.Via("plugin", INIT, 6),)
    assert by_key["delta"].value == registries.Place(BUILTIN, 20, '"delta"')
    assert [v.name for v in by_key["epsilon"].via] == ["wrap", "plugin"]
    assert [(v.name, v.line) for v in by_key["three"].via] == [("h3", 22), ("h2", 18), ("h1", 14)]


def test_wiring_is_one_hop_from_the_provider(answer: dict[str, registries.Resolved]) -> None:
    by_key = {e.key: e for e in answer["plugin"].entries}
    assert by_key["alpha"].wiring == (registries.Place(BUILTIN, 29, "REGISTRY = [A, B]"),)
    assert by_key["gamma"].wiring == () and by_key["gamma"].wiring_count == 0
    assert by_key["zeta"].wiring == (registries.Place(BUILTIN, 35, "return PluginSpec(name=n)"),)
    pdf = next(e for e in answer["exporter"].entries if e.key == "pdf")
    assert pdf.wiring == (registries.Place("pkg/export/__init__.py", 3, "ALL = [PdfExporter()]"),)


def test_protocol_implementers_provide_their_key_member(answer: dict[str, registries.Resolved]) -> None:
    exporter = answer["exporter"]
    assert [(e.provider.kind, e.provider.name, e.key, e.value.text) for e in exporter.entries] == [
        ("class", "XmlExporter", "xml", 'return "xml"'),
        ("class", "PdfExporter", "pdf", 'format = "pdf"'),
        ("call", "CsvExporter", "csv", '"csv"'),
        ("call", "CsvExporter", "tsv", 'format="tsv"'),
        ("call", "Custom", "yaml", '"yaml"'),
    ]
    assert all(e.provider.name != "BaseExporter" for e in exporter.entries), "an abstract base is no provider"
    assert [(u.text, u.key, u.reason) for u in exporter.unresolved] == [
        ("class JsonExporter", "json", "may implement Exporter: format: assigned JSON, which is not read"),
        ("class Odd", "odd", "may implement Exporter: export: decorated by @some_decorator, whose result is not read"),
    ]


def test_a_pattern_matches_a_key_its_holes_can_spell() -> None:
    pattern = registries.Pattern(("x-", None, "-y"), ("pid",))
    assert pattern.text == "x-{pid}-y"
    assert pattern.matches("x-12-y") and not pattern.matches("x--y") and not pattern.matches("x-1")
    place = registries.Place("a.py", 1, "")
    entry = registries.Entry(
        "r", None, pattern, False, registries.Provider("call", "C", "a.py", 1), (), place, None, (), 0
    )
    assert registries.key_match(entry, "x-a.b-y") == "pattern"
    assert registries.key_match(entry, "z") is None


def test_an_unread_class_body_name_or_comprehension_variable_is_unresolved(tmp_path: Path) -> None:
    index = _index(
        tmp_path,
        {
            "pkg/__init__.py": "",
            "pkg/spec.py": SPEC,
            "pkg/use.py": """\
            from pkg.spec import PluginSpec

            n = "module"
            NAMES = [PluginSpec(name=n) for n in ("a", "b")]


            class Holder:
                n = "class"
                spec = PluginSpec(name=n)
            """,
        },
    )
    [found] = _resolve(index, PLUGIN)
    assert found.entries == ()
    assert [(u.line, u.reason) for u in found.unresolved] == [
        (4, "n: a comprehension or lambda variable"),
        (9, "n: a name of the class body"),
    ]


CHECKS = """\
from typing import Protocol

from pydantic import BaseModel


class Exporter(Protocol):
    format: str


class Plain:
    def __init__(self, title: str, **extra: object) -> None:
        self.title = title


class Strict:
    def __init__(self, title: str) -> None:
        self.title = title


class Model(BaseModel):
    title: str
"""


def _config_check(tmp_path: Path, entries: str, capsys: pytest.CaptureFixture[str]) -> tuple[int, str, str]:
    write(tmp_path / "pkg" / "__init__.py", "")
    write(tmp_path / "pkg" / "a.py", CHECKS)
    write(tmp_path / "other" / "__init__.py", "")
    write(tmp_path / "other" / "b.py", "class Strict:\n    pass\n")
    git_init(tmp_path)
    config = write(tmp_path / "cfg.toml", entries)
    code = cli.main(["config-check", "--repo-root", str(tmp_path), "--config", str(config)])
    out, err = capsys.readouterr()
    return code, out, err


def _entry(name: str, kind: str, target: str, key: str) -> str:
    return f'[[registries]]\nname = "{name}"\n{kind} = "{target}"\nkey = "{key}"\n'


def test_config_check_reports_what_each_registry_names(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    entries = "".join(
        [
            _entry("none", "constructor", "Missing", "name"),
            _entry("two", "constructor", "Strict", "title"),
            _entry("plain", "protocol", "pkg.a:Plain", "title"),
            _entry("member", "protocol", "Exporter", "fmt"),
            _entry("param", "constructor", "pkg.a:Strict", "name"),
            _entry("ok", "constructor", "Plain", "anything"),
        ]
    )
    code, out, err = _config_check(tmp_path, entries, capsys)
    assert code == 1
    assert out == ""
    prefix = f"stack-intel: {tmp_path / 'cfg.toml'}: [[registries]]"
    assert err.splitlines() == [
        f'{prefix} #1 "none": constructor "Missing" names no class of the repository',
        f'{prefix} #2 "two": constructor "Strict" names 2 classes (other/b.py:1, pkg/a.py:15); write module:Qualname',
        f'{prefix} #3 "plain": protocol "pkg.a:Plain" is not a Protocol (pkg/a.py:10)',
        f'{prefix} #4 "member": key "fmt" is not a member of Exporter (members: format)',
        f'{prefix} #5 "param": key "name" is not a parameter of Strict (parameters: title)',
    ]


def test_config_check_notes_parameters_it_cannot_read(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    entries = _entry("model", "constructor", "Model", "title") + _entry("exporter", "protocol", "Exporter", "format")
    code, out, err = _config_check(tmp_path, entries, capsys)
    assert (code, err) == (0, "")
    assert out.splitlines()[1:] == [
        "tables: registries",
        f'{tmp_path / "cfg.toml"}: [[registries]] #1 "model": not checked: Model\'s parameters come from pydantic.BaseModel',
    ]


def test_the_runtime_keeps_the_answer_until_a_python_file_changes(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    clock = Clock(time.time_ns() + 60 * 1_000_000_000)
    write(root / ".stack-intel" / "config.toml", "[agents]\n")
    write(root / "pkg" / "__init__.py", "")
    write(root / "pkg" / "spec.py", SPEC)
    write(root / "pkg" / "use.py", 'from pkg.spec import PluginSpec\n\nA = PluginSpec(name="a")\n')
    git_init(root)
    runtime = AnalysisRuntime(
        root, ConfigFile.locate(root), [], clock=clock, analyzers=Analyzers.real(), store=fact_store.NO_STORE
    )
    with pytest.raises(NotConfigured):
        runtime.registry_lookup()
    write(root / ".stack-intel" / "config.toml", _entry("plugin", "constructor", "PluginSpec", "name"), 2000)
    first = runtime.registry_lookup()
    assert [e.key for e in first.registries[0].entries] == ["a"]
    assert runtime.registry_lookup() is first
    write(root / "pkg" / "use.py", 'from pkg.spec import PluginSpec\n\nA = PluginSpec(name="b")\n', 3000)
    assert [e.key for e in runtime.registry_lookup().registries[0].entries] == ["b"]


def _scaled(root: Path, n: int) -> tuple[symbol_resolve.SymbolIndex, repo_modules.RepoModules]:
    files = {"pkg/__init__.py": "", "pkg/spec.py": SPEC}
    files["pkg/names.py"] = "".join(f'N{i} = "k{i}"\n' for i in range(n))
    for i in range(n):
        files[f"pkg/p{i}.py"] = (
            f"from pkg.names import N{i}\nfrom pkg.spec import PluginSpec\n\n"
            f"P{i} = PluginSpec(name=N{i})\nALL{i} = [P{i}]\n"
        )
    index = _index(root / str(n), files)
    modules = repo_modules.RepoModules(index, clock=Clock()).load()
    [found] = registries.resolve(index, modules, (PLUGIN,)).registries
    assert len(found.entries) == n and found.unresolved == ()
    return index, modules


@pytest.mark.scaling
def test_resolution_scales_linearly_with_the_bindings(tmp_path: Path) -> None:
    def run(made: tuple[symbol_resolve.SymbolIndex, repo_modules.RepoModules]) -> object:
        index, modules = made
        return registries.resolve(index, modules.load(), (PLUGIN,))

    scaling_check.assert_scales_linearly(lambda n: _scaled(tmp_path, n), run, 150)
