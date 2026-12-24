"""The Python symbol index without ``[backend]``: every tracked Python file is
indexed and import roots follow ``__init__.py`` chains. A docs-only
``Class.attr`` is ``ok`` when the index defines it and ``unresolved``
otherwise, never ``missing``; with ``[backend]`` the classes under its root
still prove a miss.
"""

from __future__ import annotations

import ast
import collections
import subprocess
from pathlib import Path
from typing import Any

import pytest
from fixture_repo import DOCS_ONLY_CONFIG, hermetic_git, write

from stack_intel import cli, code_words, doc_queries, summary, symbol_resolve, ts_facts, verify
from stack_intel.analysis_runtime import AnalysisRuntime
from stack_intel.config import ConfigFile, NotConfigured, parse_config
from stack_intel.doc_resolvers import class_heads
from stack_intel.provision import find_toolchain
from stack_intel.symbol_row import SymbolRow

DOC = "docs/guide.md"

PACKAGE = {
    "src/plainpkg/__init__.py": "",
    "src/plainpkg/core.py": (
        "class Config:\n"
        "    PRESENT = 1\n"
        "\n"
        "    def run(self):\n"
        "        return self.PRESENT\n"
        "\n"
        "\n"
        "def helper():\n"
        "    return Config()\n"
    ),
}


def make_checkout(root: Path, files: dict[str, str], *, config: str = DOCS_ONLY_CONFIG, doc: str = "") -> Path:
    """A git work tree with the files staged, so they are tracked."""
    for rel, text in {
        ".stack-intel/config.toml": config,
        "docs/README.md": "# Docs\n\n[Guide](guide.md)\n",
        **files,
    }.items():
        write(root / rel, text)
    if doc:
        write(root / DOC, f"# Guide\n\n{doc}\n")
    subprocess.run(["git", "init", "-q"], cwd=root, check=True)
    subprocess.run(["git", "add", "-A"], cwd=root, check=True)
    return root


