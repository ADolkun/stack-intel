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
    assert all(not e.is_test for e in plugin.entries[:-1])
    assert plugin.entries[-1].is_test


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
    assert by_key["gamma"].wiring == ()
    assert by_key["gamma"].wiring_count == 0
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
    assert pattern.matches("x-12-y")
    assert pattern.matches("x--y")
    assert not pattern.matches("x-1")
    assert registries.Pattern(("plugin_", None), ("X",)).matches("plugin_"), "a hole may be empty"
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
        (
            f'{tmp_path / "cfg.toml"}: [[registries]] #1 "model": not checked: Model\'s parameters come from '
            "pydantic.BaseModel"
        ),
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


def _scaled(root: Path, n: int, *, loose: bool = False) -> tuple[symbol_resolve.SymbolIndex, repo_modules.RepoModules]:
    files = {"pkg/__init__.py": "", "pkg/spec.py": SPEC}
    files["pkg/names.py"] = "".join(f'N{i} = "k{i}"\n' for i in range(n))
    for i in range(n):
        files[f"pkg/p{i}.py"] = (
            f"from pkg.names import N{i}\nfrom pkg.spec import PluginSpec\n\n"
            f"P{i} = PluginSpec(name=N{i})\nALL{i} = [P{i}]\n"
        )
        if loose:
            # A migration's path is no module name, so the index lists it apart from the modules.
            files[f"alembic/versions/{i:04d}_revision.py"] = f"from pkg.p{i} import P{i}\n\nUSED = [P{i}]\n"
    index = _index(root / f"{n}{'-loose' if loose else ''}", files)
    modules = repo_modules.RepoModules(index, clock=Clock()).load()
    [found] = registries.resolve(index, modules, (PLUGIN,)).registries
    assert len(found.entries) == n
    assert found.unresolved == ()
    return index, modules


@pytest.mark.scaling
def test_resolution_scales_linearly_with_the_bindings(tmp_path: Path) -> None:
    def run(made: tuple[symbol_resolve.SymbolIndex, repo_modules.RepoModules]) -> object:
        index, modules = made
        return registries.resolve(index, modules.load(), (PLUGIN,))

    scaling_check.assert_scales_linearly(lambda n: _scaled(tmp_path, n), run, 150)


@pytest.mark.scaling
def test_resolution_scales_linearly_beside_files_whose_path_is_no_module_name(tmp_path: Path) -> None:
    def run(made: tuple[symbol_resolve.SymbolIndex, repo_modules.RepoModules]) -> object:
        index, modules = made
        return registries.resolve(index, modules.load(), (PLUGIN,))

    scaling_check.assert_scales_linearly(lambda n: _scaled(tmp_path, n, loose=True), run, 150)


# Each binding below was a false entry or a silent drop.
def _found(tmp_path: Path, files: dict[str, str], registry: RegistryConfig = PLUGIN) -> registries.Resolved:
    index = _index(tmp_path, {"pkg/__init__.py": "", "pkg/spec.py": SPEC, **files})
    [found] = _resolve(index, registry)
    return found


def _summary(found: registries.Resolved) -> tuple[list[str | None], list[tuple[int, str]]]:
    return [e.key for e in found.entries], [(u.line, u.reason) for u in found.unresolved]


def test_a_dot_directory_takes_neither_a_module_name_nor_a_class_name_from_the_application(tmp_path: Path) -> None:
    found = _found(
        tmp_path,
        {
            "keys.py": 'A = "a"\n',
            ".claude/hooks/keys.py": 'A = "z"\n',
            ".claude/skills/demo/example.py": "class PluginSpec:\n    pass\n",
            "pkg/p.py": "from keys import A\nfrom pkg.spec import PluginSpec\n\nX = PluginSpec(name=A)\n",
        },
    )
    assert (found.checked.error, _summary(found)) == (None, (["a"], []))


def test_a_key_names_the_single_target_assignment_that_binds_its_string(tmp_path: Path) -> None:
    found = _found(
        tmp_path,
        {
            "pkg/keys.py": """\
            import os
            from typing import Final

            A: Final = "a"
            if os.environ.get("X"):
                B = "b"
            try:
                C = "c"
            except ImportError:
                pass


            class K:
                D = "d"


            E, F = "e", "f"
            G = H = "g"
            I = "i"
            I += "j"
            """,
            "pkg/use.py": """\
            from pkg.keys import A, B, C, E, F, G, H, I, K
            from pkg.spec import PluginSpec

            PA = PluginSpec(name=A)
            PB = PluginSpec(name=B)
            PC = PluginSpec(name=C)
            PD = PluginSpec(name=K.D)
            PE = PluginSpec(name=E)
            PF = PluginSpec(name=F)
            PG = PluginSpec(name=G)
            PH = PluginSpec(name=H)
            PI = PluginSpec(name=I)
            """,
        },
    )
    keys = "pkg/keys.py"
    assert [(e.provider.bound, e.key, e.constant) for e in found.entries] == [
        ("PA", "a", registries.Constant("A", keys, 4)),
        ("PB", "b", registries.Constant("B", keys, 6)),
        ("PC", "c", registries.Constant("C", keys, 8)),
        ("PD", "d", registries.Constant("D", keys, 14)),
        ("PE", "e", None),
        ("PF", "f", None),
        ("PG", "g", None),
        ("PH", "g", None),
    ]
    assert _summary(found)[1] == [(12, "I: augmented assignment")]


