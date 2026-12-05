"""The Python symbol index without ``[backend]``: every tracked Python file is
indexed, import roots follow ``__init__.py`` chains, and only classes of package
files are tier-A heads, so a generic class elsewhere never makes a doc's
``Class.attr`` ``missing``."""

from __future__ import annotations

import ast
import collections
import subprocess
from pathlib import Path

import pytest
from fixture_repo import DOCS_ONLY_CONFIG, hermetic_git, write

from stack_intel import cli, code_words, doc_queries, summary, symbol_resolve, ts_facts, verify
from stack_intel.analysis_runtime import AnalysisRuntime
from stack_intel.config import ConfigFile, NotConfigured, parse_config
from stack_intel.doc_report import SymbolRow
from stack_intel.doc_resolvers import class_heads
from stack_intel.provision import find_toolchain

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


# ── Proven names ─────────────────────────────────────────────────────────


def test_a_docs_only_config_proves_what_a_package_defines_and_what_it_lacks(tmp_path: Path) -> None:
    repo = make_checkout(
        tmp_path / "repo", PACKAGE, doc="`Config.PRESENT`, `Config.run`, `Config.MISSING_KEY` and `helper`."
    )
    assert symbol_statuses(repo) == {
        "Config.PRESENT": "ok",
        "Config.run": "ok",
        "Config.MISSING_KEY": "missing",
        "helper": "ok",
    }


def test_doc_check_exits_1_on_a_planted_missing_attribute_without_a_backend(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = make_checkout(tmp_path / "repo", PACKAGE, doc="`Config.PRESENT` and `Config.MISSING_KEY`.")
    assert cli.main(["doc-check", "--repo-root", str(repo)]) == 1
    out, err = capsys.readouterr()
    assert out.splitlines() == [
        "docs/guide.md:3: symbol not found: Config.MISSING_KEY (no definition in the symbol index and no use in tracked code)."
        " Fix: remove the mention, or ignore it with a reason in [[docs.ignore]]"
    ]
    assert "INCOMPLETE" not in err


def test_a_placeholder_app_is_not_needed_for_python_symbols(tmp_path: Path) -> None:
    repo = make_checkout(tmp_path / "repo", PACKAGE, doc="`Config.PRESENT`.")
    runtime = runtime_for(repo)
    assert runtime.config().backend is None
    assert [rel for rel, _ in runtime.symbol_index().python_symbols([])] == ["src/plainpkg/core.py"] * 4


# ── Adversarial: classes that are not the repository's own API ───────────


def only_class_in(rel: str, body: str = "    PRESENT = 1\n", header: str = "class Config:") -> dict[str, str]:
    return {**PACKAGE_WITHOUT_CONFIG, rel: f"{header}\n{body}"}


PACKAGE_WITHOUT_CONFIG = {"src/plainpkg/__init__.py": "", "src/plainpkg/core.py": "def helper():\n    return 1\n"}


@pytest.mark.parametrize(
    "rel",
    [
        "tests/conftest.py",
        "tests/test_things.py",
        "src/plainpkg/tests/conftest.py",
        "src/plainpkg/test_helpers.py",
        "examples/demo.py",
        "scripts/tool.py",
        "vendor/lib/__init__.py",
        "third_party/lib/__init__.py",
        "tools/loose.py",
        "e2e/helpers.py",
    ],
)
def test_a_class_outside_the_packages_never_makes_a_doc_attribute_missing(tmp_path: Path, rel: str) -> None:
    files = only_class_in(rel, "    DEBUG = True\n")
    files.setdefault("tests/__init__.py", "")
    repo = make_checkout(tmp_path / "repo", files, doc="`Config.DEBUG` and `Config.TESTING`.")
    assert symbol_statuses(repo) == {"Config.DEBUG": "ok", "Config.TESTING": "unresolved"}


def test_a_conftest_config_leaves_a_word_it_does_not_define_unresolved(tmp_path: Path) -> None:
    repo = make_checkout(
        tmp_path / "repo",
        only_class_in("tests/conftest.py", "    pass\n"),
        doc="`Config.DEBUG`.",
    )
    assert symbol_statuses(repo) == {"Config.DEBUG": "unresolved"}


def test_a_module_level_class_in_a_package_is_a_head_but_a_nested_or_local_one_is_not(tmp_path: Path) -> None:
    files = {
        **PACKAGE_WITHOUT_CONFIG,
        "src/plainpkg/models.py": (
            "class Outer:\n    class Meta:\n        ordering = 1\n\n\ndef make():\n    class Local:\n        x = 1\n"
        ),
    }
    repo = make_checkout(tmp_path / "repo", files, doc="`Outer.nope`, `Meta.nope` and `Local.nope`.")
    assert symbol_statuses(repo) == {"Outer.nope": "missing", "Meta.nope": "unresolved", "Local.nope": "unresolved"}


def test_a_class_with_a_base_may_inherit_so_its_missing_attribute_is_unresolved(tmp_path: Path) -> None:
    files = {
        **PACKAGE_WITHOUT_CONFIG,
        "src/plainpkg/models.py": (
            "class Base:\n    inherited = 1\n\n\nclass Child(Base):\n    own = 1\n\n\nclass Plain(object):\n    own = 1\n"
        ),
    }
    repo = make_checkout(tmp_path / "repo", files, doc="`Child.inherited`, `Child.own`, `Plain.nope`, `Base.nope`.")
    assert symbol_statuses(repo) == {
        "Child.inherited": "unresolved",
        "Child.own": "ok",
        "Plain.nope": "missing",
        "Base.nope": "missing",
    }


def test_an_attribute_a_method_assigns_on_self_is_defined(tmp_path: Path) -> None:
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
        ),
    }
    repo = make_checkout(
        tmp_path / "repo", files, doc="`Settings.api_key`, `Settings.loaded_at`, `Settings.last`, `Settings.nope`."
    )
    assert symbol_statuses(repo) == {
        "Settings.api_key": "ok",
        "Settings.loaded_at": "ok",
        "Settings.last": "ok",
        "Settings.nope": "missing",
    }