@pytest.fixture(autouse=True)
def hermetic(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    hermetic_git(monkeypatch, tmp_path / "home")


def runtime_for(repo: Path) -> AnalysisRuntime:
    return AnalysisRuntime(repo, ConfigFile.locate(repo), [])


def symbol_statuses(repo: Path) -> dict[str, str]:
    """The status of every symbol mention in the guide, by its text."""
    report = runtime_for(repo).get_doc_report().report
    return {ref.text: ref.status for ref in report.docs[DOC].references if ref.kind == "symbol"}


def index_over(repo: Path, layout: symbol_resolve.SymbolLayout | None = None) -> symbol_resolve.SymbolIndex:
    config = parse_config((repo / ".stack-intel" / "config.toml").read_text(encoding="utf-8"))
    facts = ts_facts.FactsCache(repo, lambda: find_toolchain(repo))
    return symbol_resolve.SymbolIndex(repo, facts, layout or symbol_resolve.SymbolLayout.from_config(config))


def modules_of(index: symbol_resolve.SymbolIndex) -> dict[str, str]:
    return {source.rel: entry.module for source, entry in index._python_files([])}


# ── Docs-only: defined or unresolved, never missing ──────────────────────


def test_a_docs_only_config_finds_what_a_package_defines_and_leaves_the_rest_unresolved(tmp_path: Path) -> None:
    repo = make_checkout(
        tmp_path / "repo", PACKAGE, doc="`Config.PRESENT`, `Config.run`, `Config.MISSING_KEY` and `helper`."
    )
    assert symbol_statuses(repo) == {
        "Config.PRESENT": "ok",
        "Config.run": "ok",
        "Config.MISSING_KEY": "unresolved",
        "helper": "ok",
    }


def test_doc_check_passes_a_planted_missing_attribute_without_a_backend(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = make_checkout(tmp_path / "repo", PACKAGE, doc="`Config.PRESENT` and `Config.MISSING_KEY`.")
    assert cli.main(["doc-check", "--repo-root", str(repo)]) == 0
    out, err = capsys.readouterr()
    assert out == ""
    assert "INCOMPLETE" not in err


def test_a_placeholder_app_is_not_needed_for_python_symbols(tmp_path: Path) -> None:
    repo = make_checkout(tmp_path / "repo", PACKAGE, doc="`Config.PRESENT`.")
    runtime = runtime_for(repo)
    assert runtime.config().backend is None
    assert [rel for rel, _ in runtime.symbol_index().python_symbols([])] == ["src/plainpkg/core.py"] * 4


PACKAGE_WITHOUT_CONFIG = {"src/plainpkg/__init__.py": "", "src/plainpkg/core.py": "def helper():\n    return 1\n"}


@pytest.mark.parametrize(
    "rel",
    [
        "src/plainpkg/models.py",
        "tests/conftest.py",
        "src/plainpkg/test_helpers.py",
        "examples/demo.py",
        "vendor/lib/__init__.py",
        "tools/loose.py",
    ],
)
def test_a_class_anywhere_defines_what_it_defines_and_leaves_the_rest_unresolved(tmp_path: Path, rel: str) -> None:
    files = {**PACKAGE_WITHOUT_CONFIG, rel: "class Config:\n    DEBUG = True\n"}
    repo = make_checkout(tmp_path / "repo", files, doc="`Config.DEBUG` and `Config.TESTING`.")
    assert symbol_statuses(repo) == {"Config.DEBUG": "ok", "Config.TESTING": "unresolved"}


def test_an_attribute_any_method_assigns_on_its_first_parameter_is_defined(tmp_path: Path) -> None:
    files = {
        **PACKAGE_WITHOUT_CONFIG,
        "src/plainpkg/models.py": (
            "class Settings:\n"
            "    def __init__(self):\n"
            "        self.api_key = None\n"
            "\n"
            "    def load(self):\n"
            "        self.loaded_at = 1\n"
            "        for item in []:\n"
            "            self.last = item\n"
            "\n"
            "\n"
            "class Child(Settings):\n"
            "    own = 1\n"
        ),
    }
    repo = make_checkout(
        tmp_path / "repo",
        files,
        doc="`Settings.api_key`, `Settings.loaded_at`, `Settings.last`, `Settings.nope`, `Child.own`, `Child.api_key`.",
    )
    assert symbol_statuses(repo) == {
        "Settings.api_key": "ok",
        "Settings.loaded_at": "ok",
        "Settings.last": "ok",
        "Settings.nope": "unresolved",
        "Child.own": "ok",
        "Child.api_key": "unresolved",
    }


def test_a_backend_root_makes_every_class_under_it_a_head_and_none_without_one() -> None:
    rows = [
        SymbolRow("Helper", "class", None, "backend/svc/tests/helpers.py", 1, "python"),
        SymbolRow("Loose", "class", None, "tools/x.py", 1, "python"),
    ]
    assert class_heads(rows, "backend/") == {"Helper"}
    assert class_heads(rows, "") == {"Helper", "Loose"}
    assert class_heads(rows, None) == frozenset()


# ── Import roots and module names ────────────────────────────────────────


def test_the_src_layout_names_modules_from_the_package(tmp_path: Path) -> None:
    repo = make_checkout(
        tmp_path / "repo", {**PACKAGE, "src/plainpkg/sub/__init__.py": "", "src/plainpkg/sub/leaf.py": ""}
    )
    assert modules_of(index_over(repo)) == {
        "src/plainpkg/__init__.py": "plainpkg",
        "src/plainpkg/core.py": "plainpkg.core",
        "src/plainpkg/sub/__init__.py": "plainpkg.sub",
        "src/plainpkg/sub/leaf.py": "plainpkg.sub.leaf",
    }


def test_a_directory_without_an_init_file_is_its_own_import_root(tmp_path: Path) -> None:
    files = {"ns/one.py": "", "ns/inner/__init__.py": "", "ns/inner/two.py": "", "top.py": ""}
    repo = make_checkout(tmp_path / "repo", files)
    assert modules_of(index_over(repo)) == {
        "ns/one.py": "one",
        "ns/inner/__init__.py": "inner",
        "ns/inner/two.py": "inner.two",
        "top.py": "top",
    }


def test_a_repository_that_is_itself_a_package_names_modules_from_its_root(tmp_path: Path) -> None:
    repo = make_checkout(tmp_path / "repo", {"__init__.py": "", "mod.py": "", "sub/__init__.py": "", "sub/leaf.py": ""})
    assert modules_of(index_over(repo)) == {
        "__init__.py": "__init__.py",
        "mod.py": "mod",
        "sub/__init__.py": "sub",
        "sub/leaf.py": "sub.leaf",
    }


def test_a_backend_root_wins_for_the_files_under_it(tmp_path: Path) -> None:
    files = {
        "backend/svc/__init__.py": "",
        "backend/svc/m.py": "",
        "backend/tool.py": "",
        "other/pkg/__init__.py": "",
        "other/pkg/n.py": "",
    }
    repo = make_checkout(tmp_path / "repo", files)
    layout = symbol_resolve.SymbolLayout("backend", None, ())
    assert modules_of(index_over(repo, layout)) == {
        "backend/svc/__init__.py": "svc",
        "backend/svc/m.py": "svc.m",
        "backend/tool.py": "tool",
        "other/pkg/__init__.py": "pkg",
        "other/pkg/n.py": "pkg.n",
    }


def test_adding_an_init_file_renames_the_modules_below_it(tmp_path: Path) -> None:
    repo = make_checkout(tmp_path / "repo", {"lib/mod.py": "class A:\n    pass\n"})
    index = index_over(repo)
    assert modules_of(index) == {"lib/mod.py": "mod"}
    write(repo / "lib" / "__init__.py", "")
    subprocess.run(["git", "add", "-A"], cwd=repo, check=True)
    assert modules_of(index) == {"lib/__init__.py": "lib", "lib/mod.py": "lib.mod"}


def test_a_module_name_follows_the_listing_and_is_forgotten_with_its_file(tmp_path: Path) -> None:
    """Module names are kept by path and import root: one call after another, an ``__init__.py``
    git stops listing renames the module back, and a deleted file's name is not kept.
    """
    repo = make_checkout(tmp_path / "repo", {"lib/__init__.py": "", "lib/mod.py": "", "lib/gone.py": ""})
    index = index_over(repo)
    assert modules_of(index) == {"lib/__init__.py": "lib", "lib/mod.py": "lib.mod", "lib/gone.py": "lib.gone"}
    (repo / "lib" / "gone.py").unlink()
    subprocess.run(["git", "rm", "-q", "--cached", "lib/__init__.py", "lib/gone.py"], cwd=repo, check=True)
    write(repo / ".gitignore", "lib/__init__.py\n")
    assert modules_of(index) == {"lib/mod.py": "mod"}
    assert {Path(path).name for path, _, _ in index._modules.values()} == {"mod.py"}


# ── symbol_resolve without [backend] ─────────────────────────────────────


def test_the_backend_side_answers_without_a_backend_table(tmp_path: Path) -> None:
    files = {**PACKAGE, "tools/other.py": "class Config:\n    pass\n"}
    runtime = runtime_for(make_checkout(tmp_path / "repo", files))
    found = runtime.resolve_symbol("Config", side="backend", kind=None, file_hint=None)
    assert [(c.file, c.score) for c in found.candidates] == [
        ("tools/other.py", 0.4),
        ("src/plainpkg/core.py", 0.4),
    ]
    assert found.complete


def test_both_sides_without_a_frontend_search_python_and_say_so(tmp_path: Path) -> None:
    runtime = runtime_for(make_checkout(tmp_path / "repo", PACKAGE))
    found = runtime.resolve_symbol("Config", side="both", kind="class", file_hint=None)
    assert [c.file for c in found.candidates] == ["src/plainpkg/core.py"]
    assert [p.kind for p in found.problems] == ["not_configured"]
    assert found.complete


def test_the_frontend_side_still_needs_its_table(tmp_path: Path) -> None:
    runtime = runtime_for(make_checkout(tmp_path / "repo", PACKAGE))
    with pytest.raises(NotConfigured):
        runtime.symbol_side("frontend")


def test_primary_prefixes_rank_first_without_a_backend() -> None:
    layout = symbol_resolve.SymbolLayout(None, None, ("pkg/",))
    assert layout.secondary_prefixes == ("",)

    def scored(file: str) -> float:
        candidate = symbol_resolve.SymbolCandidate(
            name="x", file=file, start_line=1, end_line=1, kind="function", signature="", language="python"
        )
        return symbol_resolve.score_candidate(candidate, None, layout)

    assert (scored("pkg/mod.py"), scored("scripts/tool.py")) == (0.5, 0.4)


# ── verify ───────────────────────────────────────────────────────────────


def test_the_python_index_check_runs_with_a_docs_only_config(tmp_path: Path) -> None:
    runtime = runtime_for(make_checkout(tmp_path / "repo", PACKAGE))
    outcome = next(o for o in verify.verify(runtime, [c for c in verify.CHECKS if c.name == "python-index"]))
    assert (outcome.status, outcome.detail) == ("pass", "2 module-level definitions")


# ── One parse per file ───────────────────────────────────────────────────

PARSE_ONCE_FILES = {
    **PACKAGE,
    "src/plainpkg/sub/__init__.py": "from .leaf import Leaf\n__all__ = ['Leaf']\n",
    "src/plainpkg/sub/leaf.py": "class Leaf:\n    def go(self):\n        self.x = plainpkg.core.helper()\n",
    "tools/cookie.py": "# -*- coding: latin-1 -*-\nNAME = 'caf\xe9'\n",
    "tools/bom.py": "\ufeffBOM = 1\n",
}


@pytest.mark.usefixtures("ctime_follows_mtime")
def test_the_index_and_the_docs_check_parse_each_file_once(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = make_checkout(tmp_path / "repo", PARSE_ONCE_FILES, doc="`Config.PRESENT` and `plainpkg.sub.Leaf`.")
    parses: collections.Counter[str] = collections.Counter()
    real = ast.parse

    def counting(source: str, filename: str = "<unknown>") -> ast.Module:
        parses[filename] += 1
        return real(source, filename)

    monkeypatch.setattr(ast, "parse", counting)
    runtime_for(repo).get_doc_report()
    assert {rel: n for rel, n in parses.items() if rel.endswith(".py")} == dict.fromkeys(PARSE_ONCE_FILES, 1)


@pytest.mark.usefixtures("ctime_follows_mtime")
def test_the_words_the_index_hands_over_are_the_ones_the_docs_check_would_read(tmp_path: Path) -> None:
    repo = make_checkout(tmp_path / "repo", PARSE_ONCE_FILES, doc="`Config.PRESENT`.")
    runtime = runtime_for(repo)
    runtime.get_doc_report()
    doc_index = runtime._doc_index_cache()
    for rel in PARSE_ONCE_FILES:
        expected, _ = code_words.code_words_from_bytes(rel, (repo / rel).read_bytes())
        assert doc_index._words[rel].value == expected, rel
    init = "src/plainpkg/sub/__init__.py"
    assert (
        doc_index._bindings[init].value == code_words.package_bindings_from_bytes(init, (repo / init).read_bytes())[0]
    )


# ── The other readers of the index ───────────────────────────────────────


def test_a_docs_only_doc_refs_symbol_query_finds_the_definition(tmp_path: Path) -> None:
    repo = make_checkout(tmp_path / "repo", PACKAGE, doc="`Config.PRESENT`.")
    report = runtime_for(repo).get_doc_report().report
    found = doc_queries.doc_refs_lookup(report, symbol="Config.PRESENT", limit=None)
    assert found.not_analyzed is None
    assert found.definitions is not None
    assert [(d["file"], d["line"]) for d in found.definitions.items] == [("src/plainpkg/core.py", 2)]


def test_a_docs_only_summary_counts_the_python_symbols(tmp_path: Path) -> None:
    text, failed = summary.summarize(runtime_for(make_checkout(tmp_path / "repo", PACKAGE, doc="`Config`.")))
    assert not failed
    assert "### Python symbols\n\n| Metric | Value |\n| --- | --- |\n| Python symbols | 4 (" in text


# ── Heads under the backend root ─────────────────────────────────────────

BACKEND_CONFIG = """\
[backend]
root = "backend"
package = "service_backend"
app = "service_backend.main:app"

[docs]
scope = ["docs/**/*.md"]
"""

BACKEND_FILES = {
    "backend/service_backend/__init__.py": "",
    "backend/service_backend/main.py": "from fastapi import FastAPI\n\napp = FastAPI()\n",
    "backend/service_backend/settings.py": (
        "from pydantic_settings import BaseSettings\n\n\n"
        "class Settings(BaseSettings):\n    PRESENT: str = ''\n\n\n"
        "class Proxy:\n    def __getattr__(self, name):\n        return name\n"
    ),
    "backend/service_backend/tests/helpers.py": "class Helper(dict):\n    pass\n",
    "tools/pkg/__init__.py": "",
    "tools/pkg/job.py": "class Job(dict):\n    pass\n\n\nclass Plain:\n    pass\n",
}


def test_with_a_backend_only_classes_under_its_root_are_heads(tmp_path: Path) -> None:
    repo = make_checkout(
        tmp_path / "repo",
        BACKEND_FILES,
        config=BACKEND_CONFIG,
        doc="`Settings.PRESENT`, `Settings.MISSING`, `Helper.MISSING` and `Proxy.MISSING`; "
        "outside it `Job.MISSING` and `Plain.MISSING`.",
    )
    assert symbol_statuses(repo) == {
        "Settings.PRESENT": "ok",
        "Settings.MISSING": "missing",
        "Helper.MISSING": "missing",
        "Proxy.MISSING": "missing",
        "Job.MISSING": "unresolved",
        "Plain.MISSING": "unresolved",
    }


def test_a_package_class_outside_the_backend_root_never_turns_unresolved_into_missing(tmp_path: Path) -> None:
    files = {
        **BACKEND_FILES,
        "tools/helper/__init__.py": "",
        "tools/helper/conf.py": "class Settings:\n    LOCAL = 1\n",
    }
    files["backend/service_backend/store.py"] = (
        "class Store:\n    def __init__(self):\n        self.a = 1\n    def open(self):\n        self.conn = 2\n"
    )
    del files["backend/service_backend/settings.py"]
    repo = make_checkout(
        tmp_path / "repo",
        files,
        config=BACKEND_CONFIG,
        doc="`Store.a`, `Store.conn`, `Store.nope`, `Settings.LOCAL`, `Settings.model_config`, `Settings.__name__`.",
    )
    assert symbol_statuses(repo) == {
        "Store.a": "ok",
        "Store.conn": "ok",
        "Store.nope": "missing",
        "Settings.LOCAL": "ok",
        "Settings.model_config": "unresolved",
        "Settings.__name__": "unresolved",
    }


# ── Classes whose attributes the index cannot list ───────────────────────

ADVERSARIAL_SHAPES = """\
import collections


class Meta(type):
    def __new__(mcs, name, bases, ns):
        ns["injected"] = 1
        return super().__new__(mcs, name, bases, ns)

    def __getattr__(cls, name):
        return name


class WithMeta(metaclass=Meta):
    plain = 1


class NamedBase(collections.namedtuple("NamedBase", "alpha beta")):
    pass


def make_base():
    class B:
        from_factory = 1
    return B


class FromFactory(make_base()):
    pass


def add_registry(cls):
    cls.registry = {}
    return cls


@add_registry
class Decorated:
    pass


def attach(cls):
    setattr(cls, "attached", 1)
    return cls


@attach
class Attached:
    pass


class Slotted:
    __slots__ = ("slot_a", "slot_b")

    def __init__(self, a):
        object.__setattr__(self, "slot_a", a)


class SetattrLoop:
    def __init__(self, **kw):
        for k, v in kw.items():
            setattr(self, k, v)


class Later:
    pass


Later.patched_module_level = 1
setattr(Later, "patched_setattr", 2)


class Nested:
    def __init__(self):
        def helper():
            self.inner_set = 1
        helper()


class Plain:
    def __init__(self):
        self.x = 1


class Props:
    @property
    def size(self):
        return 1


class PosOnly:
    def __init__(self, /, v):
        self.posonly_attr = v


class DunderUser:
    pass


class Unpack:
    def __init__(self):
        (self.ua, self.ub) = (1, 2)
        for self.loop_var in range(2):
            pass


class Outer:
    class Inner:
        def __init__(self):
            self.deep = 1


class Ann:
    only_annotated: int


class VarsUpdate:
    def __init__(self, cfg):
        self.__dict__.update(cfg)


class DictWriter:
    def fill(self, key):
        self.__dict__[key] = 1


class Getter:
    def __getattribute__(self, name):
        return name


try:
    from _speedups import Fast
except ImportError:
    class Fast:
        pure = 1

if True:
    class Maybe:
        pass
"""

ADVERSARIAL_MENTIONS = [
    "WithMeta.injected", "WithMeta.anything_dynamic", "NamedBase.alpha", "FromFactory.from_factory",
    "Decorated.registry", "Attached.attached", "Slotted.slot_a", "Slotted.slot_b", "SetattrLoop.foo",
    "Later.patched_module_level", "Later.patched_setattr", "Nested.inner_set", "Plain.x", "Plain.shadow",
    "Props.size", "PosOnly.posonly_attr", "DunderUser.__name__", "DunderUser.__init__", "DunderUser.__dict__",
    "DunderUser.mro", "DunderUser.__module__", "Unpack.ua", "Unpack.loop_var", "Outer.Inner.deep", "Inner.deep",
    "Ann.only_annotated", "VarsUpdate.anything", "DictWriter.anything", "Getter.anything", "Fast.speedup_only",
    "Maybe.anything", "Public.reex", "Reexported.reex", "SrcThing.configured",
]  # fmt: skip

ADVERSARIAL_FILES = {
    "pkg/__init__.py": "from .reexp import Reexported as Public\n",
    "pkg/sub/__init__.py": "",
    "src/srcpkg/__init__.py": "",
    "pkg/shapes.py": ADVERSARIAL_SHAPES,
    "pkg/reexp.py": "class Reexported:\n    def __init__(self):\n        self.reex = 1\n",
    "src/srcpkg/mod.py": "class SrcThing:\n    def setup(self):\n        self.configured = True\n",
    "tests/conftest.py": "class Plain:\n    shadow = 1\n",
}


def test_no_shape_that_adds_attributes_out_of_sight_is_ever_missing(tmp_path: Path) -> None:
    doc = "\n".join(f"- `{mention}`" for mention in ADVERSARIAL_MENTIONS)
    statuses = symbol_statuses(make_checkout(tmp_path / "repo", ADVERSARIAL_FILES, doc=doc))
    assert set(statuses) == set(ADVERSARIAL_MENTIONS)
    assert {mention for mention, status in statuses.items() if status == "missing"} == set()


def test_what_the_index_can_see_in_those_shapes_is_defined(tmp_path: Path) -> None:
    doc = "`Plain.x` `Nested.inner_set` `PosOnly.posonly_attr` `Unpack.loop_var` `Props.size` and `Props.nope`."
    repo = make_checkout(tmp_path / "repo", ADVERSARIAL_FILES, doc=doc)
    assert symbol_statuses(repo) == {
        "Plain.x": "ok",
        "Nested.inner_set": "ok",
        "PosOnly.posonly_attr": "ok",
        "Unpack.loop_var": "ok",
        "Props.size": "ok",
        "Props.nope": "unresolved",
    }


def test_a_class_has_the_members_of_object_and_type_and_of_its_namespace_but_no_other_dunder(tmp_path: Path) -> None:
    doc = (
        "`Config.__name__`, `Config.mro`, `Config.__firstlineno__`, `Config.__static_attributes__`,"
        " `Config.__weakref__`, `Config.__annotate__`, `Config.__enter__`, `Config.__bogus__` and `Config.nope`."
    )
    expected = {
        "Config.__name__": "ok",
        "Config.mro": "ok",
        "Config.__firstlineno__": "ok",
        "Config.__static_attributes__": "ok",
        "Config.__weakref__": "ok",
        "Config.__annotate__": "ok",
        "Config.__enter__": "unresolved",
        "Config.__bogus__": "unresolved",
    }
    docs_only = make_checkout(tmp_path / "docs-only", PACKAGE, doc=doc)
    assert symbol_statuses(docs_only) == {**expected, "Config.nope": "unresolved"}
    files = {**BACKEND_FILES, "backend/service_backend/config.py": PACKAGE["src/plainpkg/core.py"]}
    backend = make_checkout(tmp_path / "backend", files, config=BACKEND_CONFIG, doc=doc)
    assert symbol_statuses(backend) == {**expected, "Config.nope": "missing"}


def test_a_file_that_does_not_parse_is_read_once_until_it_changes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = make_checkout(tmp_path / "repo", {**PACKAGE, "tools/broken.py": "def (:\n"})
    runtime = runtime_for(repo)
    index = runtime.symbol_index()
    builds: list[str] = []
    real = symbol_resolve._index_python_file

    def counting(source: symbol_resolve.SourceFile, **kwargs: Any) -> symbol_resolve._Indexed:
        builds.append(source.rel)
        return real(source, **kwargs)

    monkeypatch.setattr(symbol_resolve, "_index_python_file", counting)
    for _ in range(3):
        index.python_universe([])
        index.python_symbols([])
    assert builds.count("tools/broken.py") == 1


# ── Attributes set out of the index's sight ─────────────────────────────

OUT_OF_SIGHT = """\
class Factory:
    @classmethod
    def create(cls):
        obj = cls()
        obj.made = 1
        return obj


class Single:
    def __new__(cls):
        inst = super().__new__(cls)
        inst.in_new = 1
        return inst


def add_registry(target):
    target.registry = {}
    return target


class Wrapped:
    pass


Wrapped = add_registry(Wrapped)


class Bag:
    pass


def from_dict(data):
    bag = Bag()
    for key, value in data.items():
        setattr(bag, key, value)
    return bag


class DbConfig:
    def __init__(self):
        self.url = "x"


class Settings:
    def __init__(self):
        self.db = DbConfig()


class Outer:
    class Inner(dict):
        pass

    def run(self):
        return 1


class Aliased:
    def __init__(self):
        s = self
        s.via_alias = 1


class ClassLocals:
    locals()["from_locals"] = 1


class External:
    pass


def configure(target: External):
    target.extra = 1


class Mixed:
    pass


Mixed.__bases__ = (dict,)


class Typed:
    pass
"""

OUT_OF_SIGHT_FILES = {
    "pkg/__init__.py": "",
    "pkg/a.py": OUT_OF_SIGHT,
    "pkg/b.py": 'import pkg.a as mod\n\nsetattr(mod.Typed, "via_module", 1)\n',
}

OUT_OF_SIGHT_MENTIONS = [
    "Factory.made", "Single.in_new", "Wrapped.registry", "Bag.anything", "Settings.db.url", "Settings.db",
    "Outer.Inner.keys", "Outer.Inner.__name__", "Outer.run.__doc__", "Aliased.via_alias", "ClassLocals.from_locals",
    "External.extra", "Mixed.keys", "Typed.via_module",
]  # fmt: skip


def test_no_attribute_set_through_a_variable_a_rebinding_or_a_dynamic_write_is_missing(tmp_path: Path) -> None:
    doc = "\n".join(f"- `{mention}`" for mention in OUT_OF_SIGHT_MENTIONS)
    statuses = symbol_statuses(make_checkout(tmp_path / "repo", OUT_OF_SIGHT_FILES, doc=doc))
    assert statuses == dict.fromkeys(OUT_OF_SIGHT_MENTIONS, "unresolved") | {"Settings.db": "ok"}


@pytest.mark.parametrize(
    ("mention", "source"),
    [
        (
            "Box.anything",
            "def load(box, data):\n    d = box.__dict__\n    for k, v in data.items():\n        d[k] = v\n",
        ),
        (
            "Box.anything",
            "def load(box, data):\n    ns = vars(box)\n    for k, v in data.items():\n        ns[k] = v\n",
        ),
        (
            "Box.anything",
            "def namespace(obj):\n    return obj.__dict__\n\n\ndef load(box, data):\n    namespace(box).update(data)\n",
        ),
        ("Box.anything", 'def load(box, data):\n    getattr(box, "__dict__").update(data)\n'),
        (
            "Box.anything",
            (
                "import operator\n\n\ndef load(box, data):\n"
                "    for k, v in data.items():\n        operator.setitem(box.__dict__, k, v)\n"
            ),
        ),
        ("Box.anything", 'def load(box, data):\n    for k, v in data.items():\n        exec(f"box.{k} = v")\n'),
        ("Box.anything", "def load(box, data):\n    box.__dict__ |= data\n"),
        (
            "Options.log_level",
            (
                "import argparse\n\n\ndef parse(argv):\n    parser = argparse.ArgumentParser()\n"
                '    parser.add_argument("--log-level")\n    return parser.parse_args(argv, namespace=Options())\n'
            ),
        ),
        ("Box.made", "def create():\n    obj = Box()\n    obj.made = 1\n"),
        ("Box.in_new", "def make(cls):\n    inst = object.__new__(cls)\n    inst.in_new = 1\n"),
        ("Box.registry", "def wrap(c):\n    c.registry = {}\n    return c\n\n\nBox = wrap(Box)\n"),
        ("Box.renamed", ""),
        ("Box.PRESENT.real", ""),
        ("Box.Removed", ""),
    ],
)
def test_no_class_attr_shape_is_missing_without_a_backend(tmp_path: Path, mention: str, source: str) -> None:
    owner = mention.split(".", maxsplit=1)[0]
    files = {**PACKAGE_WITHOUT_CONFIG, "src/plainpkg/head.py": f"class {owner}:\n    PRESENT = 1\n\n\n{source}"}
    repo = make_checkout(tmp_path / "repo", files, doc=f"`{mention}`")
    assert cli.main(["doc-check", "--repo-root", str(repo)]) == 0
    assert symbol_statuses(repo) == {mention: "unresolved"}


def test_with_a_backend_a_planted_missing_attribute_fails(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    files = {**BACKEND_FILES, "backend/service_backend/config.py": PACKAGE["src/plainpkg/core.py"]}
    files["backend/service_backend/loader.py"] = "def load(obj, key):\n    setattr(obj, key, 1)\n"
    repo = make_checkout(
        tmp_path / "repo", files, config=BACKEND_CONFIG, doc="`Config.PRESENT`, `Config.MISSING_KEY` and `Config.a.b`."
    )
    assert symbol_statuses(repo) == {"Config.PRESENT": "ok", "Config.MISSING_KEY": "missing", "Config.a.b": "missing"}
    capsys.readouterr()
    assert cli.main(["doc-check", "--repo-root", str(repo)]) == 1
    assert "symbol not found: Config.MISSING_KEY" in capsys.readouterr().out


def test_a_camelcase_attribute_of_any_python_definition_is_unresolved_but_a_module_still_proves_its_names(
    tmp_path: Path,
) -> None:
    files = {
        "pkg/__init__.py": "",
        "pkg/m.py": (
            "class Box:\n    def __init__(self):\n        self.present = 1\n\n\n"
            "class Outer:\n    class Inner:\n        pass\n\n\nAlias = Box\n"
        ),
    }
    mentions = ["pkg.m.Box.RemovedThing", "m.Box.RemovedThing", "Alias.RemovedThing", "Outer.Inner.RemovedThing"]
    doc = "\n".join(f"- `{mention}`" for mention in [*mentions, "pkg.m.Box", "pkg.m.GoneThing"])
    statuses = symbol_statuses(make_checkout(tmp_path / "repo", files, doc=doc))
    assert statuses == {**dict.fromkeys(mentions, "unresolved"), "pkg.m.Box": "ok", "pkg.m.GoneThing": "missing"}