def test_a_nested_or_decorated_target_is_read_from_its_own_class(tmp_path: Path) -> None:
    files = {
        "pkg/cls.py": """\
        from pkg.spec import PluginSpec


        class Outer:
            class Spec(PluginSpec):
                pass

            class Inner:
                class Spec(PluginSpec):
                    pass


        def deco(cls):
            return cls


        @deco
        class Decorated(PluginSpec):
            pass


        X = Outer.Spec(name="x")
        Y = Outer.Inner.Spec(name="y")
        Z = Decorated(name="z")
        """
    }
    index = _index(tmp_path, {"pkg/__init__.py": "", "pkg/spec.py": SPEC, **files})
    found = {
        target: (f.checked.note, _summary(f))
        for target in ("pkg.cls:Outer.Spec", "pkg.cls:Outer.Inner.Spec", "pkg.cls:Decorated")
        for f in _resolve(index, RegistryConfig("r", "constructor", target, "name"))
    }
    assert found == {
        "pkg.cls:Outer.Spec": (None, (["x"], [])),
        "pkg.cls:Outer.Inner.Spec": (None, (["y"], [])),
        "pkg.cls:Decorated": ("not checked: Decorated's parameters may come from @deco", (["z"], [])),
    }


def test_a_subclass_init_stands_for_the_key_only_when_it_passes_its_parameter_on(tmp_path: Path) -> None:
    found = _found(
        tmp_path,
        {
            "pkg/subs.py": """\
            from pkg.spec import PluginSpec


            class Upper(PluginSpec):
                def __init__(self, label, name="hidden"):
                    super().__init__(name=label.upper())


            class Renamed(PluginSpec):
                def __init__(self, title):
                    super().__init__(name=title)


            class Spread(PluginSpec):
                def __init__(self, **options):
                    super().__init__(**options)


            A = Upper("x")
            B = Upper(label="y", name="z")
            C = Renamed("renamed")
            D = Spread(name="spread")
            """,
        },
    )
    keys, unresolved = _summary(found)
    assert keys == ["renamed", "spread"]
    reason = "Upper.__init__ passes label.upper() as name, not a parameter of its own"
    assert unresolved == [(19, reason), (20, reason)]


def test_a_helper_parameter_its_body_reassigns_is_unresolved(tmp_path: Path) -> None:
    found = _found(
        tmp_path,
        {
            "pkg/helpers.py": """\
            from pkg.spec import PluginSpec


            def plugin(name):
                name = f"ns.{name}"
                return PluginSpec(name=name)


            X = plugin("x")
            """,
        },
    )
    assert _summary(found) == ([], [(6, "name: parameter of plugin(), assigned in its body")])


def test_an_enum_member_is_no_key_unless_a_str_enum_member_is_the_whole_key(tmp_path: Path) -> None:
    found = _found(
        tmp_path,
        {
            "pkg/kinds.py": """\
            from enum import Enum, StrEnum

            from pkg.spec import PluginSpec


            class Kind(Enum):
                CSV = "csv"


            class Named(StrEnum):
                JSON = "json"


            class Mixed(str, Enum):
                XML = "xml"


            ALIAS = Named.JSON
            A = PluginSpec(name=Kind.CSV)
            B = PluginSpec(name=Named.JSON)
            C = PluginSpec(name=ALIAS)
            D = PluginSpec(name=Mixed.XML)
            E = PluginSpec(name=f"{Mixed.XML}")
            F = PluginSpec(name=f"x-{Named.JSON}")
            """,
        },
    )
    keys, unresolved = _summary(found)
    assert keys == ["json", "json"]
    assert [line for line, _ in unresolved] == [19, 22, 23, 24]
    assert all("is a member of an Enum" in reason for _, reason in unresolved)


KW_ONLY = """\
from dataclasses import dataclass

from somelib import Base


@dataclass(kw_only=True)
class Spec:
    name: str


@dataclass
class Child(Spec):
    extra: str


@dataclass
class Outer(Base):
    name: str


A = Child("e")
B = Child("e", name="n")
C = Outer("p")
D = Outer(name="q")
"""


def test_dataclass_positions_follow_each_class_keyword_only_choice(tmp_path: Path) -> None:
    found = _found(tmp_path / "a", {"pkg/kw.py": KW_ONLY}, RegistryConfig("kw", "constructor", "pkg.kw:Spec", "name"))
    assert _summary(found) == (["n"], [(21, "passes no name")])
    outer = _found(tmp_path / "b", {"pkg/kw.py": KW_ONLY}, RegistryConfig("o", "constructor", "Outer", "name"))
    assert outer.checked.note == "not checked: Outer's fields may come from somelib.Base"
    why = "name may be passed by position, and Outer's fields may come from somelib.Base"
    assert _summary(outer) == (["q"], [(23, why)])