def test_a_class_with_a_getattr_may_define_any_attribute(tmp_path: Path) -> None:
    files = {
        **PACKAGE_WITHOUT_CONFIG,
        "src/plainpkg/models.py": "class Proxy:\n    def __getattr__(self, name):\n        return name\n",
    }
    repo = make_checkout(tmp_path / "repo", files, doc="`Proxy.anything`.")
    assert symbol_statuses(repo) == {"Proxy.anything": "unresolved"}


def test_a_name_defined_again_with_a_base_elsewhere_is_not_a_head(tmp_path: Path) -> None:
    files = {
        **PACKAGE,
        "tests/conftest.py": "class Config(dict):\n    pass\n",
    }
    repo = make_checkout(tmp_path / "repo", files, doc="`Config.MISSING_KEY`.")
    assert symbol_statuses(repo) == {"Config.MISSING_KEY": "unresolved"}


def test_a_backend_root_keeps_every_class_under_it_a_head() -> None:
    def row(name: str, file: str, *, inherits: bool = False) -> SymbolRow:
        return SymbolRow(name, "class", None, file, 1, "python", inherits=inherits)

    rows = [row("Helper", "backend/svc/tests/helpers.py", inherits=True), row("Loose", "tools/x.py")]
    tracked = {"backend/svc/__init__.py"}
    assert class_heads(rows, tracked, "backend/") == {"Helper"}
    assert class_heads(rows, tracked, "") == {"Helper", "Loose"}
    assert class_heads(rows, tracked, None) == frozenset()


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
    assert {rel: n for rel, n in parses.items() if rel.endswith(".py")} == {rel: 1 for rel in PARSE_ONCE_FILES}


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


def test_classes_under_the_backend_root_stay_heads_whatever_their_bases(tmp_path: Path) -> None:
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
        "Plain.MISSING": "missing",
    }