def test_a_key_set_after_construction_is_unresolved(tmp_path: Path) -> None:
    constructor = _found(
        tmp_path / "constructor",
        {
            "pkg/post.py": """\
            from dataclasses import dataclass


            @dataclass
            class Lowered:
                name: str

                def __post_init__(self):
                    self.name = self.name.lower()


            A = Lowered(name="UP")
            """,
        },
        RegistryConfig("post", "constructor", "Lowered", "name"),
    )
    assert _summary(constructor) == ([], [(12, "name is set by Lowered.__post_init__()")])
    protocol = _found(
        tmp_path / "protocol",
        {
            "pkg/proto.py": """\
            from typing import Protocol


            class Exporter(Protocol):
                format: str


            class Meta(type):
                pass


            class Built(metaclass=Meta):
                format = "built"


            class Patched:
                format = "patched"


            class Set:
                format = "set"


            class Plain:
                format = "plain"


            Patched.format = "other"
            setattr(Set, "format", "other")
            """,
        },
        RegistryConfig("proto", "protocol", "Exporter", "format"),
    )
    assert _summary(protocol) == (
        ["plain"],
        [
            (
                12,
                (
                    "may implement Exporter: format: settability depends on metaclass= on Built; Built is built "
                    "through metaclass="
                ),
            ),
            (16, "format is set at pkg/proto.py:28"),
            (20, "setattr() changes it at pkg/proto.py:29"),
        ],
    )


def test_every_call_of_a_recursive_helper_is_unresolved(tmp_path: Path) -> None:
    found = _found(
        tmp_path,
        {
            "pkg/rec.py": """\
            from pkg.spec import PluginSpec


            def rec(n, depth=0):
                if depth:
                    return rec(n + "x", depth - 1)
                return PluginSpec(name=n)


            def ping(n):
                return pong(n)


            def pong(n):
                return ping(n) if n else PluginSpec(name=n)


            def outer(n):
                return rec(n)


            X = rec("r", 1)
            Y = ping("p")
            Z = outer("o")
            """,
        },
    )
    rec, pong = "rec() is a recursive helper", "pong() is a recursive helper"
    via_outer = "outer() reaches the recursive helper rec()"
    via_ping = "ping() reaches the recursive helper pong()"
    assert _summary(found) == (
        [],
        [(6, rec), (11, pong), (15, via_ping), (19, rec), (22, rec), (23, via_ping), (24, via_outer)],
    )


def test_a_class_handed_on_or_built_without_its_name_is_unresolved(tmp_path: Path) -> None:
    found = _found(
        tmp_path,
        {
            "pkg/spec.py": SPEC.replace("    pass\n", "")
            + """
    @classmethod
    def make(cls, n):
        return cls(name=n)

    def copy(self):
        return type(self)(name=self.name)
""",
            "pkg/drops.py": """\
            import dataclasses
            import functools

            from extlib import PluginSpec as Outside
            from pkg.spec import PluginSpec

            P = functools.partial(PluginSpec, name="p")
            Q = [c(name="q") for c in [PluginSpec]]


            def f(cls=PluginSpec):
                return cls(name="r")


            A, B = PluginSpec, int
            R = dataclasses.replace(PluginSpec(name="s"), name="t")
            T = Outside(name="u")
            OK = isinstance(R, PluginSpec) and PluginSpec.__name__
            """,
        },
    )
    handed = "PluginSpec is handed on there, so its calls are not all known"
    assert [e.key for e in found.entries] == ["s"]
    assert [(u.file, u.line, u.reason) for u in found.unresolved] == [
        ("pkg/drops.py", 7, handed),
        ("pkg/drops.py", 8, handed),
        ("pkg/drops.py", 11, handed),
        ("pkg/drops.py", 15, handed),
        (
            "pkg/drops.py",
            16,
            'dataclasses.replace(PluginSpec(name="s"), name="t") may copy an instance with another name',
        ),
        ("pkg/drops.py", 17, "callee is extlib.PluginSpec, outside the repository, which may be the same class"),
        ("pkg/spec.py", 14, "cls(name=n) builds a SubSpec or subclass without naming it"),
        ("pkg/spec.py", 17, "type(self)(name=self.name) builds a SubSpec or subclass without naming it"),
    ]


def test_a_positional_only_key_is_a_parameter_and_an_init_false_field_is_none(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    write(
        tmp_path / "pkg" / "kinds.py",
        textwrap.dedent(
            """\
            from dataclasses import dataclass, field


            class ByPosition:
                def __init__(self, name, /, **options):
                    self.options = options


            @dataclass
            class Hidden:
                name: str = field(init=False, default="n")


            A = ByPosition("p")
            B = ByPosition(name="q")
            """
        ),
    )
    entries = _entry("position", "constructor", "ByPosition", "name") + _entry(
        "hidden", "constructor", "Hidden", "name"
    )
    code, out, err = _config_check(tmp_path, entries + _entry("model", "constructor", "Model", "title"), capsys)
    assert code == 1
    assert err.splitlines() == [
        (
            f'stack-intel: {tmp_path / "cfg.toml"}: [[registries]] #2 "hidden": key "name" is not a parameter of '
            "Hidden (parameters: none)"
        )
    ]
    assert out.splitlines() == [
        (
            f'{tmp_path / "cfg.toml"}: [[registries]] #3 "model": not checked: Model\'s parameters come from '
            "pydantic.BaseModel"
        )
    ]
    index = symbol_resolve.SymbolIndex(tmp_path, ts_facts.FactsCache(tmp_path, _no_toolchain), LAYOUT, clock=Clock())
    [found] = _resolve(index, RegistryConfig("position", "constructor", "ByPosition", "name"))
    assert _summary(found) == (["p"], [(15, "passes no name")])


def _no_toolchain() -> ts_facts.Toolchain:
    raise AssertionError("no TypeScript here")


def test_the_runtime_answers_again_when_the_layout_moves_module_names(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    registry = _entry("plugin", "constructor", "PluginSpec", "name")
    write(root / ".stack-intel" / "config.toml", registry)
    write(root / "backend" / "src" / "pkg" / "__init__.py", "")
    write(root / "backend" / "src" / "pkg" / "spec.py", SPEC)
    write(root / "backend" / "src" / "pkg" / "use.py", 'from pkg.spec import PluginSpec\n\nA = PluginSpec(name="a")\n')
    git_init(root)
    clock = Clock(time.time_ns() + 60 * 1_000_000_000)
    runtime = AnalysisRuntime(
        root, ConfigFile.locate(root), [], clock=clock, analyzers=Analyzers.real(), store=fact_store.NO_STORE
    )
    assert [e.key for e in runtime.registry_lookup().registries[0].entries] == ["a"]
    backend = '[backend]\nroot = "backend"\napp = "src.pkg.use:A"\n'
    write(root / ".stack-intel" / "config.toml", backend + registry, 2000)
    [found] = runtime.registry_lookup().registries
    assert found.entries == ()
    assert [u.reason for u in found.unresolved] == [
        "callee is pkg.spec.PluginSpec, outside the repository, which may be the same class"
    ]


def _one_file(root: Path, n: int) -> tuple[symbol_resolve.SymbolIndex, repo_modules.RepoModules]:
    body = "".join(f'P{i} = PluginSpec(name="k{i}")\nUSE{i} = [P{i}]\n' for i in range(n))
    index = _index(
        root / f"one{n}",
        {"pkg/__init__.py": "", "pkg/spec.py": SPEC, "pkg/all.py": "from pkg.spec import PluginSpec\n\n" + body},
    )
    modules = repo_modules.RepoModules(index, clock=Clock()).load()
    [found] = registries.resolve(index, modules, (PLUGIN,)).registries
    assert len(found.entries) == n
    assert found.unresolved == ()
    return index, modules


@pytest.mark.scaling
def test_resolution_scales_linearly_with_the_calls_in_one_file(tmp_path: Path) -> None:
    def run(made: tuple[symbol_resolve.SymbolIndex, repo_modules.RepoModules]) -> object:
        index, modules = made
        return registries.resolve(index, modules.load(), (PLUGIN,))

    scaling_check.assert_scales_linearly(lambda n: _one_file(tmp_path, n), run, 200)


def test_a_target_in_a_type_expression_is_not_handed_on(tmp_path: Path) -> None:
    found = _found(
        tmp_path,
        {
            "pkg/types.py": """\
            from typing import Callable, TypeAlias, TypeVar, Union, cast

            from pkg.spec import PluginSpec

            T = TypeVar("T", bound=PluginSpec)
            Specs: TypeAlias = dict[str, PluginSpec]
            Make = Callable[[str], PluginSpec]
            Maybe = Union[PluginSpec, None]
            NEW = PluginSpec | None
            type Many = list[PluginSpec | int]


            class Pair(dict[str, PluginSpec]):
                pass


            def get(x: object) -> PluginSpec:
                spec: PluginSpec = cast(PluginSpec, x)
                return spec


            A = PluginSpec(name="a")
            """,
        },
    )
    assert _summary(found) == (["a"], [])


def test_a_target_whose_subclasses_or_raw_methods_are_read_is_handed_on(tmp_path: Path) -> None:
    found = _found(
        tmp_path,
        {
            "pkg/reflect.py": """\
            from pkg.spec import PluginSpec

            KINDS = PluginSpec.__subclasses__()
            RAW = vars(PluginSpec)
            DICT = PluginSpec.__dict__
            NAME = PluginSpec.__name__
            LISTED = [c(name="c") for c in [PluginSpec]]


            def f(cls=PluginSpec):
                return cls(name="d")
            """,
        },
    )
    assert _summary(found)[1] == [(3, HANDED), (4, HANDED), (5, HANDED), (7, HANDED), (10, HANDED)]


HANDED = "PluginSpec is handed on there, so its calls are not all known"


def test_a_subscript_or_union_of_something_other_than_types_hands_the_target_on(tmp_path: Path) -> None:
    found = _found(
        tmp_path,
        {
            "pkg/lookup.py": """\
            from typing import Union

            from pkg.spec import PluginSpec


            class Factories(dict):
                def __getitem__(self, cls):
                    return cls(name="built")


            factories = Factories()
            pipeline = object()
            A = factories[PluginSpec]
            B = Union[PluginSpec, int].__args__[0](name="ua")
            C = dict[str, list[PluginSpec]].__args__
            D = (PluginSpec | None).__args__
            E = pipeline | PluginSpec
            F = factories.get(str)[PluginSpec]
            """,
        },
    )
    assert _summary(found) == ([], [(13, HANDED), (14, HANDED), (15, HANDED), (16, HANDED), (17, HANDED), (18, HANDED)])


def test_annotated_metadata_hands_the_target_on(tmp_path: Path) -> None:
    found = _found(
        tmp_path,
        {
            "pkg/meta.py": """\
            from typing import Annotated

            from pkg.spec import PluginSpec

            Typed = Annotated[PluginSpec, "doc"]
            Meta = Annotated[str, PluginSpec]
            """,
        },
    )
    assert _summary(found) == ([], [(6, HANDED)])


def test_a_key_set_on_an_instance_after_construction_is_unresolved(tmp_path: Path) -> None:
    found = _found(
        tmp_path,
        {
            "pkg/frozen.py": """\
            from dataclasses import dataclass


            @dataclass(frozen=True)
            class Fixed:
                name: str
            """,
            "pkg/made.py": """\
            from pkg.frozen import Fixed
            from pkg.spec import PluginSpec

            F = PluginSpec(name="mutated")
            F.name = "after"
            G = PluginSpec(name="set")
            setattr(G, "name", "after")
            H = PluginSpec(name="other")
            setattr(H, "version", 2)
            I = PluginSpec(name="listed")
            ALL = [I]
            J = PluginSpec(name="raw")
            K = PluginSpec(name="namespace")
            vars(K)["name"] = "after"
            L = PluginSpec(name="kept")
            HOLDER = {"j": J}


            def local():
                s = PluginSpec(name="local")
                s.name = "after"
                return s
            """,
            "pkg/far.py": """\
            from pkg import made

            made.ALL[0].name = "after"
            object.__setattr__(made.HOLDER["j"], "name", "after")
            made.L.__dict__.get("name")
            """,
        },
    )
    keys, unresolved = _summary(found)
    assert keys == ["other", "kept"]
    assert unresolved == [
        (4, "name is set after construction at pkg/made.py:5"),
        (6, "name is set after construction at pkg/made.py:7"),
        (10, "name is set after construction at pkg/far.py:3"),
        (12, "name is set after construction at pkg/far.py:4"),
        (13, "name is set after construction at pkg/made.py:14"),
        (20, "name is set after construction at pkg/made.py:21"),
    ]

    frozen = _found(
        tmp_path / "frozen",
        {
            "pkg/frozen.py": """\
            from dataclasses import dataclass


            @dataclass(frozen=True)
            class Fixed:
                name: str


            A = Fixed(name="kept")
            A.name = "raises"
            B = Fixed(name="bypassed")
            object.__setattr__(B, "name", "after")
            """,
        },
        RegistryConfig("fixed", "constructor", "Fixed", "name"),
    )
    assert _summary(frozen) == (["kept"], [(11, "name is set after construction at pkg/frozen.py:12")])


def test_an_init_or_post_init_that_writes_through_object_setattr_sets_the_key(tmp_path: Path) -> None:
    found = _found(
        tmp_path,
        {
            "pkg/post.py": """\
            from dataclasses import dataclass


            @dataclass(frozen=True)
            class Lowered:
                name: str

                def __post_init__(self):
                    object.__setattr__(self, "name", self.name.lower())


            A = Lowered(name="UP")
            """,
        },
        RegistryConfig("post", "constructor", "Lowered", "name"),
    )
    assert _summary(found) == ([], [(12, "name is set by Lowered.__post_init__()")])


def test_an_instance_of_a_protocol_provider_set_after_construction_is_unresolved(tmp_path: Path) -> None:
    found = _found(
        tmp_path,
        {
            "pkg/proto.py": """\
            from typing import Protocol


            class Exporter(Protocol):
                format: str


            class Csv:
                format = "csv"


            class Json:
                format = "json"


            ONE = Csv()
            ONE.format = "tsv"
            """,
        },
        RegistryConfig("proto", "protocol", "Exporter", "format"),
    )
    assert _summary(found) == (
        ["json"],
        [(8, "format is set on an instance after construction at pkg/proto.py:17")],
    )


def test_writes_through_loops_parameters_and_filled_containers_reach_the_instance(tmp_path: Path) -> None:
    found = _found(
        tmp_path,
        {
            "pkg/hops.py": """\
            from pkg.spec import PluginSpec

            A = PluginSpec(name="looped")
            LOOP = [A]
            for s in LOOP:
                s.name = "after"

            B = PluginSpec(name="appended")
            ITEMS = []
            ITEMS.append(B)
            ITEMS[0].name = "after"

            C = PluginSpec(name="mapped")
            BY_NAME = {}
            BY_NAME["c"] = C
            BY_NAME["c"].name = "after"

            K = PluginSpec(name="configured")


            def configure(s):
                s.name = "after"


            configure(K)
            KEPT = PluginSpec(name="kept")
            """,
        },
    )
    keys, unresolved = _summary(found)
    assert keys == ["kept"]
    assert unresolved == [
        (3, "name is set after construction at pkg/hops.py:6"),
        (8, "name is set after construction at pkg/hops.py:11"),
        (13, "name is set after construction at pkg/hops.py:16"),
        (18, "name is set after construction at pkg/hops.py:22"),
    ]


def test_a_write_on_an_object_that_is_not_followed_is_one_unresolved_row(tmp_path: Path) -> None:
    found = _found(
        tmp_path,
        {
            "pkg/far.py": """\
            from functools import cache

            from pkg.spec import PluginSpec

            A = PluginSpec(name="alpha")


            class Holder:
                def rename(self, spec):
                    spec.name = "after"

                def reset(self):
                    self.current.name = "after"


            def make():
                return PluginSpec(name="made")


            M = make()
            M.name = "after"


            @cache
            def cached():
                return PluginSpec(name="cached")


            N = cached()
            N.name = "after"
            """,
        },
    )
    keys, unresolved = _summary(found)
    assert keys == ["alpha", "cached"], "existing bindings are not flagged wholesale"
    assert unresolved == [
        (
            10,
            (
                "name is set on an object that is not followed (spec is a parameter of Holder.rename(), whose callers "
                "are not followed), which may be any entry"
            ),
        ),
        (
            13,
            (
                "name is set on an object that is not followed (self is a parameter of Holder.reset(), whose callers "
                "are not followed), which may be any entry"
            ),
        ),
        (17, "name is set after construction at pkg/far.py:21"),
        (30, "name is set on an object that is not followed (cached() returns it), which may be any entry"),
    ]
    assert all(u.key is None for u in found.unresolved)
    assert all(u.key is None for u in found.unresolved)


def test_writes_of_the_key_on_unrelated_classes_add_no_rows(tmp_path: Path) -> None:
    unrelated = "".join(
        f"""
        class User{i}:
            def __init__(self, name):
                self.name = name

            def rename(self, name):
                self.name = name


        def rename{i}(user: User{i}):
            user.name = "x"


        def touch{i}(obj):
            obj.name = "y"
        """
        for i in range(20)
    )
    found = _found(
        tmp_path,
        {
            "pkg/users.py": unrelated + "".join(f"\ntouch{i}(load())\n" for i in range(20)),
            "pkg/made.py": (
                f"from pkg.spec import PluginSpec\n\nA = PluginSpec(name='alpha')\n\n{textwrap.dedent(unrelated)}"
            ),
        },
    )
    assert _summary(found) == (["alpha"], [])


def test_a_write_through_a_parameter_is_relevant_where_its_function_is_handed_on(tmp_path: Path) -> None:
    found = _found(
        tmp_path,
        {
            "pkg/plugins.py": 'from pkg.spec import PluginSpec\n\nKEEP = PluginSpec(name="kept")\n',
            "pkg/hooks.py": 'def retitle(obj):\n    obj.name = "retitled"\n',
            "pkg/run.py": """\
            from pkg import plugins
            from pkg.hooks import retitle

            HOOKS = [retitle]
            for h in HOOKS:
                h(plugins.KEEP)
            """,
        },
    )
    assert _summary(found) == (
        ["kept"],
        [
            (
                2,
                (
                    "name is set on an object that is not followed (obj is a parameter of retitle(), whose calls are "
                    "not all known), which may be any entry"
                ),
            )
        ],
    )


def test_a_write_on_what_a_generator_yields_reaches_the_instance(tmp_path: Path) -> None:
    found = _found(
        tmp_path,
        {
            "pkg/gen.py": """\
            from pkg.spec import PluginSpec

            KEPT = PluginSpec(name="kept")


            def gen():
                yield PluginSpec(name="gen")


            def more():
                yield from [PluginSpec(name="more")]


            for g in gen():
                g.name = "v"
            for m in more():
                m.name = "v"
            """,
        },
    )
    assert _summary(found) == (
        ["kept"],
        [
            (7, "name is set after construction at pkg/gen.py:15"),
            (11, "name is set after construction at pkg/gen.py:17"),
        ],
    )


AUDIT_PROTOCOL = """\
    from typing import Protocol

    class Audit(Protocol):
        @property
        def audit_id(self) -> str: ...
        def run(self) -> None: ...
"""
AUDIT = RegistryConfig("audit", "protocol", "Audit", "audit_id")


@pytest.mark.parametrize(
    "test_file",
    [
        'from pkg import fresh\nfrom unittest.mock import patch\n\nwith patch.object(fresh, "OTHER", 1):\n    pass\n',
        "import inspect\nfrom pkg import fresh\n\ninspect.getsource(fresh)\n",
        'from pkg import fresh\n\nfresh.AUDIT_ID = "changed"\n',
    ],
)
def test_what_a_test_file_does_to_a_module_does_not_change_the_id_the_app_reads(tmp_path: Path, test_file: str) -> None:
    files = {
        "pkg/__init__.py": "",
        "pkg/protocol.py": AUDIT_PROTOCOL,
        "pkg/fresh.py": """\
            AUDIT_ID = "freshness"

            class Freshness:
                @property
                def audit_id(self) -> str:
                    return AUDIT_ID
                def run(self) -> None: ...
        """,
        "tests/test_fresh.py": test_file,
    }
    found = _found(tmp_path, files, AUDIT)
    assert _keys(found) == [("pkg/fresh.py", 3, "freshness")]
    assert found.unresolved == ()


def test_an_id_formatted_from_the_instance_is_a_pattern(tmp_path: Path) -> None:
    files = {
        "pkg/__init__.py": "",
        "pkg/protocol.py": AUDIT_PROTOCOL,
        "pkg/dyn.py": """\
            KIND = "size"

            class Dynamic:
                def __init__(self, limit):
                    self.limit = limit
                @property
                def audit_id(self) -> str:
                    return f"{KIND}-{self.limit}"
                def run(self) -> None: ...
        """,
    }
    found = _found(tmp_path, files, AUDIT)
    assert _keys(found) == [("pkg/dyn.py", 3, "pattern size-{self.limit}")]


def test_a_test_file_that_patches_an_id_and_reads_it_is_not_given_the_apps_value(tmp_path: Path) -> None:
    found = _found(
        tmp_path,
        {
            "pkg/consts.py": 'ID = "plain"\n',
            "tests/test_consts.py": """\
                from pkg import consts
                from pkg.spec import PluginSpec

                def test_it(monkeypatch):
                    monkeypatch.setattr(consts, "ID", "changed")
                    PluginSpec(name=consts.ID)
            """,
        },
    )
    assert [e.key for e in found.entries] == []
    assert [u.line for u in found.unresolved] == [6]


def test_only_a_methods_own_instance_is_a_hole(tmp_path: Path) -> None:
    found = _found(
        tmp_path,
        {
            "pkg/a.py": """\
                from pkg.spec import PluginSpec

                class Factory:
                    def make(me):
                        return PluginSpec(name=f"m-{me.kind}")

                def build(self):
                    return PluginSpec(name=f"h-{self.kind}")

                class A:
                    kind = "a"

                X = build(A)
            """,
        },
    )
    assert _keys(found) == [("pkg/a.py", 5, "pattern m-{me.kind}"), ("pkg/a.py", 13, "pattern h-{self.kind}")]


PATCH_TEST = 'from pkg import consts\n\nconsts.ID = "changed"\n'


@pytest.mark.parametrize(
    ("files", "proven"),
    [
        ({"tests/test_patch.py": PATCH_TEST}, True),
        ({"tests/conftest.py": PATCH_TEST}, True),
        ({"tests/support.py": PATCH_TEST, "tests/test_a.py": "from tests import support\n"}, True),
        ({"pkg/ab_test.py": PATCH_TEST}, False),
        ({"tests/support.py": PATCH_TEST, "run.py": "import tests.support\n"}, False),
        (
            {
                "tests/support.py": PATCH_TEST,
                "tests/more.py": "from tests import support\n",
                "run.py": "def go():\n    from tests import more\n",
            },
            False,
        ),
    ],
    ids=["test", "conftest", "imported_by_tests", "test_name_only", "imported_by_app", "imported_through_a_test"],
)
def test_only_a_tests_own_file_is_set_apart(tmp_path: Path, files: dict[str, str], proven: bool) -> None:
    app = "from pkg import consts\nfrom pkg.spec import PluginSpec\n\nX = PluginSpec(name=consts.ID)\n"
    found = _found(tmp_path, {"pkg/consts.py": 'ID = "plain"\n', "pkg/app.py": app, **files})
    assert [e.key for e in found.entries] == (["plain"] if proven else [])


@pytest.mark.parametrize(
    "files",
    [
        {
            "pkg/h.py": "from pkg.spec import PluginSpec\n\ndef plugin(n):\n    return PluginSpec(name=n)\n",
            "tests/test_a.py": """\
                from pkg import consts
                from pkg.h import plugin

                def test_it(monkeypatch):
                    monkeypatch.setattr(consts, "ID", "changed")
                    plugin(consts.ID)
            """,
        },
        {
            "tests/conftest.py": PATCH_TEST,
            "tests/test_a.py": "from pkg import consts\nfrom pkg.spec import PluginSpec\n\nPluginSpec(name=consts.ID)\n",
        },
    ],
    ids=["through_an_app_helper", "patched_by_conftest"],
)
def test_a_binding_of_a_test_is_not_given_the_apps_value(tmp_path: Path, files: dict[str, str]) -> None:
    found = _found(tmp_path, {"pkg/consts.py": 'ID = "plain"\n', **files})
    assert found.entries == ()
    assert found.unresolved


def test_a_nested_functions_first_parameter_is_no_instance(tmp_path: Path) -> None:
    source = """\
        from pkg.spec import PluginSpec

        def outer():
            def inner(x):
                return PluginSpec(name=f"i-{x.kind}")
            return inner(1)
    """
    found = _found(tmp_path, {"pkg/a.py": source})
    assert found.entries == ()
    assert "parameter of outer.inner()" in found.unresolved[0].reason


def _timer(member: str, body: str) -> str:
    return (
        "from typing import Protocol\n\n"
        f"class Timer(Protocol):\n    {member}\n    def ring(self) -> None: ...\n\n"
        "class Sand:\n    label = 'sand'\n    def ring(self) -> None: ...\n\n"
        f"class Water:\n{body}"
    )


_RING = "    def ring(self) -> None: ...\n"
_PROPERTY = "    @property\n    def label(self){}:\n        return 'water'\n"
_SETTABLE = "label: str"
_READ_ONLY = "@property\n    def label(self) -> str: ..."


@pytest.mark.parametrize(
    ("source", "keys"),
    [
        (_timer(_SETTABLE, _PROPERTY.format(" -> str") + _RING), ["sand", "water"]),
        (_timer(_SETTABLE, _PROPERTY.format("") + _RING), ["sand", "water"]),
        (_timer(_READ_ONLY, _PROPERTY.format(" -> str") + _RING), ["sand", "water"]),
        (
            _timer(_SETTABLE, _RING) + "\nclass Base:\n" + _PROPERTY.format(" -> str") + "\nclass Ice(Base):\n" + _RING,
            ["sand", "water"],
        ),
        (_timer(_SETTABLE, _PROPERTY.format(" -> int") + _RING), ["sand"]),
        (_timer(_SETTABLE, _PROPERTY.format(" -> str")), ["sand"]),
        (_timer(_SETTABLE, _PROPERTY.format(" -> str") + "    def ring(self, hard: bool) -> None: ...\n"), ["sand"]),
        (_timer("kind: int\n    label: str", "    kind = 'x'\n" + _PROPERTY.format(" -> str") + _RING), []),
        (_timer(_SETTABLE, "    label = 3\n" + _RING), ["sand"]),
    ],
    ids=[
        "property",
        "unannotated-property",
        "protocol-property",
        "inherited-property",
        "property-of-another-type",
        "without-a-method",
        "with-another-signature",
        "with-another-member-wrong",
        "attribute-of-another-type",
    ],
)
def test_a_key_held_as_a_property_is_provided_where_nothing_else_differs(
    tmp_path: Path, source: str, keys: list[str]
) -> None:
    found = _found(tmp_path, {"pkg/timers.py": source}, RegistryConfig("timer", "protocol", "Timer", "label"))
    assert sorted(e.key for e in found.entries if e.key is not None) == keys


def _toned(declared: str, returned: str) -> str:
    return (
        "from enum import StrEnum\n"
        "from typing import Literal, Protocol\n\n"
        "class Tone(StrEnum):\n    WATER = 'water'\n\n"
        f"class Timer(Protocol):\n    {declared}\n    def ring(self) -> None: ...\n\n"
        f"class Water:\n    @property\n    def label(self){returned}:\n        return 'water'\n"
        "    def ring(self) -> None: ...\n"
    )


_LITERAL = "label: Literal['sand', 'water']"


@pytest.mark.parametrize(
    ("declared", "returned", "listed"),
    [
        (_LITERAL, " -> str", False),
        (_LITERAL, " -> Literal['water']", True),
        (_LITERAL, "", True),
        ("@property\n    def label(self) -> Literal['sand', 'water']: ...", " -> str", False),
        ("label: Tone", " -> str", False),
        ("label: Tone", " -> Tone", True),
        ("label: int", " -> str", False),
        ("label: int", " -> int", True),
        ("label: str | None", " -> str", True),
        ("label: str", " -> 'str'", True),
        ("label: 'str'", " -> str", True),
        ("def label(self) -> str: ...", " -> str", False),
    ],
    ids=[
        "str-for-a-literal",
        "a-literal-of-it",
        "unannotated-for-a-literal",
        "str-for-a-literal-property",
        "str-for-an-enum",
        "the-enum",
        "str-for-an-int",
        "the-int",
        "str-for-an-optional",
        "quoted-return",
        "quoted-declaration",
        "str-for-a-method",
    ],
)
def test_a_property_provides_the_key_only_with_the_type_the_protocol_declares(
    tmp_path: Path, declared: str, returned: str, listed: bool
) -> None:
    found = _found(
        tmp_path, {"pkg/timers.py": _toned(declared, returned)}, RegistryConfig("timer", "protocol", "Timer", "label")
    )
    named = [entry.provider.name for entry in found.entries] + [row.text for row in found.unresolved]
    assert any("Water" in name for name in named) is listed
