"""``doc-impact``: the docs and agent files a change touches, over a hermetic git repository."""

from __future__ import annotations

import dataclasses
import itertools
import json
import os
import re
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable, Mapping, Sequence
from collections.abc import Set as AbstractSet
from functools import partial
from pathlib import Path
from typing import Any, override

import pytest
from fixture_repo import git_init, hermetic_git, partial_clone
from scaling_check import assert_scales_linearly

from stack_intel import (
    cli,
    code_paths,
    doc_impact,
    doc_impact_facts,
    doc_sites,
    fact_store,
    git_history,
    hooks,
    router_graph,
    ts_bridge,
)
from stack_intel.analysis_runtime import DocReportResult
from stack_intel.config import BackendConfig, load_config
from stack_intel.doc_refs import Loaded
from stack_intel.doc_resolvers import Draft

CONFIG = """\
[backend]
root = "backend"
package = "svc"
app = "svc.main:app"

[docs]
scope = ["docs/**/*.md", "AGENTS.md", "README.md"]
route_prefixes = ["/api"]
"""

MAIN = """\
from fastapi import FastAPI

app = FastAPI()


@app.post("/api/printers/{id}/test")
def test_printer(id: int):
    return id
"""

MODELS = """\
class Printer:
    def save(self, force: bool = False):
        return 1

    def reset(self):
        return 2


class Scanner:
    def save(self):
        return 3


def render_page():
    return "page"
"""

DOC = """\
# API

- `POST /api/printers/{id}/test` runs a test.
- `Printer.save` and `Printer.reset` store and clear a printer.
- `Scanner.save` stores a scan, and `render_page()` renders it.
- The code lives in `backend/svc/models.py` and `backend/svc/util.py`.
"""

budget = pytest.mark.skipif(
    os.environ.get("STACK_INTEL_BUDGETS") != "1", reason="wall-clock budget: set STACK_INTEL_BUDGETS=1 to measure"
)


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True, text=True).stdout.strip()


def _put(repo: Path, rel: str, text: str) -> None:
    path = repo / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _commit(repo: Path, message: str = "c") -> str:
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", message)
    return _git(repo, "rev-parse", "HEAD")


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    hermetic_git(monkeypatch, tmp_path / "home")
    root = git_init(tmp_path / "repo")
    _put(root, ".stack-intel/config.toml", CONFIG)
    _put(root, "backend/svc/__init__.py", "")
    _put(root, "backend/svc/main.py", MAIN)
    _put(root, "backend/svc/models.py", MODELS)
    _put(root, "backend/svc/util.py", "def util():\n    return 1\n")
    _put(root, "docs/api.md", DOC)
    _put(root, "docs/other.md", "# Other\n\nNothing about the code here.\n")
    _put(root, "AGENTS.md", "# Agents\n\nRead `docs/api.md`.\n")
    _commit(root, "base")
    return root


Lines = Mapping[str, Sequence[range]]


def _on_lines(entry: Any, lines: Sequence[range]) -> Any:
    """``entry`` with the references a focused report holds of it: the links, and what sits on ``lines``."""
    held = tuple(ref for ref in entry.references if ref.kind == "link" or any(ref.line in span for span in lines))
    return dataclasses.replace(entry, references=held)


def _as_wanted(entry: Any, wanted: Loaded) -> Any:
    """``entry`` with the references a report of ``wanted`` holds of it."""
    held = tuple(
        ref
        for ref in entry.references
        if (wanted.routes or (ref.kind != "route" and not (ref.kind == "region" and ref.text.startswith("routes "))))
        and (wanted.symbols or ref.kind not in ("symbol", "file_claim"))
    )
    return dataclasses.replace(entry, references=held)


@pytest.fixture(autouse=True, params=["scoped", "whole", "focused", "broken"])
def head_report(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Every case runs on the scoped report (what the command uses), on the whole one, and focused as
    the hooks run it, with the same expectations, so the impacts are the same. The scoped and the
    focused run also compare everything the classifier reads from the report with the whole report.
    The broken run also lists the broken impacts alone, focused, as a PostToolUse does, and finds the
    broken impacts of the same change listed whole.
    Each report searches git with an empty cache of its own, so no answer of one reaches the other.
    """
    caches = itertools.count()
    monkeypatch.setattr(git_history, "history_cache_dir", lambda root: tmp_path / "history" / str(next(caches)))
    scoped = doc_impact.RuntimeHead.report

    def compared(
        self: doc_impact.RuntimeHead,
        docs: Sequence[str],
        *,
        lines: Lines | None = None,
        symbols: bool = False,
        wanted: Loaded | None = None,
        history_for: Callable[[Draft], bool] | None = None,
    ) -> DocReportResult:
        result = scoped(self, docs, lines=lines, symbols=symbols, wanted=wanted, history_for=history_for)
        whole = self.runtime.get_doc_report(hints=False, history_for=history_for)
        assert result.report.only == frozenset(docs) & frozenset(whole.report.docs)
        expected = {doc: whole.report.docs.get(doc) for doc in docs}
        if lines is not None:
            expected = {doc: entry and _on_lines(entry, lines.get(doc, ())) for doc, entry in expected.items()}
            assert result.report.config_findings == ()
        if wanted is not None:
            expected = {doc: entry and _as_wanted(entry, wanted) for doc, entry in expected.items()}
        assert {doc: result.report.docs.get(doc) for doc in docs} == expected
        assert result.report.config == whole.report.config
        if symbols:
            assert result.report.symbols == whole.report.symbols
            assert result.report.package_bindings == whole.report.package_bindings
            assert result.frontend_problems == whole.frontend_problems
        return result

    def whole_report(
        self: doc_impact.RuntimeHead,
        docs: Sequence[str],
        *,
        lines: Lines | None = None,
        symbols: bool = False,
        wanted: Loaded | None = None,
        history_for: Callable[[Draft], bool] | None = None,
    ) -> DocReportResult:
        return self.runtime.get_doc_report(history_for=history_for)

    monkeypatch.setattr(doc_impact.RuntimeHead, "report", whole_report if request.param == "whole" else compared)
    if request.param == "focused":
        analyze = doc_impact.analyze

        def focused(*args: Any, **kwargs: Any) -> doc_impact.ImpactReport:
            kwargs.setdefault("focus", True)
            return analyze(*args, **kwargs)

        monkeypatch.setattr(doc_impact, "analyze", focused)
    if request.param == "broken":
        listed = doc_impact.analyze

        def broken_alone(*args: Any, **kwargs: Any) -> doc_impact.ImpactReport:
            report = listed(*args, **kwargs)
            if not kwargs.get("broken_only"):
                # A head of its own, so a test that counts what its head is asked sees only its own run.
                repo_root, config, kind, rev, _ = args
                head = doc_impact.RuntimeHead(repo_root, None)
                options: dict[str, Any] = {**kwargs, "broken_only": True, "focus": True}
                alone = listed(repo_root, config, kind, rev, head, **options)
                assert alone.impacts == tuple(impact for impact in report.impacts if impact.cls == "broken")
            return report

        monkeypatch.setattr(doc_impact, "analyze", broken_alone)


Run = Callable[..., tuple[int, str, str]]
SPARED = ". Does not fail: this change wrote the line"


@pytest.fixture
def run(repo: Path, capsys: pytest.CaptureFixture[str]) -> Run:
    def invoke(*args: str) -> tuple[int, str, str]:
        capsys.readouterr()
        code = cli.main(["doc-impact", "--repo-root", str(repo), *args])
        captured = capsys.readouterr()
        return code, captured.out, captured.err

    return invoke


def _lines(out: str) -> list[str]:
    return out.splitlines()


def test_a_new_wrong_file_claim_is_new_text_and_is_shown_once_in_backticks(repo: Path, run: Run) -> None:
    _put(repo, "docs/api.md", DOC + "\n- `render_page` lives in `backend/svc/util.py`.\n")
    code, out, _ = run("--fail-on-broken")
    (line,) = _lines(out)
    assert line.startswith("docs/api.md:8: broken: `render_page` lives in `backend/svc/util.py` (")
    assert "``" not in line
    assert code == 0


LAMPS = """\
from svc.models import Printer


class Lamp:
    def blink(self):
        return 1


def shine():
    return Printer


def dim():
    return 0
"""
LAMPS_PY = "backend/svc/lamps.py"
BUILD = "scripts/build.mjs"
NO_SHINE = LAMPS.replace("def shine():\n    return Printer\n\n\n", "")
NO_IMPORT = LAMPS.replace("from svc.models import Printer\n\n\n", "").replace("return Printer", "return 2")

# How a name leaves the file a claim puts it in: the name, the file, and what the change writes.
LEAVES: dict[str, tuple[str, str, dict[str, str]]] = {
    "moved": ("shine", LAMPS_PY, {LAMPS_PY: NO_SHINE, "backend/svc/bulbs.py": "def shine():\n    return 1\n"}),
    "removed": ("shine", LAMPS_PY, {LAMPS_PY: NO_SHINE}),
    "renamed": ("shine", LAMPS_PY, {LAMPS_PY: LAMPS.replace("def shine", "def glow")}),
    "a method removed": ("Lamp.blink", LAMPS_PY, {LAMPS_PY: LAMPS.replace("def blink", "def flash")}),
    "an import dropped": ("Printer", LAMPS_PY, {LAMPS_PY: NO_IMPORT}),
    "a script outside the frontend": ("bundle", BUILD, {BUILD: "export function pack() {}\n"}),
}
CLAIMS = {
    "lives in": "`{name}` lives in `{file}`.",
    "defined in": "`{name}` is defined in `{file}`.",
    "declared in": "`{name}` is declared in `{file}`.",
    "node id": "See `{file}::{name}`.",
}


def _claiming(repo: Path, sentence: str, doc: str = "docs/lamps.md") -> None:
    _put(repo, LAMPS_PY, LAMPS)
    _put(repo, BUILD, "export function bundle() {}\n")
    _put(repo, doc, f"# Lamps\n\n{sentence}\n")
    _commit(repo)


def _write(repo: Path, files: Mapping[str, str]) -> None:
    for rel, text in files.items():
        _put(repo, rel, text)


def _dropped(out: str, name: str, file: str) -> list[str]:
    said = f"({name.rpartition('.')[2]} is no longer in {file})"
    return [line.partition(" broken: ")[0] for line in _lines(out) if said in line]


@pytest.mark.parametrize(
    ("way", "claim"),
    [*((way, "lives in") for way in LEAVES), *(("moved", claim) for claim in CLAIMS if claim != "lives in")],
)
def test_a_claim_the_change_made_false_is_broken_on_a_line_it_left_alone(
    repo: Path, run: Run, way: str, claim: str
) -> None:
    name, file, files = LEAVES[way]
    _claiming(repo, CLAIMS[claim].format(name=name, file=file))
    _write(repo, files)
    code, out, _ = run("--fail-on-broken")
    assert _dropped(out, name, file) == ["docs/lamps.md:3:"], out
    assert code == 1


@pytest.mark.parametrize("args", [("--staged",), ("--base", "HEAD~1")], ids=["staged", "base"])
def test_a_commit_and_a_branch_that_move_a_claimed_name_fail(repo: Path, run: Run, args: tuple[str, ...]) -> None:
    name, file, files = LEAVES["moved"]
    _claiming(repo, CLAIMS["lives in"].format(name=name, file=file))
    _write(repo, files)
    if args == ("--staged",):
        _git(repo, "add", "-A")
        _put(repo, "scripts/scratch.js", "export function scratch() {}\n")
    else:
        _commit(repo)
    code, out, _ = run(*args, "--fail-on-broken")
    assert _dropped(out, name, file) == ["docs/lamps.md:3:"], out
    assert code == 1


@pytest.mark.parametrize("place", ["an agent file", "a renamed doc", "a reworded line", "a new line"])
def test_where_the_claim_the_change_made_false_stands(repo: Path, run: Run, place: str) -> None:
    name, file, files = LEAVES["moved"]
    sentence = CLAIMS["lives in"].format(name=name, file=file)
    doc = "AGENTS.md" if place == "an agent file" else "docs/lamps.md"
    _claiming(repo, "Lamps." if place == "a new line" else sentence, doc)
    _write(repo, files)
    if place == "a renamed doc":
        _git(repo, "mv", doc, "docs/bulbs.md")
        doc = "docs/bulbs.md"
    elif place == "a reworded line":
        _put(repo, doc, f"# Lamps\n\n{sentence} Also today.\n")
    elif place == "a new line":
        _put(repo, doc, f"# Lamps\n\n{sentence}\n")
    code, out, _ = run("--fail-on-broken")
    assert _dropped(out, name, file) == [f"{doc}:3:"], out
    # Whether a line the change wrote fails is not this rule's to say.
    assert place in ("a reworded line", "a new line") or code == 1


# What the change does to a claim it did not make false.
LEFT = {
    "false at the base": ("`glimmer` lives in `backend/svc/lamps.py`.", {LAMPS_PY: NO_SHINE}),
    "the name is still called": (
        "`shine` lives in `backend/svc/lamps.py`.",
        {LAMPS_PY: NO_SHINE.replace("return 0", "return shine()")},
    ),
    "the name is still in a comment": (
        "`shine` lives in `backend/svc/lamps.py`.",
        {LAMPS_PY: NO_SHINE + "# shine moved\n"},
    ),
    "no strong claim": ("`shine` in `backend/svc/lamps.py`.", {LAMPS_PY: NO_SHINE}),
    "another name left": ("`dim` lives in `backend/svc/lamps.py`.", {LAMPS_PY: NO_SHINE}),
}


@pytest.mark.parametrize("renamed", [False, True], ids=["doc", "renamed doc"])
@pytest.mark.parametrize("left", LEFT)
def test_a_claim_the_change_did_not_make_false_is_not_listed(repo: Path, run: Run, left: str, renamed: bool) -> None:
    sentence, files = LEFT[left]
    _claiming(repo, sentence)
    _write(repo, files)
    if renamed:
        _git(repo, "mv", "docs/lamps.md", "docs/bulbs.md")
    code, out, _ = run("--fail-on-broken")
    assert " broken: " not in out, out
    assert code == 0


@pytest.mark.scaling
@pytest.mark.parametrize("head_report", ["scoped"], indirect=True)
@pytest.mark.parametrize("shape", ["many docs", "many claims in a doc"])
def test_finding_the_claims_a_change_can_falsify_stays_linear(repo: Path, tmp_path: Path, shape: str) -> None:
    config = load_config(repo, None)

    def make(n: int) -> tuple[Path, dict[str, list[str]]]:
        root = git_init(tmp_path / str(n))
        _put(root, "lib.py", "".join(f"def name{i}():\n    pass\n\n\n" for i in range(n)))
        _commit(root)
        _put(root, "lib.py", "")
        claims = [f"`name{i}` lives in `lib.py`.\n" for i in range(n)]
        docs = {f"docs/{i}.md": text for i, text in enumerate(claims)}
        if shape == "many claims in a doc":
            docs = {"docs/all.md": "\n".join(claims)}
        _write(root, docs)
        return root, {doc: [doc] for doc in docs}

    def run(made: tuple[Path, dict[str, list[str]]]) -> None:
        root, files = made
        analysis = doc_impact._Analysis(
            root,
            config,
            git_history.Scope("base", "HEAD"),
            doc_impact.RuntimeHead(root, None),
            doc_impact.Relevance(config),
            [git_history.FileChange("M", "lib.py")],
        )
        assert sum(map(len, analysis._claiming(root, files).values()))

    assert_scales_linearly(make, run, 100)


# A rename: the files that held the name, the path the doc writes, where the first is moved, and whether the
# claim was true before.
MOVES: dict[str, tuple[tuple[str, ...], str, str, bool]] = {
    "a folder move a short path leads through": ((LAMPS_PY,), "lamps.py", "backend/other/lamps.py", True),
    "the new path, which did not exist": ((LAMPS_PY,), "backend/svc/bulbs.py", "backend/svc/bulbs.py", False),
    "a pair git chose by chance": (
        ("backend/a/lamps.py", "backend/b/lamps.py"),
        "lamps.py",
        "backend/c/lamps.py",
        False,
    ),
}


@pytest.mark.parametrize("move", MOVES)
def test_a_renamed_files_claim_is_broken_only_where_it_led_to_the_old_file(repo: Path, run: Run, move: str) -> None:
    olds, written, new, listed = MOVES[move]
    for old in olds:
        _put(repo, old, LAMPS)
    _put(repo, "docs/lamps.md", f"# Lamps\n\n`shine` lives in `{written}`.\n")
    _commit(repo)
    (repo / new).parent.mkdir(parents=True, exist_ok=True)
    _git(repo, "mv", olds[0], new)
    _put(repo, new, NO_SHINE)
    for other in olds[1:]:
        _git(repo, "rm", "-q", other)
    _, out, _ = run("--fail-on-broken")
    assert bool(_dropped(out, "shine", new)) is listed, out


@pytest.mark.parametrize("head_report", ["scoped"], indirect=True)
@pytest.mark.parametrize(
    "sentence",
    ["`shine` lives in `backend/svc/lamps.py` and glows.", "What glows is `shine` in `backend/svc/lamps.py`."],
    ids=["another name left", "no strong claim"],
)
def test_an_edit_that_can_falsify_no_claim_asks_for_no_report(
    repo: Path, run: Run, monkeypatch: pytest.MonkeyPatch, sentence: str
) -> None:
    _put(repo, LAMPS_PY, LAMPS + "# glows\n")
    _put(repo, "docs/lamps.md", f"# Lamps\n\n{sentence}\n")
    _commit(repo)
    _put(repo, LAMPS_PY, LAMPS)
    asked: list[object] = []
    monkeypatch.setattr(doc_impact.RuntimeHead, "report", lambda _, docs, **__: asked.append(docs))
    assert run("--fail-on-broken")[:2] == (0, "")
    assert asked == []


@pytest.mark.parametrize(
    ("script", "stands_down"),
    [("tools/other.js", False), (BUILD, True)],
    ids=["a script no claim names", "the script a broken claim names"],
)
def test_an_unstaged_script_outside_the_roots_stands_down_only_where_a_broken_claim_names_it(
    repo: Path, run: Run, script: str, stands_down: bool
) -> None:
    _put(repo, "tools/other.js", "export function other() {}\n")
    _claiming(repo, "`bundle` lives in `scripts/build.mjs`. See `backend/svc/util.py`.")
    _git(repo, "rm", "-q", "backend/svc/util.py")
    _put(repo, BUILD, "export function pack() {}\n")
    _git(repo, "add", BUILD)
    _put(repo, script, "export function pack() {}\nexport const later = 1;\n")
    code, _, err = run("--staged", "--fail-on-broken")
    assert (code, "unstaged changes present" in err) == ((0, True) if stands_down else (1, False)), err


def test_a_claim_on_a_line_the_change_wrote_does_not_make_the_check_stand_down(repo: Path, run: Run) -> None:
    _claiming(repo, "`bundle` lives in `scripts/build.mjs`. See [the plan](plan.md).")
    _put(repo, "docs/plan.md", "# Plan\n")
    _commit(repo)
    _git(repo, "rm", "-q", "docs/plan.md")
    doc = (repo / "docs/lamps.md").read_text(encoding="utf-8")
    _put(repo, "docs/lamps.md", doc.replace("`bundle` lives", "Still, `bundle` lives"))
    _put(repo, BUILD, "export function pack() {}\n")
    _git(repo, "add", "-A")
    _put(repo, BUILD, "export function pack() {}\nexport const later = 1;\n")
    code, _, err = run("--staged", "--fail-on-broken")
    assert (code, "unstaged changes present" in err) == (1, False), err


def test_a_removed_function_and_method_are_broken_and_a_name_defined_elsewhere_is_not(repo: Path, run: Run) -> None:
    _put(
        repo,
        "backend/svc/models.py",
        MODELS.replace("    def reset(self):\n        return 2\n\n", "").replace(
            'def render_page():\n    return "page"\n', ""
        ),
    )
    code, out, _ = run()
    assert code == 0
    lines = _lines(out)
    assert [line.split(": ")[1] for line in lines] == ["broken", "broken"]
    assert any("`Printer.reset` (Printer.reset was removed from backend/svc/models.py)" in line for line in lines)
    assert any("`render_page()` (render_page was removed from backend/svc/models.py)" in line for line in lines)
    assert all(line.startswith("docs/api.md:") for line in lines)
    assert all(". Fix: " in line for line in lines)
    assert not any("Scanner.save" in line or "Printer.save" in line for line in lines)


def test_a_bare_name_still_defined_in_another_class_is_not_touched(repo: Path, run: Run) -> None:
    _put(repo, "docs/api.md", DOC + "\nCall `save()` to store.\n")
    _commit(repo, "mention save")
    _put(
        repo,
        "backend/svc/models.py",
        MODELS.replace("    def save(self, force: bool = False):\n        return 1\n\n", ""),
    )
    _, out, _ = run()
    lines = _lines(out)
    assert any("`Printer.save`" in line and "broken" in line for line in lines)
    assert not any("`save()`" in line for line in lines)


def test_an_unstaged_move_of_a_linked_file_is_broken_with_the_rename_as_the_fix(repo: Path, run: Run) -> None:
    (repo / "backend/svc/util.py").rename(repo / "backend/svc/helpers.py")
    code, out, _ = run()
    assert code == 0
    assert _lines(out) == [
        (
            "docs/api.md:6: broken: `backend/svc/util.py` (backend/svc/util.py was renamed to backend/svc/helpers.py). "
            "Fix: renamed to backend/svc/helpers.py; point the mention at backend/svc/helpers.py"
        )
    ]


def test_a_path_written_from_a_package_directory_is_matched_to_the_deleted_file(repo: Path, run: Run) -> None:
    _put(repo, "docs/api.md", DOC + "\nSee `svc/util.py`.\n")
    _commit(repo, "short path")
    (repo / "backend/svc/util.py").unlink()
    _, out, _ = run()
    assert any("`svc/util.py` (backend/svc/util.py was deleted)" in line for line in _lines(out))


def test_a_function_removed_from_a_python_file_outside_the_backend_root_is_broken(repo: Path, run: Run) -> None:
    _put(repo, "scripts/tools.py", "def build_report():\n    return 1\n\n\ndef keep():\n    return 2\n")
    _put(repo, "docs/api.md", DOC + "\nRun `build_report()` and `keep()`.\n")
    _commit(repo, "tools")
    _put(repo, "scripts/tools.py", "def keep():\n    return 2\n")
    _, out, _ = run()
    assert [line.split(": ")[1] for line in _lines(out)] == ["broken"]
    assert "`build_report()` (build_report was removed from scripts/tools.py)" in out


def test_a_deleted_linked_file_is_broken_and_a_deleted_agent_link_target_too(repo: Path, run: Run) -> None:
    (repo / "docs/api.md").unlink()
    _, out, _ = run()
    assert _lines(out)[0].startswith("AGENTS.md:3: broken: ")
    assert "docs/api.md was deleted" in out


def test_a_signature_change_is_changed_and_a_body_change_is_not(repo: Path, run: Run) -> None:
    _put(
        repo,
        "backend/svc/models.py",
        MODELS.replace("def save(self, force: bool = False):", "def save(self, force: bool = False, extra: int = 0):")
        .replace("return 2", "return 22")
        .replace('return "page"', 'return "other page"'),
    )
    code, out, _ = run()
    assert code == 0
    assert _lines(out) == ["docs/api.md:4: changed: `Printer.save` (signature changed in backend/svc/models.py:2)"]


_SAVE = "    def save(self, force: bool = False):\n"
_SAVE_CHANGED = ["docs/api.md:4: changed: `Printer.save` (signature changed in backend/svc/models.py:2)"]


@pytest.mark.parametrize(
    ("new", "expected"),
    [
        pytest.param(_SAVE + "        # Kept for a retry.\n", [], id="comment"),
        pytest.param(_SAVE + "\n", [], id="blank"),
        pytest.param(_SAVE + "\n        # One.\n\n        # Two.\n", [], id="several"),
        pytest.param(_SAVE + "# At the margin.\n", [], id="unindented"),
        pytest.param(_SAVE.replace("False", "True") + "        # Now forced.\n", _SAVE_CHANGED, id="default"),
        pytest.param(
            "    @staticmethod\n" + _SAVE + "        # Static.\n",
            [_SAVE_CHANGED[0].replace("py:2", "py:3")],
            id="decorator",
        ),
        pytest.param(_SAVE.replace("):", "):  # noqa"), _SAVE_CHANGED, id="comment-on-the-line"),
        pytest.param(_SAVE + "        # type: (int) -> int\n", _SAVE_CHANGED, id="type-comment"),
        pytest.param(
            _SAVE.replace("):", ",\n        # why\n        extra: int = 0,\n    ):"),
            _SAVE_CHANGED,
            id="parameter-after-a-comment",
        ),
    ],
)
def test_a_comment_above_the_first_statement_is_no_signature_change(
    repo: Path, run: Run, new: str, expected: list[str]
) -> None:
    _put(repo, "backend/svc/models.py", MODELS.replace(_SAVE, new))
    code, out, _ = run()
    assert (code, _lines(out)) == (0, expected)


@pytest.mark.parametrize(
    ("source", "header", "own"),
    [
        pytest.param("def f():\n    # c\n    return 1\n", 1, 1, id="function"),
        pytest.param("def f(): return 1\n", 1, 1, id="one-line"),
        pytest.param("def f(\n    a: int,\n) -> int:\n    # c\n\n    return a\n", 3, 3, id="signature-lines"),
        pytest.param("async def f():\n\n    # c\n    return 1\n", 1, 1, id="async"),
        pytest.param("class C:\n    # c\n    x = 1\n", 1, 1, id="class"),
        pytest.param("class C:\n    # c\n    @property\n    def x(self): return 1\n", 3, 1, id="decorated-member"),
        pytest.param('def f():\n    """Doc."""\n', 1, 1, id="docstring"),
        pytest.param('def f(a="""\n#"""):\n    return a\n', 2, 2, id="hash-in-a-default"),
    ],
)
def test_where_a_declaration_ends(source: str, header: int, own: int) -> None:
    built = doc_impact_facts.python_file("m.py", source.encode()).definitions
    assert built is not None
    (found,) = (d for d in built if d.name in ("f", "C"))
    assert (found.header.stop - 1, found.own.stop - 1) == (header, own)


def test_a_new_name_written_into_the_doc_by_the_change_is_not_listed(repo: Path, run: Run) -> None:
    for rel in ("backend/svc/models.py", "docs/api.md"):
        path = repo / rel
        path.write_text(path.read_text(encoding="utf-8").replace("render_page", "render_front_page"), encoding="utf-8")
    code, out, _ = run()
    assert (code, _lines(out)) == (0, [])


def test_a_new_name_a_doc_already_held_is_listed_as_added(repo: Path, run: Run) -> None:
    _put(repo, "docs/other.md", "# Other\n\nCall `render_list()`.\n")
    _commit(repo, "ahead of the code")
    _put(repo, "backend/svc/models.py", MODELS + "\n\ndef render_list():\n    return 1\n")
    _, out, _ = run()
    assert _lines(out) == ["docs/other.md:3: changed: `render_list()` (added in backend/svc/models.py:18)"]


@pytest.mark.parametrize(
    ("mention", "listed"),
    [
        ("`__init__`", False),
        ("`__init__()`", False),
        ("`Printer.__init__`", True),
        ("`mypackage.__init__`", False),
        ("`self.__init__`", False),
        ("`self.__init__()`", False),
        ("`mp.Printer.__init__`", True),
    ],
)
def test_a_dunder_with_no_class_before_it_is_not_one_classs_method(
    repo: Path, run: Run, mention: str, *, listed: bool
) -> None:
    _put(repo, "backend/svc/run.py", "class Printer:\n    def __init__(self) -> None:\n        self.a = 1\n")
    _put(repo, "docs/other.md", f"# Other\n\nEach folder has an {mention} that only re-exports.\n")
    _commit(repo, "a mention of the idea")
    _put(
        repo, "backend/svc/run.py", "class Printer:\n    def __init__(self, b: int = 0) -> None:\n        self.a = b\n"
    )
    _, out, _ = run()
    assert any(line.startswith("docs/other.md:3: changed:") for line in _lines(out)) == listed


def test_a_dunder_of_a_class_named_through_its_main_module_is_listed(repo: Path, run: Run) -> None:
    _put(repo, "backend/svc/__main__.py", "class Runner:\n    def __init__(self) -> None:\n        self.a = 1\n")
    _put(repo, "docs/other.md", "# Other\n\nCall `__main__.Runner.__init__` first.\n")
    _commit(repo, "a qualified mention")
    _put(
        repo,
        "backend/svc/__main__.py",
        "class Runner:\n    def __init__(self, b: int = 0) -> None:\n        self.a = b\n",
    )
    _, out, _ = run()

    assert any(line.startswith("docs/other.md:3: changed:") for line in _lines(out)), out


def test_a_removed_dunder_does_not_list_the_bare_name(repo: Path, run: Run) -> None:
    _put(repo, "backend/svc/run.py", "class Printer:\n    def __call__(self) -> None:\n        self.a = 1\n")
    _put(repo, "docs/other.md", "# Other\n\nEvery handler may define `__call__`.\n")
    _commit(repo, "a mention of the idea")
    _put(repo, "backend/svc/run.py", "class Printer:\n    a = 1\n")

    assert run() == (0, "", "")


def test_a_mention_moved_to_a_new_doc_is_listed_when_what_it_names_changed(repo: Path, run: Run) -> None:
    moved = "Call `render_page()` with a.\n"
    _put(repo, "docs/other.md", "# Other\n\n" + moved)
    _commit(repo, "a sentence")
    _put(repo, "docs/other.md", "# Other\n")
    _put(repo, "docs/new.md", "# New\n\n" + moved)
    _git(repo, "add", "-A")
    _put(repo, "backend/svc/models.py", MODELS.replace("def render_page():", "def render_page(force=False):"))
    _, out, _ = run()
    assert [line for line in _lines(out) if line.startswith("docs/new.md:")] == [
        "docs/new.md:3: changed: `render_page()` (signature changed in backend/svc/models.py:14)"
    ]


LIST_ROUTE = """

@app.get("/api/reports")
def reports():
    return []
"""


DECLARED = '@app.get("/api/reports")\ndef reports():'
POSTED = '\n\n@app.post("/api/reports")\ndef add_report():\n    return 1\n'
TWO_HANDLERS = LIST_ROUTE + POSTED
GET_RENAMED = LIST_ROUTE.replace("def reports():", "def list_reports():")
POST_CHANGED = POSTED.replace("def add_report():", "def add_report(day: str):")
BARE = "The list is at `/api/reports`."
SENT = "Send `POST /api/reports`."


ROUTED = 'from fastapi import APIRouter\n\nrouter = APIRouter(prefix="/api")\n\n\n@router.get("/me")'


@pytest.mark.parametrize(
    ("declared", "mention", "listed"),
    [
        ('@app.get("/")', "`GET /` shows the home page.", True),
        ('@app.get("/")', "To see it, call GET /.", True),
        ('@app.get("/")', "**GET** / answers.", True),
        ('@app.get("/me")', "`GET /me` returns the account.", True),
        ('@app.get("/me")', "call GET /me.", True),
        ('@app.get("/me")', "`GET .../me`", True),
        ('@app.get("/{day}")', "`GET /{id}` returns one.", True),
        ('@app.get("/{day}")', "Then GET /:day, once.", True),
        # `docs.route_prefixes` is ["/api"]: a doc may leave it out, or write it.
        (ROUTED, "`GET /me`", True),
        ('@app.get("/{day}")', "`GET /api/{id}`", True),
        ('@app.websocket("/ws")', "`WEBSOCKET /ws`", True),
        ('@app.get("/v{n}/me")', "`GET /v1/me`", True),
        ('@app.get("/")', "`POST /` makes one.", False),
        ('@app.get("/me")', "`GET /menu` lists the dishes.", False),
    ],
)
def test_removing_a_route_whose_path_has_no_word_lists_its_mention(
    repo: Path, declared: str, mention: str, *, listed: bool
) -> None:
    home = f"\n\n{declared}\ndef home():\n    return 1\n"
    if declared == ROUTED:
        home += "\n\napp.include_router(router)\n"
    _put(repo, "backend/svc/main.py", MAIN + home)
    _put(repo, "docs/home.md", f"# Home\n\n{mention}\n")
    _commit(repo)
    _put(repo, "backend/svc/main.py", MAIN)
    config, head = _analysis(repo)
    report = doc_impact.analyze(repo, config, "base", "HEAD", head, broken_only=True)
    assert [impact.doc for impact in report.impacts] == (["docs/home.md"] if listed else []), report.limitations


PREFIXED_ROUTER = (
    'from fastapi import APIRouter\n\nrouter = APIRouter(prefix="/v{n}/ai")\n\n\n'
    '@router.get("/reports")\ndef reports():\n    return 1\n\n\napp.include_router(router)\n'
)
ADDED_ROUTE = 'def reports():\n    return 1\n\n\napp.add_api_route("/v{n}/me", reports)\n'


@pytest.mark.parametrize(
    ("before", "mention"),
    [(PREFIXED_ROUTER, "`GET /v{n}/ai/reports`"), (ADDED_ROUTE, "`GET /v{n}/me`")],
    ids=["a router prefix", "an added route"],
)
def test_a_removed_route_fragment_with_no_word_lists_its_mention(repo: Path, before: str, mention: str) -> None:
    _put(repo, "backend/svc/main.py", f"{MAIN}\n\n{before}")
    _put(repo, "docs/home.md", f"# Home\n\n{mention}\n")
    _commit(repo)
    _put(repo, "backend/svc/main.py", f"{MAIN}\n\n{before}".replace("/v{n}", "/v{n}/new"))
    config, head = _analysis(repo)
    report = doc_impact.analyze(repo, config, "base", "HEAD", head, broken_only=True)
    assert [impact.doc for impact in report.impacts] == ["docs/home.md"], report.limitations


@pytest.mark.parametrize("path", ["/", "/me", "/{n}.csv", "/v{n}/me"])
@pytest.mark.parametrize("edit", ["a new signature", "a new handler"])
def test_an_edited_route_with_no_word_lists_its_mention_as_changed(repo: Path, path: str, edit: str) -> None:
    home = f'\n\n@app.get("{path}")\ndef home():\n    return 1\n'
    before = MAIN + home if edit == "a new signature" else MAIN
    _put(repo, "backend/svc/main.py", before)
    _put(repo, "docs/home.md", f"# Home\n\n`GET {path}`\n")
    _commit(repo)
    _put(repo, "backend/svc/main.py", MAIN + home.replace("home()", "home(day: str = '')"))
    config, head = _analysis(repo)
    report = doc_impact.analyze(repo, config, "base", "HEAD", head)
    assert [(impact.doc, impact.cls) for impact in report.impacts] == [("docs/home.md", "changed")], report


@pytest.mark.parametrize(
    ("before", "after", "mention", "cause"),
    [
        (LIST_ROUTE, LIST_ROUTE.replace('"/api/reports"', '"/api/reports/all"'), BARE, "route declaration changed"),
        (LIST_ROUTE, LIST_ROUTE.replace('"/api/reports"', '"/api/reports/{day}"'), BARE, "route declaration changed"),
        (LIST_ROUTE, GET_RENAMED, BARE, None),
        (LIST_ROUTE, LIST_ROUTE.replace("def reports():", "def list_reports(day: str):"), BARE, "signature changed"),
        (
            LIST_ROUTE,
            LIST_ROUTE.replace(DECLARED, '@app.post("/api/reports")\ndef send_reports():'),
            BARE,
            "route method changed from GET to POST",
        ),
        (LIST_ROUTE, TWO_HANDLERS, BARE, "added"),
        (LIST_ROUTE, GET_RENAMED + POSTED, BARE, "added"),
        (LIST_ROUTE, GET_RENAMED + POSTED, SENT, "added"),
        (TWO_HANDLERS, GET_RENAMED + POST_CHANGED, BARE, "signature changed"),
        (TWO_HANDLERS, GET_RENAMED + POST_CHANGED.replace("add_report", "send"), SENT, "signature changed"),
    ],
    ids=[
        "moved deeper",
        "given a parameter",
        "renamed",
        "renamed with a parameter",
        "renamed to post",
        "post beside",
        "renamed, post beside, bare",
        "renamed, post beside, post",
        "renamed beside a changed post",
        "both renamed, post changed",
    ],
)
def test_a_route_mention_is_listed_when_the_route_it_named_changed(
    repo: Path, run: Run, before: str, after: str, mention: str, cause: str | None
) -> None:
    _put(repo, "backend/svc/main.py", MAIN + before)
    _put(repo, "docs/api.md", f"# API\n\n{mention}\n")
    _commit(repo, "a list")
    _put(repo, "backend/svc/main.py", MAIN + after)
    _, out, _ = run()
    named = mention.split("`")[1]
    listed = [f"docs/api.md:3: changed: {named} ({cause} in backend/svc/main.py)"]
    assert [re.sub(r"(main\.py):\d+", r"\1", line) for line in _lines(out)] == (listed if cause else [])


@pytest.mark.parametrize(
    "after",
    [MAIN.replace("printers/{id}/test", "printers/{id}/probe"), MAIN.replace("app.post", "app.put")],
    ids=["path", "method"],
)
def test_a_route_prefix_is_not_listed_for_a_change_under_it(repo: Path, run: Run, after: str) -> None:
    _put(repo, "docs/api.md", "# API\n\nThe browser talks to the server under `/api/printers`.\n")
    _commit(repo, "prefix")
    _put(repo, "backend/svc/main.py", after)
    _, out, _ = run()
    assert _lines(out) == []


@pytest.mark.parametrize("committed", [False, True])
@pytest.mark.parametrize(
    ("file", "source", "name"),
    [
        pytest.param("backend/svc/groups.py", "class TaskGroup:\n    pass\n", "TaskGroup", id="class"),
        pytest.param("backend/svc/groups.py", 'EventType = Literal["a", "b"]\n', "EventType", id="alias"),
        pytest.param("backend/svc/groups.py", 'FileType = {"a": 1}\n', "FileType", id="constant"),
    ],
)
def test_a_removed_definition_is_broken_although_the_platform_has_one_of_its_name(
    repo: Path, run: Run, file: str, source: str, name: str, *, committed: bool
) -> None:
    _put(repo, file, source)
    _put(repo, "docs/groups.md", f"`{name}` runs the jobs.\n")
    _commit(repo)
    _put(repo, file, "")
    if committed:
        _commit(repo)
    _, out, _ = run("--base", "HEAD~1") if committed else run()
    assert any(line.startswith("docs/groups.md:1: broken: ") for line in _lines(out)), out


@pytest.mark.parametrize("setting", ["grep.lineNumber", "grep.column", "color.grep", "color.ui"])
def test_a_git_setting_does_not_hide_the_definition_head_holds(repo: Path, run: Run, setting: str) -> None:
    _put(repo, "backend/svc/groups.py", "class TaskGroup:\n    pass\n")
    _put(repo, "docs/groups.md", "`TaskGroup` runs the jobs, not `asyncio.TaskGroup`.\n")
    _commit(repo)
    _git(repo, "config", setting, "always" if setting.startswith("color.") else "true")
    _put(repo, "backend/svc/groups.py", "")
    broken = [line for line in _lines(run()[1]) if ": broken: " in line]
    assert [line.split(": ")[2].split()[0] for line in broken] == ["`TaskGroup`"], broken


def test_a_removed_typescript_constant_is_not_excused_by_the_platform_class_of_its_name(repo: Path) -> None:
    _put(repo, "web/files.ts", "export const FileType = { a: 1 } as const\n")
    _put(repo, "docs/files.md", "`FileType` lists the kinds.\n")
    _commit(repo)
    _put(repo, "web/files.ts", "")
    assert cli.main(["doc-check", "--repo-root", str(repo)]) == 1


def test_a_platform_class_by_its_full_name_is_not_the_repository_s_removed_one(repo: Path) -> None:
    _put(repo, "backend/svc/groups.py", "class TaskGroup:\n    pass\n")
    _put(repo, "docs/groups.md", "The jobs run in `asyncio.TaskGroup`.\n")
    _commit(repo)
    _put(repo, "backend/svc/groups.py", "")
    _commit(repo)
    assert cli.main(["doc-check", "--repo-root", str(repo)]) == 0


def test_a_comment_naming_a_platform_class_declares_nothing(repo: Path) -> None:
    _put(repo, "backend/svc/parse.py", "# We do not subclass HTMLParser here.\n")
    _put(repo, "docs/parse.md", "Pages are read with `HTMLParser`.\n")
    _commit(repo)
    assert cli.main(["doc-check", "--repo-root", str(repo)]) == 0


def test_an_untracked_file_does_not_excuse_a_committed_removal_of_a_platform_named_class(repo: Path, run: Run) -> None:
    _put(repo, "backend/svc/groups.py", "class TaskGroup:\n    pass\n")
    _put(repo, "docs/groups.md", "`TaskGroup` runs the jobs.\n")
    _commit(repo)
    _put(repo, "backend/svc/groups.py", "")
    _commit(repo)
    _put(repo, "backend/svc/scratch.py", "def helper():\n    return 1\n")
    _, out, _ = run("--base", "HEAD~1")
    assert any(line.startswith("docs/groups.md:1: broken: ") for line in _lines(out)), out
    assert cli.main(["doc-check", "--repo-root", str(repo)]) == 1


def test_a_changed_route_method_flags_no_doc_that_only_names_the_handler(repo: Path, run: Run) -> None:
    _put(repo, "docs/plan.md", "Extend `test_printer` next.\n")
    _put(repo, "docs/url.md", "`/api/printers/{id}/test`\n")
    _commit(repo)
    _put(repo, "backend/svc/main.py", MAIN.replace("@app.post(", "@app.put("))
    _, out, _ = run()
    broken, changed = _lines(out)
    assert broken.startswith("docs/api.md:3: broken: POST /api/printers/{id}/test (")
    assert changed == (
        "docs/url.md:1: changed: /api/printers/{id}/test (route method changed from POST to PUT in "
        "backend/svc/main.py:7)"
    )


HANDLER = (
    MAIN
    + """\
ITEM = "/items"


def admin(handler):
    return handler


class Places:
    @app.patch("/api/places")
    @admin
    def update_place(self):
        return 1
"""
)
PATCHED = '    @app.patch("/api/places")\n'


@pytest.mark.parametrize(
    ("base", "head", "cause"),
    [
        (PATCHED, PATCHED.replace("patch", "put"), None),
        ('patch("/api/places")', 'put("")', "route declaration changed"),
        ('patch("/api/places")', 'patch("/api/places", dependencies=[])', "route declaration changed"),
        (PATCHED + "    @admin\n", "    @admin\n" + PATCHED, "route declaration changed"),
        (PATCHED, PATCHED + PATCHED.replace("patch", "put"), "route declaration changed"),
        ("def update_place(self)", "def update_place(self, force: bool = False)", "signature changed"),
    ],
)
def test_a_handlers_name_is_listed_unless_only_its_method_changed(
    repo: Path, run: Run, base: str, head: str, cause: str | None
) -> None:
    _put(repo, "backend/svc/main.py", HANDLER)
    _put(repo, "docs/plan.md", "`Places.update_place` needs an admin.\n")
    _commit(repo)
    _put(repo, "backend/svc/main.py", HANDLER.replace(base, head))
    _, out, _ = run()
    listed = [line for line in _lines(out) if line.startswith("docs/plan.md")]
    assert [line.partition(" (")[2].partition(" in ")[0] for line in listed] == ([cause] if cause else [])


@pytest.mark.parametrize("path", ['""', "ITEM", 'f"{ITEM}/all"'])
def test_a_method_change_on_a_path_not_written_out_lists_no_name(repo: Path, run: Run, path: str) -> None:
    text = HANDLER.replace('"/api/places"', path)
    _put(repo, "backend/svc/main.py", text)
    _put(repo, "docs/plan.md", "Extend `Places.update_place` next.\n")
    _commit(repo)
    _put(repo, "backend/svc/main.py", text.replace("app.patch", "app.put"))
    _, out, _ = run()
    assert not [line for line in _lines(out) if line.startswith("docs/plan.md")]


def test_a_handler_with_two_routes_names_no_method(repo: Path, run: Run) -> None:
    text = HANDLER.replace(PATCHED, '    @app.get("/api/spots")\n' + PATCHED)
    _put(repo, "backend/svc/main.py", text)
    _put(repo, "docs/plan.md", "Call `GET /api/spots`.\n")
    _commit(repo)
    _put(repo, "backend/svc/main.py", text.replace("app.patch", "app.put"))
    _, out, _ = run()
    (line,) = [line for line in _lines(out) if line.startswith("docs/plan.md")]
    assert line.startswith("docs/plan.md:1: changed: GET /api/spots (route declaration changed in ")


# Not run as broken impacts alone, which picks no doc by a changed name (#362).
@pytest.mark.parametrize("head_report", ["scoped"], indirect=True)
def test_a_class_and_its_route_on_a_prefixed_router_still_break(repo: Path, run: Run) -> None:
    text = MAIN.replace(
        "app = FastAPI()\n",
        'app = FastAPI()\nrouter = APIRouter(prefix="/places")\n\n\nclass Places:\n    @router.patch("/{id}")\n'
        "    def update_place(self):\n        return 1\n\n\napp.include_router(router)\n",
    ).replace("import FastAPI", "import APIRouter, FastAPI")
    _put(repo, "backend/svc/main.py", text)
    _put(repo, "docs/plan.md", "`Places` serves `PATCH /places/{id}`.\n")
    _commit(repo)
    _put(repo, "backend/svc/main.py", text.replace("router.patch", "router.put"))
    code, out, _ = run("--fail-on-broken")
    assert any(line.startswith("docs/plan.md:1: broken: PATCH /places/{id} (") for line in _lines(out))
    assert code == 1


@pytest.mark.parametrize(
    ("doc", "text"),
    [
        (".claude/skills/jobs/SKILL.md", "Use `TaskGroup` for jobs.\n"),
        ("docs/groups.md", "[`TaskGroup`](https://docs.python.org/3/library/asyncio-task.html)\n"),
        ("docs/groups.md", "```python\nclass TaskGroup: ...\n```\n\n`TaskGroup` runs.\n"),
    ],
    ids=["skill", "linked", "declared"],
)
def test_a_platform_named_mention_the_docs_check_excuses_is_not_broken(
    repo: Path, run: Run, doc: str, text: str
) -> None:
    _put(repo, "backend/svc/groups.py", "class TaskGroup:\n    pass\n")
    _put(repo, doc, text)
    _commit(repo)
    _put(repo, "backend/svc/groups.py", "")
    _, out, _ = run()
    assert not any(line.startswith(f"{doc}:") and ": broken: " in line for line in _lines(out)), out


AUTH = """\
from fastapi import APIRouter

router = APIRouter()


@router.post("/reset")
def reset():
    return 1
"""
GONE = AUTH.replace('@router.post("/reset")\n', "")
RENAMED = AUTH.replace('"/reset"', '"/reset-confirm"')
WIRED = """\
from fastapi import APIRouter, FastAPI
from vendor_auth import library

from svc import auth

app = FastAPI()
app.include_router(library.router(), prefix="/api/auth")
app.include_router(auth.router, prefix="/api/auth")
"""
READ = WIRED.replace('app.include_router(library.router(), prefix="/api/auth")\n', "")
CALLED = WIRED.replace('app.include_router(library.router(), prefix="/api/auth")\n', "library.wire(app)\n")
MOUNTED = WIRED.replace("include_router(library.router(), prefix=", "mount(path=").replace(
    'path="/api/auth")', 'path="/api/auth", app=library.site)'
)
LOWER = WIRED.replace("app = FastAPI()\n", "# Sessions.\n\n\napp = FastAPI()\n")
MOVED = WIRED.replace(
    "app.include_router(auth.router",
    'app.include_router(tokens.router, prefix="/api/auth")\napp.include_router(auth.router',
).replace("from svc import auth", "from svc import auth, tokens")
BOTH = "from fastapi import APIRouter\n\nrouter = APIRouter()\n"
FULL = AUTH.replace('"/reset"', '"/api/auth/reset"')
INCLUDED = WIRED.replace(
    'app.include_router(auth.router, prefix="/api/auth")\n',
    'app.include_router(auth.router, prefix="/api/auth")\napp.include_router(tokens.router)\n',
).replace("from svc import auth", "from svc import auth, tokens")
WIRE = CALLED.replace("library.wire(app)", 'library.wire(app, features=["login"])')
OWN = (
    WIRED.replace("app = FastAPI()\n", 'app = FastAPI()\nsecure = APIRouter(prefix="/api/auth")\n')
    + 'app.include_router(library.limited(secure))\n\n\n@app.post("/api/auth/reset")\ndef own_reset():\n    return 1\n'
)
VARIABLE = WIRED.replace("app = FastAPI()\n", "app = FastAPI()\nsessions = library.router()\n").replace(
    "library.router(), prefix", "sessions, prefix"
)


@pytest.mark.parametrize(
    ("base", "head", "broken"),
    [
        pytest.param({"main": WIRED}, {"auth": RENAMED}, True, id="renamed"),
        pytest.param({"main": WIRED}, {"auth": GONE}, True, id="removed"),
        pytest.param({"main": CALLED}, {"auth": RENAMED}, True, id="opaque-call"),
        pytest.param({"main": WIRED}, {"main": LOWER, "auth": RENAMED}, True, id="two-modules-edited"),
        pytest.param(
            {"main": WIRED},
            {
                "main": WIRED.replace('prefix="/api/auth")\n', 'prefix="/api/session")\n').replace(
                    'library.router(), prefix="/api/session"', 'library.router(), prefix="/api/auth"'
                )
            },
            True,
            id="own-prefix-changed-beside-the-unread-include",
        ),
        pytest.param({"main": MOUNTED}, {"auth": RENAMED}, False, id="mount"),
        pytest.param({"main": READ}, {"main": WIRED, "auth": RENAMED}, False, id="include-added"),
        pytest.param(
            {"main": WIRED},
            {"main": WIRED.replace("library.router()", "library.router(tokens=True)"), "auth": RENAMED},
            False,
            id="include-reworded",
        ),
        pytest.param(
            {"main": READ},
            {"main": READ.replace("auth.router", "library.router()")},
            False,
            id="include-stops-resolving",
        ),
        pytest.param({"main": WIRED}, {"main": MOVED, "auth": GONE, "tokens": AUTH}, False, id="moved-to-a-file"),
        pytest.param(
            {"main": WIRED},
            {"auth": AUTH.replace('@router.post("/reset")', '@router.api_route("/reset", methods=["POST"])')},
            False,
            id="api-route-form",
        ),
        pytest.param(
            {"main": WIRED},
            {"auth": GONE + 'router.add_api_route("/reset", reset, methods=["POST"])\n'},
            False,
            id="add-api-route-form",
        ),
        pytest.param(
            {"main": WIRED},
            {
                "main": WIRED.replace('auth.router, prefix="/api/auth"', 'auth.router, prefix="/api"'),
                "auth": AUTH.replace('"/reset"', '"/auth/reset"'),
            },
            False,
            id="prefix-moved-into-the-path",
        ),
        pytest.param(
            {"main": INCLUDED}, {"auth": GONE, "tokens": FULL}, False, id="moved-to-a-handler-in-another-file"
        ),
        pytest.param(
            {"main": WIRED}, {"main": INCLUDED, "auth": GONE, "moved": FULL}, False, id="moved-to-an-untracked-file"
        ),
        pytest.param(
            {"main": WIRED, "auth": AUTH + '\n\n@router.post("/{action}")\ndef act(action: str):\n    return 2\n'},
            {"auth": GONE + '\n\n@router.post("/{action}")\ndef act(action: str):\n    return 2\n'},
            False,
            id="a-parameter-route-still-fits",
        ),
        pytest.param(
            {"main": WIRED},
            {"main": WIRED + 'app.mount("/api/auth", library.site)\n', "auth": GONE},
            False,
            id="mount-added",
        ),
        pytest.param(
            {"main": WIRED.replace('library.router(), prefix="/api/auth"', 'library.router(), prefix="/api/v2"')},
            {"main": WIRED, "auth": GONE},
            False,
            id="unread-include-moved-onto-the-path",
        ),
        pytest.param(
            {"main": WIRE},
            {"main": WIRE.replace('["login"]', '["login", "reset"]'), "auth": GONE},
            False,
            id="unread-call-arguments-changed",
        ),
        pytest.param(
            {"main": WIRED, "wiring": "FEATURES = [1]\n"},
            {"wiring": "FEATURES = [1, 2]\n", "auth": GONE},
            True,
            id="settings-in-another-file",
        ),
        pytest.param(
            {"main": INCLUDED},
            {
                "auth": GONE,
                "tokens": 'from fastapi import APIRouter\n\nrouter = APIRouter(prefix="/api/auth/reset")\n'
                '\n\n@router.post("")\ndef reset():\n    return 1\n',
            },
            False,
            id="moved-to-an-empty-path",
        ),
        pytest.param(
            {"main": WIRED},
            {"auth": GONE, "../pyproject.toml": '[project]\nname = "x"\n'},
            True,
            id="dependency-file-changed",
        ),
        pytest.param(
            {"main": OWN, "auth": GONE},
            {"main": OWN.replace('"/api/auth/reset")', '"/api/auth/again")')},
            True,
            id="repathed-on-the-app",
        ),
        pytest.param(
            {"main": WIRED},
            {"auth": GONE, "../tests/test_auth.py": "AUTH = 1\n", "../web/api.ts": "export {};\n"},
            True,
            id="tests-and-frontend-changed",
        ),
        pytest.param(
            {"main": WIRED, "../shared/routes": BOTH},
            {"auth": GONE, "../shared/routes.py": AUTH},
            False,
            id="moved-into-a-file-outside-the-package",
        ),
        pytest.param(
            {"main": WIRED, "../shared/routes": AUTH},
            {"auth": GONE, "../shared/routes.py": AUTH + "\nLIMIT = 1\n"},
            True,
            id="a-handler-the-other-file-already-had",
        ),
        pytest.param(
            {"main": WIRED, "../shared/routes": BOTH},
            {"auth": GONE, "../shared/routes.py": BOTH + "\n\ndef reset():\n    return 1\n"},
            True,
            id="a-plain-function-of-the-handler-s-name",
        ),
        pytest.param(
            {"main": WIRED, "tokens": BOTH},
            {"auth": GONE, "tokens": AUTH},
            True,
            id="moved-to-a-router-of-the-package-nobody-includes",
        ),
        pytest.param(
            {"main": WIRED, "../shared/routes": BOTH},
            {"auth": GONE, "../shared/routes.py": AUTH.replace('"/reset"', '"/invoices"')},
            True,
            id="another-path-under-the-handler-s-name",
        ),
        pytest.param(
            {"main": WIRED, "../shared/routes": BOTH},
            {"auth": GONE, "../shared/routes.py": AUTH.replace("router.post", "router.get")},
            True,
            id="another-method-under-the-handler-s-name",
        ),
        pytest.param(
            {"main": WIRED, "../shared/routes": BOTH},
            {
                "auth": GONE,
                "../shared/routes.py": BOTH
                + '\n\n@router.api_route(path=PREFIX, methods=["POST"])\nasync def reset():\n    return 1\n',
            },
            False,
            id="moved-behind-a-path-only-a-run-tells",
        ),
    ],
)
def test_a_removed_route_under_an_unread_router(
    repo: Path, run: Run, base: dict[str, str], head: dict[str, str], *, broken: bool
) -> None:
    for name, text in {"auth": AUTH, "tokens": BOTH, **base}.items():
        _put(repo, f"backend/svc/{name}.py", text)
    _put(repo, "docs/auth.md", "The client calls `POST /api/auth/reset`.\n")
    _commit(repo)
    for name, text in head.items():
        _put(repo, f"backend/{name[3:]}" if name[0] == "." else f"backend/svc/{name}.py", text)
    _, out, _ = run()
    assert any(line.startswith("docs/auth.md:1: broken: ") for line in _lines(out)) is broken


def test_a_doc_that_could_not_be_read_hides_no_route(repo: Path, run: Run, monkeypatch: pytest.MonkeyPatch) -> None:
    def failing(*_: object) -> None:
        raise TypeError("planted")

    monkeypatch.setattr(doc_sites.Site, "resolve", failing)
    for name, text in {"auth": AUTH, "main": WIRED}.items():
        _put(repo, f"backend/svc/{name}.py", text)
    _put(repo, "docs/.vitepress/config.ts", "export default { cleanUrls: true };\n")
    _put(repo, "docs/auth.md", "The client calls `POST /api/auth/reset`.\n\nSee [`gone()`](missing-page).\n")
    _commit(repo)
    _put(repo, "backend/svc/auth.py", GONE)
    _, out, _ = run()

    assert any(line.startswith("docs/auth.md:1: broken: ") for line in _lines(out)), out


def test_a_file_outside_the_backend_that_could_not_be_read_hides_no_route(repo: Path, run: Run) -> None:
    for name, text in {"auth": AUTH, "tokens": BOTH, "main": CALLED}.items():
        _put(repo, f"backend/svc/{name}.py", text)
    _put(repo, "web/api.py", "")
    _put(repo, "docs/auth.md", "The client calls `POST /api/auth/reset`.\n\n`Printer.save` stores it.\n")
    _commit(repo)
    _put(repo, "backend/svc/auth.py", RENAMED)
    (repo / "web/api.py").chmod(0)
    _, out, _ = run()

    assert any(line.startswith("docs/auth.md:1: broken: ") for line in _lines(out)), out


def test_a_removed_route_is_judged_against_every_change_not_only_the_ones_asked_about(repo: Path) -> None:
    for name, text in {"auth": AUTH, "tokens": BOTH, "main": WIRED}.items():
        _put(repo, f"backend/svc/{name}.py", text)
    _put(repo, "docs/auth.md", "The client calls `POST /api/auth/reset`.\n")
    _commit(repo)
    _put(repo, "backend/svc/auth.py", GONE)
    config, head = _analysis(repo)
    asked = [git_history.FileChange("M", "backend/svc/auth.py")]
    broken = doc_impact.analyze(repo, config, "base", "HEAD", head, changes=asked).impacts
    assert [impact.cls for impact in broken] == ["broken"]
    _put(repo, "backend/svc/moved.py", AUTH)
    assert doc_impact.analyze(repo, config, "base", "HEAD", head, changes=asked).silent


@pytest.mark.parametrize(
    ("new_file", "reported"),
    [
        pytest.param(FULL.replace("def reset", "def request_reset"), False, id="literal-path"),
        pytest.param('@router.post("")\ndef create():\n    return 1\n', False, id="empty-path"),
        pytest.param("@router.post(PATH)\ndef create():\n    return 1\n", False, id="constant-path"),
        pytest.param('api.add_api_route("", create)\n', False, id="add-api-route"),
        pytest.param("def half_typed(:\n", False, id="syntax-error"),
        pytest.param("def helper():\n    return 1\n", True, id="no-route"),
    ],
)
def test_a_removed_route_an_untracked_file_may_declare_is_not_broken(
    repo: Path, run: Run, new_file: str, *, reported: bool
) -> None:
    for name, text in {"auth": AUTH, "tokens": BOTH, "main": CALLED}.items():
        _put(repo, f"backend/svc/{name}.py", text)
    _put(repo, "docs/auth.md", "The client calls `POST /api/auth/reset`.\n")
    _commit(repo)
    session = {"session_id": "s1", "cwd": str(repo)}
    hooks.respond("session-start", session | {"hook_event_name": "SessionStart", "source": "startup"})
    _put(repo, "backend/svc/auth.py", GONE)
    _put(repo, "backend/svc/moved.py", new_file)
    assert any(": broken: " in line for line in _lines(run()[1])) is reported
    stopped = hooks.respond("stop", session | {"hook_event_name": "Stop", "stop_hook_active": False})
    assert ("POST /api/auth/reset" in str(stopped)) is reported


@pytest.mark.os_dependent
@pytest.mark.parametrize(
    ("locked", "reported"),
    [pytest.param(True, False, id="unreadable"), pytest.param(False, True, id="editor-lock-link")],
)
def test_an_untracked_path_that_cannot_be_read_does_not_end_the_report(
    repo: Path, run: Run, *, locked: bool, reported: bool
) -> None:
    for name, text in {"auth": AUTH, "tokens": BOTH, "main": CALLED}.items():
        _put(repo, f"backend/svc/{name}.py", text)
    _put(repo, "docs/auth.md", "The client calls `POST /api/auth/reset`.\n")
    _commit(repo)
    _put(repo, "backend/svc/auth.py", GONE)
    if locked:
        _put(repo, "backend/svc/moved.py", "def helper():\n    return 1\n")
        (repo / "backend/svc/moved.py").chmod(0)
    else:
        (repo / "backend/svc/.#auth.py").symlink_to("someone@host.1234")
    assert any(": broken: " in line for line in _lines(run()[1])) is reported


@pytest.mark.os_dependent
def test_a_page_mention_is_not_broken_because_the_pages_could_not_be_read(repo: Path, run: Run) -> None:
    for name, text in {"auth": AUTH, "tokens": BOTH, "main": CALLED}.items():
        _put(repo, f"backend/svc/{name}.py", text)
    _put(repo, ".stack-intel/config.toml", FRONTEND_CONFIG + '\n[frontend.pages]\nkind = "next-app"\n')
    _put(repo, "web/tsconfig.json", "{}\n")
    _put(repo, "web/routes/settings/page.tsx", "export default function Settings() { return null }\n")
    (repo / "web/app").symlink_to("routes")
    _put(repo, "docs/auth.md", "The call is `POST /api/auth/reset`.\n\nThe page is `/api/auth/reset`.\n")
    _commit(repo)
    _put(repo, "backend/svc/auth.py", GONE)
    broken = [line for line in _lines(run()[1]) if ": broken: " in line]
    assert [line.split(":")[1] for line in broken] == ["1"], broken


@pytest.mark.parametrize(
    "change",
    [
        pytest.param(("rm", "-q", "skills/s/pipeline.md"), id="deleted"),
        pytest.param(("mv", "skills/s/pipeline.md", "skills/s/flow.md"), id="renamed"),
        pytest.param(None, id="heading-removed"),
        pytest.param(("mv", "skills/s/SKILL.md", "skills/t/SKILL.md"), id="doc-moved"),
    ],
)
def test_a_break_of_a_link_through_the_skill_folder_is_listed(
    repo: Path, run: Run, change: tuple[str, ...] | None
) -> None:
    _put(repo, "skills/s/SKILL.md", "---\nname: s\n---\n[steps](${CLAUDE_SKILL_DIR}/pipeline.md#steps)\n")
    _put(repo, "skills/s/pipeline.md", "## Steps\n\nRun them in order, one after another.\n")
    _put(repo, "skills/t/other.md", "Other.\n")
    _put(repo, ".stack-intel/config.toml", CONFIG.replace("scope = [", 'scope = ["skills/**", '))
    _commit(repo)
    if change is None:
        _put(repo, "skills/s/pipeline.md", "Run them in order, one after another.\n")
        _git(repo, "add", "-A")
    else:
        _git(repo, *change)
    _, out, _ = run("--staged")
    assert any(": broken: " in line and "SKILL.md" in line for line in _lines(out)), out


def test_a_link_to_a_name_that_holds_a_percent_sign_is_read_once(repo: Path, run: Run) -> None:
    _put(repo, "docs/a%20b.md", "A.\n")
    _put(repo, "docs/i.md", "See `a%20b.md` and [a](a%2520b.md).\n")
    _commit(repo)
    _git(repo, "rm", "-q", "docs/a%20b.md")
    _, out, _ = run("--staged")
    assert any(line.startswith("docs/i.md:1: broken: a%20b.md") for line in _lines(out)), out


def test_a_staged_only_scope_ignores_unstaged_edits(repo: Path, run: Run) -> None:
    _put(repo, "backend/svc/models.py", MODELS.replace('def render_page():\n    return "page"\n', ""))
    _git(repo, "add", "backend/svc/models.py")
    _put(repo, "backend/svc/util.py", "def util():\n    return 2\n")
    (repo / "docs/api.md").write_text(DOC.replace("`Printer.reset`", "`Printer.gone`"))
    _, staged, _ = run("--staged")
    assert [line.split(": ")[1] for line in _lines(staged)] == ["broken"]
    assert "render_page" in staged
    assert "Printer.gone" not in staged
    _, work_tree, _ = run()
    assert "Printer.gone" in work_tree


def test_fail_on_broken_sets_the_exit_code_only_for_broken_impacts(repo: Path, run: Run) -> None:
    _put(repo, "backend/svc/models.py", MODELS.replace("def save(self, force: bool = False):", "def save(self, a=1):"))
    assert run("--fail-on-broken")[0] == 0
    _put(repo, "backend/svc/models.py", MODELS.replace('def render_page():\n    return "page"\n', ""))
    assert run()[0] == 0
    assert run("--fail-on-broken")[0] == 1


def test_a_staged_fail_is_a_listing_while_unrelated_work_in_progress_exists(repo: Path, run: Run) -> None:
    _put(repo, "backend/svc/models.py", MODELS.replace('def render_page():\n    return "page"\n', ""))
    _git(repo, "add", "backend/svc/models.py")
    code, out, err = run("--staged", "--fail-on-broken")
    assert code == 1
    assert "render_page" in out
    _put(repo, "backend/svc/util.py", "def util():\n    return 2\n")
    code, out, err = run("--staged", "--fail-on-broken")
    assert code == 0
    assert "render_page" in out
    assert "unstaged changes present; not failing" in err
    document = json.loads(run("--staged", "--fail-on-broken", "--json")[1])
    assert [n["kind"] for n in document["limitations"]] == ["unstaged_changes_present"]


def test_a_staged_mention_only_an_untracked_file_defines_is_a_note(repo: Path, run: Run) -> None:
    """Not broken, since the work tree defines it, and not silent: the note says to add the file."""
    _put(repo, "backend/svc/export.py", "def render_csv():\n    return ''\n")
    _put(repo, "docs/api.md", DOC + "- `render_csv()` exports a printer list.\n")
    _git(repo, "add", "docs/api.md")
    code, out, err = run("--staged", "--fail-on-broken", "--json")
    assert code == 0, err
    document = json.loads(out)
    assert document["impacts"] == []
    assert [(n["kind"], n["file"]) for n in document["limitations"]] == [
        ("untracked_code_file", "backend/svc/export.py")
    ]
    assert "git add backend/svc/export.py" in document["limitations"][0]["message"]


def test_an_untracked_file_under_the_code_root_also_stops_a_staged_fail(repo: Path, run: Run) -> None:
    _put(repo, "backend/svc/models.py", MODELS.replace('def render_page():\n    return "page"\n', ""))
    _git(repo, "add", "backend/svc/models.py")
    _put(repo, "backend/svc/scratch.py", "x = 1\n")
    assert run("--staged", "--fail-on-broken")[0] == 0
    _put(repo, "notes.txt", "outside any root\n")
    (repo / "backend/svc/scratch.py").unlink()
    assert run("--staged", "--fail-on-broken")[0] == 1


def test_an_old_broken_reference_on_an_unchanged_line_of_a_changed_doc_is_not_listed(repo: Path, run: Run) -> None:
    _put(repo, "docs/api.md", DOC + "\nSee `backend/svc/old.py`.\n")
    _commit(repo, "old broken")
    _put(repo, "docs/api.md", DOC + "\nSee `backend/svc/old.py`.\n\nAlso `backend/svc/new.py`.\n")
    _, out, _ = run()
    assert _lines(out) == [
        (
            "docs/api.md:10: broken: `backend/svc/new.py` (not found under the repository root). "
            "Fix: remove the mention, or add backend/svc/new.py"
        )
    ]


def test_a_committed_removal_is_found_against_an_earlier_base(repo: Path, run: Run) -> None:
    _put(repo, "backend/svc/models.py", MODELS.replace('def render_page():\n    return "page"\n', ""))
    _commit(repo, "remove")
    assert run()[1] == ""
    code, out, _ = run("--base", "HEAD~1", "--fail-on-broken")
    assert code == 1
    assert "render_page" in out


def test_a_relative_link_that_a_doc_move_broke_is_broken_and_an_old_broken_link_is_not(repo: Path, run: Run) -> None:
    _put(repo, "docs/guide.md", "# Guide\n\nSee [other](other.md) and [gone](gone.md).\n")
    _commit(repo, "guide")
    (repo / "docs/sub").mkdir()
    _git(repo, "mv", "docs/guide.md", "docs/sub/guide.md")
    code, out, _ = run()
    assert code == 0
    assert _lines(out) == [
        (
            "docs/sub/guide.md:3: broken: other.md (docs/sub/guide.md was moved from docs/guide.md, where "
            "other.md resolved). "
            "Fix: point the link at ../other.md"
        )
    ]


def test_a_removed_script_with_a_bun_mention_is_changed_not_broken(repo: Path, run: Run) -> None:
    _put(repo, "package.json", json.dumps({"scripts": {"dev": "vite", "build": "vite build"}}))
    _put(repo, "README.md", "Run `bun run dev` or `bun run build`.\n")
    _commit(repo, "scripts")
    _put(repo, "package.json", json.dumps({"scripts": {"build": "vite build"}}))
    code, out, _ = run("--fail-on-broken")
    assert code == 0
    assert _lines(out) == ["README.md:1: changed: `bun run dev` (script `dev` was removed from package.json)"]


def test_a_removed_route_path_breaks_the_doc_that_names_it(repo: Path, run: Run) -> None:
    _put(repo, "backend/svc/main.py", MAIN.replace("/api/printers/{id}/test", "/api/printers/{id}/check"))
    _, out, _ = run()
    lines = _lines(out)
    assert len(lines) == 1
    assert lines[0].startswith("docs/api.md:3: broken: POST /api/printers/{id}/test (the route path ")
    assert "/api/printers/{id}/test was removed from backend/svc/main.py" in lines[0]
    assert ". Fix: " in lines[0]


def test_a_moved_definition_is_not_a_removal(repo: Path, run: Run) -> None:
    models = MODELS.replace('def render_page():\n    return "page"\n', "")
    _put(repo, "backend/svc/models.py", models)
    _put(repo, "backend/svc/pages.py", 'def render_page():\n    return "page"\n')
    _, out, _ = run()
    assert "render_page" not in out


def test_nothing_relevant_changed_prints_nothing_and_loads_no_analysis(repo: Path, run: Run) -> None:
    _put(repo, "notes.txt", "x\n")
    _put(repo, "scripts/run.sh", "echo\n")
    assert run() == (0, "", "")
    assert run("--json") == (0, "", "")
    assert run("--staged", "--fail-on-broken") == (0, "", "")


@budget
def test_nothing_relevant_changed_answers_within_the_budget(repo: Path) -> None:
    _put(repo, "notes.txt", "x\n")
    started = time.perf_counter()
    done = subprocess.run(
        ["stack-intel", "doc-impact", "--repo-root", str(repo)], capture_output=True, text=True, check=False
    )
    assert done.stdout == ""
    assert time.perf_counter() - started < 0.15


def test_a_shallow_clone_without_the_base_is_a_limitation_and_exit_zero(
    repo: Path, tmp_path: Path, run: Run, capsys: pytest.CaptureFixture[str]
) -> None:
    _put(repo, "later.md", "x\n")
    _commit(repo, "later")
    clone = tmp_path / "clone"
    subprocess.run(["git", "clone", "-q", "--depth", "1", f"file://{repo}", str(clone)], check=True)
    first = _git(repo, "rev-list", "--max-parents=0", "HEAD")
    capsys.readouterr()
    code = cli.main(["doc-impact", "--repo-root", str(clone), "--base", first, "--fail-on-broken"])
    out, err = capsys.readouterr()
    assert code == 0
    assert out == ""
    assert "doc-impact: history_unavailable:" in err
    assert "shallow clone" in err
    code = cli.main(["doc-impact", "--repo-root", str(clone), "--base", first, "--json"])
    document = json.loads(capsys.readouterr().out)
    assert code == 0
    assert document["impacts"] == []
    assert document["limitations"][0]["kind"] == "history_unavailable"


def _impacts(root: Path, *args: str, capsys: pytest.CaptureFixture[str]) -> tuple[int, dict[str, Any]]:
    capsys.readouterr()
    code = cli.main(["doc-impact", "--repo-root", str(root), *args, "--json"])
    out = capsys.readouterr().out
    return code, json.loads(out) if out else {"impacts": [], "limitations": []}


def test_a_partial_clone_without_its_remote_reads_the_base_as_limited_and_never_fetches(
    repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    first = _git(repo, "rev-parse", "HEAD")
    grown = MODELS + "\n\ndef extra():\n    return 4\n"
    _put(repo, "backend/svc/models.py", grown)
    _commit(repo, "grow")
    subprocess.run(["git", "clone", "-q", "--no-local", f"file://{repo}", str(tmp_path / "full")], check=True)
    clone = partial_clone(repo, tmp_path / "partial")
    repo.rename(tmp_path / "gone")
    trace = tmp_path / "trace"
    monkeypatch.setenv("GIT_TRACE", str(trace))

    plain = {key: value for key, value in os.environ.items() if key != "GIT_NO_LAZY_FETCH"}
    lazy = subprocess.run(
        ["git", "-C", str(clone), "cat-file", "blob", f"{first}:backend/svc/models.py"],
        env=plain,
        capture_output=True,
        check=False,
    )
    assert lazy.returncode != 0
    assert re.search(r"\bfetch\b", trace.read_text())
    trace.write_text("")

    code, document = _impacts(tmp_path / "full", "--base", first, capsys=capsys)
    assert code == 0
    assert document["limitations"] == []
    code, limited = _impacts(clone, "--base", first, capsys=capsys)
    assert code == 0
    assert limited["impacts"] == []
    assert [note["kind"] for note in limited["limitations"]] == ["history_unavailable"]
    assert "partial clone" in limited["limitations"][0]["message"]

    removed = grown.replace('def render_page():\n    return "page"\n', "")
    verdicts = []
    for root in (tmp_path / "full", clone):
        _put(root, "backend/svc/models.py", removed)
        code, document = _impacts(root, "--fail-on-broken", capsys=capsys)
        verdicts.append(
            [(impact["doc"], impact["line"], impact["class"], impact["text"]) for impact in document["impacts"]]
        )
        assert (code, document["limitations"]) == (1, [])
    assert verdicts[0] == verdicts[1]
    assert verdicts[0]
    assert not re.search(r"\bfetch\b", trace.read_text())


def test_a_makefile_a_sparse_partial_clone_lacks_is_unknown_and_never_a_removed_target(
    repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _put(repo, "sub/GNUmakefile", "lint:\n\techo gnu\n")
    _put(repo, "sub/Makefile", "lint:\n\techo plain\n\nbuild:\n\techo b\n")
    _put(repo, "docs/run.md", "# Run\n\nRun `make -C sub lint` before a commit.\n")
    _commit(repo, "makefiles")
    subprocess.run(["git", "config", "uploadpack.allowFilter", "true"], cwd=repo, check=True)
    clone = tmp_path / "clone"
    subprocess.run(
        ["git", "clone", "-q", "--filter=blob:none", "--no-checkout", "--no-local", f"file://{repo}", str(clone)],
        check=True,
    )
    patterns = ["/.stack-intel/", "/backend/", "/docs/", "/AGENTS.md", "/sub/Makefile"]
    _git(clone, "sparse-checkout", "set", "--no-cone", *patterns)
    _git(clone, "checkout", "-q", "HEAD")
    assert not (clone / "sub" / "GNUmakefile").exists()
    repo.rename(tmp_path / "gone")
    trace = tmp_path / "trace"
    monkeypatch.setenv("GIT_TRACE", str(trace))

    _put(clone, "sub/Makefile", "build:\n\techo b\n")
    _git(clone, "add", "sub/Makefile")
    capsys.readouterr()
    code = cli.main(["doc-impact", "--repo-root", str(clone), "--staged", "--fail-on-broken", "--json"])
    out = capsys.readouterr().out
    document = json.loads(out) if out else {"impacts": []}
    assert code == 0
    assert [impact for impact in document["impacts"] if impact["class"] == "broken"] == []
    assert not re.search(r"\bfetch\b", trace.read_text())


def test_a_failed_check_of_the_partial_clone_is_its_own_limitation(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    first = _git(repo, "rev-parse", "HEAD")
    _put(repo, "later.md", "x\n")
    _commit(repo, "later")
    monkeypatch.setattr(git_history, "partial_clone", lambda root: True)
    monkeypatch.setattr(git_history, "lacks_objects", lambda root, base: None)
    scope, note = doc_impact.resolve_scope(repo, "base", first)
    assert scope is None
    assert note is not None
    assert note["kind"] == "history_unavailable"
    assert "could not check" in note["message"]
    assert "has not downloaded" not in note["message"]
    monkeypatch.setattr(git_history, "lacks_objects", lambda root, base: False)
    scope, note = doc_impact.resolve_scope(repo, "base", first)
    assert scope is not None
    assert scope.base == first
    assert note is None


def test_an_unknown_base_is_a_limitation_too(run: Run) -> None:
    code, out, err = run("--base", "no-such-branch", "--fail-on-broken")
    assert (code, out) == (0, "")
    assert "history_unavailable" in err


def test_usage_errors_exit_two(run: Run) -> None:
    assert run("--json", "--format", "markdown")[0] == 2
    assert run("--base=-x")[0] == 2
    with pytest.raises(SystemExit) as raised:
        cli.main(["doc-impact", "--staged", "--base", "HEAD"])
    assert raised.value.code == 2


def test_json_carries_the_contract(repo: Path, run: Run) -> None:
    base = git_history.head_commit(repo)
    _put(repo, "backend/svc/models.py", MODELS.replace('def render_page():\n    return "page"\n', ""))
    code, out, _ = run("--json")
    document = json.loads(out)
    assert code == 0
    assert document["schema_version"] == 1
    assert document["scope"] == "base"
    assert document["base"] == base
    assert document["limitations"] == []
    (impact,) = document["impacts"]
    assert set(impact) == {"doc", "line", "kind", "text", "class", "cause", "fix", "agent_file", "fails"}
    assert (impact["doc"], impact["line"], impact["kind"], impact["class"]) == ("docs/api.md", 5, "symbol", "broken")
    assert impact["agent_file"] is False
    assert impact["fails"] is True
    assert impact["fix"]


def test_an_agent_file_is_marked_in_the_json(repo: Path, run: Run) -> None:
    _put(repo, "AGENTS.md", "# Agents\n\nRead `docs/missing.md`.\n")
    document = json.loads(run("--json")[1])
    assert [(i["doc"], i["agent_file"]) for i in document["impacts"]] == [("AGENTS.md", True)]


def test_markdown_is_a_table_with_escaped_cells(repo: Path, run: Run) -> None:
    _put(repo, "docs/api.md", DOC + "\nSee [the table](a|b.md).\n")
    code, out, _ = run("--format", "markdown")
    lines = _lines(out)
    assert code == 0
    assert lines[0] == "### Docs impact: 1 broken, 0 changed"
    assert lines[2].startswith("| Class | Where |")
    assert all(line.startswith("| ") for line in lines[2:])
    assert "a\\|b.md" in out


def test_the_text_output_is_capped_and_json_is_not(repo: Path, run: Run) -> None:
    for number in range(25):
        _put(repo, f"docs/extra/page-{number}.md", f"# Page {number}\n")
    _put(repo, "docs/index.md", "".join(f"- [page {n}](extra/page-{n}.md)\n" for n in range(25)))
    _commit(repo, "pages")
    for number in range(25):
        (repo / f"docs/extra/page-{number}.md").unlink()
    _, out, _ = run()
    lines = _lines(out)
    assert len(lines) == doc_impact.MAX_LINES + 1
    assert lines[-1] == "… 5 more (--json for all)"
    assert len(json.loads(run("--json")[1])["impacts"]) == 25
    markdown = _lines(run("--format", "markdown")[1])
    assert markdown[-1] == "… 5 more (--json for all)"
    assert len([line for line in markdown if line.startswith("| ")]) == doc_impact.MAX_LINES + 2


def test_the_markdown_cap_line_is_not_a_table_row(repo: Path, run: Run) -> None:
    for number in range(25):
        _put(repo, f"docs/extra/page-{number}.md", f"# Page {number}\n")
    _put(repo, "docs/index.md", "".join(f"- [page {n}](extra/page-{n}.md)\n" for n in range(25)))
    _commit(repo, "pages")
    for number in range(25):
        (repo / f"docs/extra/page-{number}.md").unlink()
    lines = run("--format", "markdown")[1].splitlines()
    assert lines[-2:] == ["", "… 5 more (--json for all)"]
    assert lines[-3].startswith("| ")


def test_control_characters_in_a_doc_never_reach_the_output(repo: Path, run: Run) -> None:
    _put(repo, "docs/api.md", DOC + "\n`docs/gone\x1b[31m.md`\n")
    _, out, _ = run()
    assert "\x1b" not in out


class _Counting(doc_impact.RuntimeHead):
    def __init__(self, repo: Path) -> None:
        super().__init__(repo, None)
        self.asked: list[Sequence[str]] = []
        self.options: list[tuple[Lines | None, bool]] = []
        self.wanted: list[Loaded | None] = []

    @override
    def report(
        self,
        docs: Sequence[str],
        *,
        lines: Lines | None = None,
        symbols: bool = False,
        wanted: Loaded | None = None,
        history_for: Callable[[Draft], bool] | None = None,
    ) -> DocReportResult:
        self.asked.append(list(docs))
        self.options.append((lines, symbols))
        self.wanted.append(wanted)
        return super().report(docs, lines=lines, symbols=symbols, wanted=wanted, history_for=history_for)


def _analysis(repo: Path) -> tuple[Any, _Counting]:
    return load_config(repo, None), _Counting(repo)


@pytest.mark.parametrize(
    ("file", "source", "symbols"),
    [
        ("backend/svc/main.py", MAIN.replace("printers/{id}/test", "printers/{id}/probe"), False),
        ("backend/svc/models.py", MODELS.replace('def render_page():\n    return "page"\n', ""), True),
        ("docs/api.md", DOC + "\nSee `render_page()` too.\n", True),
    ],
    ids=["a route path", "a removed definition", "a written doc line"],
)
def test_broken_impacts_alone_ask_for_symbols_only_when_one_can_break(
    repo: Path, file: str, source: str, *, symbols: bool
) -> None:
    config, head = _analysis(repo)
    _put(repo, file, source)
    doc_impact.analyze(repo, config, "base", "HEAD", head, broken_only=True)
    assert [wanted is not None and wanted.symbols for wanted in head.wanted] == [symbols]


@pytest.mark.parametrize(
    "mention",
    [
        "`backend/svc/util.py`",
        "`svc/util.py`",
        "[util](../backend/svc/util.py)",
        "[util](/backend/svc/util.py)",
        "`backend/svc/util.py:2`",
        "`backend/svc/util.py::util`",
        "`render_page()`",
        "`Printer.reset`",
    ],
)
def test_broken_impacts_alone_word_a_fix_as_the_whole_report_does(repo: Path, mention: str) -> None:
    _put(repo, "docs/api.md", f"# API\n\n- See {mention}.\n")
    _commit(repo)
    _git(repo, "mv", "backend/svc/util.py", "backend/svc/helpers.py")
    _put(repo, "backend/svc/models.py", "class Printer:\n    pass\n")
    config, head = _analysis(repo)
    narrow = doc_impact.analyze(repo, config, "base", "HEAD", head, broken_only=True)
    whole = doc_impact.analyze(repo, config, "base", "HEAD", head)
    assert narrow.impacts
    assert narrow.impacts == tuple(impact for impact in whole.impacts if impact.cls == "broken")


@pytest.mark.parametrize("earlier", ["the doc moved back", "a page moved away"])
def test_broken_impacts_alone_name_where_a_moved_doc_s_link_went(repo: Path, earlier: str) -> None:
    back = earlier == "the doc moved back"
    (repo / "guides").mkdir()
    if back:
        _put(repo, "guides/guide.md", "# Guide\n\nSee [spec](spec.md).\n")
        _put(repo, "guides/spec.md", "# The interface\n\nWhat it takes and what it gives back.\n")
        _commit(repo)
        for name in ("guide.md", "spec.md"):
            _git(repo, "mv", f"guides/{name}", f"docs/{name}")
    else:
        _put(repo, "guides/spec.md", "# The interface\n\nWhat it takes and what it gives back.\n")
        _commit(repo)
        _git(repo, "mv", "guides/spec.md", "docs/http.md")
        _put(repo, "docs/guide.md", "# Guide\n\nSee [spec](spec.md).\n")
        _put(repo, "docs/spec.md", "# Another\n\nNothing to do with the first one.\n")
    _commit(repo)
    (repo / "guides").mkdir(exist_ok=True)
    _git(repo, "mv", "docs/guide.md", "guides/guide.md")
    if back:
        _git(repo, "mv", "docs/spec.md", "docs/http.md")
    else:
        _git(repo, "rm", "-q", "docs/spec.md")
    _put(repo, ".stack-intel/config.toml", CONFIG.replace('"docs/**/*.md"', '"docs/**/*.md", "guides/**/*.md"'))
    config, head = _analysis(repo)
    narrow = doc_impact.analyze(repo, config, "base", "HEAD", head, broken_only=True)
    whole = doc_impact.analyze(repo, config, "base", "HEAD", head)
    assert ["renamed to" in (impact.fix or "") for impact in narrow.impacts if impact.kind == "link"] == [True]
    assert narrow.impacts == tuple(impact for impact in whole.impacts if impact.cls == "broken")


@pytest.mark.parametrize(
    ("written", "traced"),
    [("", []), ("\nAnd `app/rules.py` again.\n", ["app/rules.py"])],
    ids=["an old line", "a written line"],
)
def test_broken_impacts_alone_trace_only_what_they_list(
    repo: Path, monkeypatch: pytest.MonkeyPatch, written: str, traced: list[str]
) -> None:
    _put(repo, "app/rules.py", "def rules():\n    return 1\n")
    doc = DOC + "- Rules live in `app/rules.py`.\n"
    _put(repo, "docs/api.md", doc)
    _commit(repo)
    _git(repo, "mv", "app/rules.py", "app/terms.py")
    _commit(repo)
    _put(repo, "docs/api.md", doc + written)
    _put(repo, "backend/svc/models.py", MODELS.replace('def render_page():\n    return "page"\n', ""))
    asked: list[str] = []
    search = git_history.HistoryReader.renamed_paths

    def spy(reader: git_history.HistoryReader, paths: Sequence[str]) -> None:
        asked.extend(paths)
        search(reader, paths)

    monkeypatch.setattr(git_history.HistoryReader, "renamed_paths", spy)
    config, head = _analysis(repo)
    doc_impact.analyze(repo, config, "base", "HEAD", head, broken_only=True)
    assert sorted({path for path in asked if path == "app/rules.py"}) == traced


def test_a_doc_that_never_names_what_changed_is_not_asked_for(repo: Path) -> None:
    config, head = _analysis(repo)
    _put(repo, "backend/svc/models.py", MODELS.replace('def render_page():\n    return "page"\n', ""))
    report = doc_impact.analyze(repo, config, "base", "HEAD", head)
    assert [(i.doc, i.cls) for i in report.impacts] == [("docs/api.md", "broken")]
    assert head.asked == [["docs/api.md"]]


def test_a_change_no_doc_names_never_loads_the_analysis(repo: Path) -> None:
    config, head = _analysis(repo)
    _put(repo, "backend/svc/util.py", "def util():\n    return 2\n\n\ndef undocumented_helper():\n    return 3\n")
    report = doc_impact.analyze(repo, config, "base", "HEAD", head)
    assert report.silent
    assert head.asked == []


def test_an_unrelated_change_costs_no_git_grep_and_no_report(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    config, head = _analysis(repo)
    calls: list[tuple[str, ...]] = []
    real = git_history.git_bytes

    def counting(root: Path, *args: str, **kwargs: Any) -> tuple[int | None, bytes]:
        calls.append(args)
        return real(root, *args, **kwargs)

    monkeypatch.setattr(git_history, "git_bytes", counting)
    _put(repo, "notes.txt", "x\n")
    assert doc_impact.analyze(repo, config, "base", "HEAD", head).silent
    assert head.asked == []
    assert not any("grep" in call for call in calls)


FRONTEND_CONFIG = (
    CONFIG
    + """
[frontend]
root = "web"
tsconfig = "web/tsconfig.json"
"""
)


def test_a_removed_and_a_changed_typescript_definition_are_found_through_the_helper(
    repo: Path, run: Run, typescript_toolchain: ts_bridge.Toolchain, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(ts_bridge.TS_DIR_ENV, str(typescript_toolchain.typescript_dir))
    _put(repo, ".stack-intel/config.toml", FRONTEND_CONFIG)
    _put(repo, "web/tsconfig.json", "{}\n")
    _put(
        repo,
        "web/lib/price.ts",
        "export function formatPrice(value: number): string {\n  return String(value)\n}\n\n"
        "export function roundPrice(value: number): number {\n  return value\n}\n",
    )
    _put(repo, "docs/web.md", "Use `formatPrice()` and `roundPrice()`.\n")
    _commit(repo, "web")
    _put(
        repo,
        "web/lib/price.ts",
        "export function roundPrice(value: number, digits: number): number {\n  return value\n}\n",
    )
    code, out, err = run()
    assert code == 0
    assert err == ""
    lines = _lines(out)
    assert len(lines) == 2
    assert lines[0].startswith("docs/web.md:1: broken: `formatPrice()` (formatPrice was removed from web/lib/price.ts)")
    assert lines[1] == "docs/web.md:1: changed: `roundPrice()` (signature changed in web/lib/price.ts:1)"


def _models_without_render_page() -> str:
    return MODELS.replace('def render_page():\n    return "page"\n', "")


def test_an_anchor_that_failed_before_is_not_broken_by_an_edit_of_its_target(repo: Path, run: Run) -> None:
    _put(repo, "docs/guide.md", "# Guide\n\n## Setup\n\nText.\n")
    _put(repo, "docs/links.md", "See [old](guide.md#no-such-heading) and [setup](guide.md#setup).\n")
    _commit(repo, "links")
    _put(repo, "docs/guide.md", "# Guide\n\n## Setup\n\nText.\n\nAnother paragraph.\n")
    assert run("--fail-on-broken") == (0, "", "")
    _put(repo, "docs/guide.md", "# Guide\n\n## Install\n\nText.\n")
    code, out, _ = run("--fail-on-broken")
    assert code == 1
    assert [line.split(" (")[0] for line in _lines(out)] == ["docs/links.md:1: broken: guide.md#setup"]


def test_a_route_mention_that_failed_before_is_not_broken_by_an_edit_of_its_handler(repo: Path, run: Run) -> None:
    _put(repo, "docs/api.md", DOC + "\nCheck with `GET /api/printers/{id}/test`.\n")
    _commit(repo, "wrong method")
    _put(
        repo,
        "backend/svc/main.py",
        MAIN.replace("def test_printer(id: int):", "def test_printer(id: int, loud: bool = False):"),
    )
    code, out, _ = run("--fail-on-broken")
    assert code == 0
    assert [line.split(": ")[1] for line in _lines(out)] == ["changed"]
    assert "GET" not in out
    _put(repo, "backend/svc/main.py", MAIN.replace("app.post(", "app.put("))
    code, out, _ = run("--fail-on-broken")
    assert [line.split(": ")[1] for line in _lines(out)] == ["broken"]
    assert "broken: POST /api/printers/{id}/test" in out
    assert "GET" not in out
    assert code == 1


def test_a_path_string_that_is_not_a_route_is_not_a_removed_route(repo: Path, run: Run) -> None:
    _put(repo, "backend/svc/labels.py", 'def label():\n    return "/users"\n')
    _put(repo, "docs/api.md", DOC + "\nCall `DELETE /api/users/{id}/avatar`.\n")
    _commit(repo, "label")
    _put(repo, "backend/svc/labels.py", 'def label():\n    return "users"\n')
    assert run("--fail-on-broken") == (0, "", "")


def test_a_moved_and_edited_doc_does_not_make_its_old_failures_broken(repo: Path, run: Run) -> None:
    _put(repo, "docs/api.md", DOC + "\nSee `backend/svc/old.py`.\n")
    _commit(repo, "old broken")
    (repo / "docs/ref").mkdir()
    (repo / "docs/api.md").rename(repo / "docs/ref/api.md")
    _put(repo, "docs/ref/api.md", DOC + "\nSee `backend/svc/old.py`.\n\nAlso `backend/svc/new.py`.\n")
    code, out, _ = run("--fail-on-broken")
    assert code == 1
    assert [line.split(": ")[0] for line in _lines(out) if "old.py" in line] == []
    assert any(line.startswith("docs/ref/api.md:10: broken: `backend/svc/new.py`") for line in _lines(out))


def test_a_nested_repository_does_not_make_a_moved_doc_new(repo: Path, run: Run) -> None:
    _put(repo, "docs/api.md", DOC + "\nSee `backend/svc/old.py`.\n")
    _commit(repo, "old broken")
    nested = repo / "scratchrepo"
    nested.mkdir()
    _git(nested, "init", "-q")
    _put(repo, "scratchrepo/x.txt", "x\n")
    (repo / "docs/ref").mkdir()
    (repo / "docs/api.md").rename(repo / "docs/ref/api.md")
    _put(repo, "docs/ref/api.md", DOC + "\nSee `backend/svc/old.py`.\n\nA new line.\n")
    assert [line for line in _lines(run("--fail-on-broken")[1]) if "old.py" in line] == []


def test_a_typo_fix_on_a_line_with_an_old_failing_reference_is_not_broken(repo: Path, run: Run) -> None:
    _put(repo, "docs/api.md", DOC + "\nSee `backend/svc/old.py` for detials.\n")
    _commit(repo, "typo")
    _put(repo, "docs/api.md", DOC + "\nSee `backend/svc/old.py` for details.\n")
    assert run("--fail-on-broken") == (0, "", "")


def test_agent_files_are_checked_without_a_docs_table(repo: Path, run: Run) -> None:
    _put(repo, ".stack-intel/config.toml", CONFIG.split("[docs]", maxsplit=1)[0])
    _put(repo, "CLAUDE.md", "Utilities live in `backend/svc/util.py`.\n")
    _commit(repo, "agent file")
    _git(repo, "rm", "-q", "backend/svc/util.py")
    code, out, _ = run("--fail-on-broken")
    assert code == 1
    assert _lines(out)[0].startswith("CLAUDE.md:1: broken: `backend/svc/util.py` (backend/svc/util.py was deleted)")


def test_a_missing_default_config_is_a_note_and_an_explicit_one_is_an_error(repo: Path, run: Run) -> None:
    (repo / ".stack-intel/config.toml").unlink()
    code, out, err = run("--fail-on-broken")
    assert (code, out) == (0, "")
    assert err.count("\n") == 1
    assert ".stack-intel/config.toml does not exist" in err
    code, _, err = run("--config", str(repo / "elsewhere.toml"))
    assert code == 2
    assert "elsewhere.toml" in err


def test_the_silent_path_does_not_import_the_analysis_or_the_code_facts(repo: Path) -> None:
    _put(repo, "notes.txt", "x\n")
    probe = (
        "import sys\nfrom stack_intel import cli\n"
        f"code = cli.main(['doc-impact', '--repo-root', {str(repo)!r}])\n"
        "print(code, [m for m in ('stack_intel.analysis_runtime', 'stack_intel.doc_impact_facts') if m in "
        "sys.modules])\n"
    )
    done = subprocess.run([sys.executable, "-c", probe], capture_output=True, text=True, check=True)
    assert done.stdout.strip() == "0 []"


def test_the_candidate_docs_are_searched_in_chunks(repo: Path, run: Run, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(doc_impact, "_PATH_CHUNK", 1)
    _put(repo, "docs/second.md", "Also `render_page()` here.\n")
    _commit(repo, "second")
    _put(repo, "backend/svc/models.py", _models_without_render_page())
    assert sorted({line.split(":")[0] for line in _lines(run()[1])}) == ["docs/api.md", "docs/second.md"]


def test_a_pure_move_beside_a_nested_repository_lists_nothing(repo: Path, run: Run) -> None:
    _put(repo, "docs/api.md", DOC + "\nSee `backend/svc/old.py`.\n")
    _commit(repo, "old broken")
    nested = repo / "scratchrepo"
    nested.mkdir()
    _git(nested, "init", "-q")
    (repo / "docs/ref").mkdir()
    (repo / "docs/api.md").rename(repo / "docs/ref/api.md")
    _code, out, err = run("--fail-on-broken")
    assert [line for line in _lines(out) if "old.py" in line] == []
    assert "move pairing skipped" not in err


def test_failures_in_new_docs_are_not_broken_when_move_pairing_was_skipped(
    repo: Path, run: Run, monkeypatch: pytest.MonkeyPatch
) -> None:
    _put(repo, "docs/guide.md", "# Guide\n\nSee `backend/svc/old.py`.\n")
    _commit(repo, "old broken")
    monkeypatch.setattr(git_history, "_MAX_PAIRED_CANDIDATES", 0)
    (repo / "docs/ref").mkdir()
    (repo / "docs/guide.md").rename(repo / "docs/ref/guide.md")
    _put(repo, "docs/ref/guide.md", "# Guide\n\nSee `backend/svc/old.py`.\n\nAlso `backend/svc/new.py`.\n")
    code, out, err = run("--fail-on-broken")
    assert (code, out) == (0, "")
    assert (
        "move_pairing_skipped: move pairing skipped (1 deleted × 1 new files); failures in new docs are not "
        "marked broken"
    ) in err
    document = json.loads(run("--json")[1])
    assert [note["kind"] for note in document["limitations"]] == ["move_pairing_skipped"]
    monkeypatch.undo()
    assert _lines(run("--fail-on-broken")[1])[0].startswith("docs/ref/guide.md:5: broken: `backend/svc/new.py`")


Failing = Callable[[], set[str]]


@pytest.fixture
def failing(repo: Path, capsys: pytest.CaptureFixture[str]) -> Failing:
    """The texts of the references ``doc-check`` reports failing now."""

    def check() -> set[str]:
        capsys.readouterr()
        cli.main(["doc-check", "--repo-root", str(repo), "--json"])
        return {finding["text"] for finding in json.loads(capsys.readouterr().out)["findings"]}

    return check


# Each test below holds a reference that already failed at the base and shows that the change
# does not make it broken through one producer of `broken`.

USERS_ROUTE = '\n\n@app.get("/api/users/{id}")\ndef get_user(id: int):\n    return id\n'


def test_a_removed_route_does_not_break_mentions_the_base_never_served(repo: Path, run: Run, failing: Failing) -> None:
    _put(repo, "backend/svc/main.py", MAIN + USERS_ROUTE)
    _put(
        repo,
        "docs/api.md",
        DOC
        + "\n- `DELETE /api/users/{id}/avatar` drops the avatar.\n"
        + "- `GET /api/v9/users/{id}` reads a user.\n"
        + "- `POST /api/users/{id}` writes a user.\n"
        + "- `GET /api/users/{id}` reads a user too.\n",
    )
    _commit(repo, "users")
    assert {"DELETE /api/users/{id}/avatar", "GET /api/v9/users/{id}", "POST /api/users/{id}"} <= failing()
    _put(repo, "backend/svc/main.py", MAIN)
    code, out, _ = run("--fail-on-broken")
    assert [line.split(" (")[0] for line in _lines(out)] == ["docs/api.md:11: broken: GET /api/users/{id}"]
    assert code == 1


def test_an_old_failure_moved_into_another_doc_is_not_new_text(repo: Path, run: Run, failing: Failing) -> None:
    stale = "See `backend/svc/old.py` for the old flow.\n"
    _put(repo, "docs/guide.md", "# Guide\n\nIntro.\n")
    _put(repo, "docs/api.md", DOC + "\n" + stale)
    _commit(repo, "stale paragraph")
    assert "backend/svc/old.py" in failing()
    _put(repo, "docs/api.md", DOC)
    _put(repo, "docs/guide.md", "# Guide\n\nIntro.\n\n" + stale)
    assert run("--fail-on-broken") == (0, "", "")


def test_swapped_docs_do_not_make_their_old_failures_new(repo: Path, run: Run, failing: Failing) -> None:
    first = "# First\n\nSee `backend/svc/old.py` here.\n"
    second = "# Second\n\nA paragraph about nothing in particular, long enough to differ.\n"
    _put(repo, "docs/first.md", first)
    _put(repo, "docs/second.md", second)
    _commit(repo, "two docs")
    assert "backend/svc/old.py" in failing()
    _put(repo, "docs/first.md", second)
    _put(repo, "docs/second.md", first)
    assert run("--fail-on-broken") == (0, "", "")


def test_an_old_failure_copied_into_a_new_doc_is_not_new_text(repo: Path, run: Run, failing: Failing) -> None:
    _put(repo, "docs/api.md", DOC + "\n- `backend/svc/old.py` holds the old flow.\n")
    _commit(repo, "stale bullet")
    assert "backend/svc/old.py" in failing()
    _put(repo, "docs/notes.md", "# Notes\n\n- `backend/svc/old.py` holds the old flow.\n")
    assert run("--fail-on-broken") == (0, "", "")


def test_an_edited_line_with_an_old_encoded_link_is_not_broken(repo: Path, run: Run, failing: Failing) -> None:
    _put(repo, "docs/api.md", DOC + "\nSee [the plan](the%20plan.md) for detials.\n")
    _commit(repo, "encoded link")
    assert "the plan.md" in failing()
    _put(repo, "docs/api.md", DOC + "\nSee [the plan](the%20plan.md) for details.\n")
    assert run("--fail-on-broken") == (0, "", "")


def test_a_moved_doc_does_not_break_a_link_whose_anchor_already_failed(repo: Path, run: Run, failing: Failing) -> None:
    _put(repo, "docs/guide.md", "# Guide\n\n## Setup\n\nText.\n")
    _put(repo, "docs/links.md", "# Links\n\nSee [x](guide.md#no-such-heading) and [y](guide.md#setup).\n")
    _commit(repo, "anchors")
    assert "guide.md#no-such-heading" in failing()
    (repo / "docs/ref").mkdir()
    (repo / "docs/links.md").rename(repo / "docs/ref/links.md")
    code, out, _ = run("--fail-on-broken")
    assert [line.split(" (")[0] for line in _lines(out)] == ["docs/ref/links.md:3: broken: guide.md#setup"]
    assert code == 1


def test_a_moved_doc_whose_old_link_target_lacked_the_anchor_is_not_broken(
    repo: Path, run: Run, failing: Failing
) -> None:
    _put(repo, "docs/guide.md", "# Guide\n\nNo setup here.\n")
    _put(repo, "docs/sub/guide.md", "# Guide\n\n## Setup\n\nText.\n")
    _put(repo, "docs/links.md", "# Links\n\nSee [x](guide.md#setup).\n")
    _commit(repo, "two guides")
    assert "guide.md#setup" in failing()
    _git(repo, "mv", "docs/links.md", "docs/sub/links.md")
    _put(repo, "docs/sub/guide.md", "# Guide\n\n## Install\n\nText.\n")
    assert run("--fail-on-broken") == (0, "", "")


def test_a_deleted_file_does_not_break_a_link_to_an_anchor_it_never_had(repo: Path, run: Run, failing: Failing) -> None:
    _put(repo, "docs/util.md", "# Util\n\n## Usage\n\nText.\n")
    _put(repo, "docs/api.md", DOC + "\nSee [x](util.md#no-such-heading) and [y](util.md#usage).\n")
    _commit(repo, "util doc")
    assert "util.md#no-such-heading" in failing()
    (repo / "docs/util.md").unlink()
    code, out, _ = run("--fail-on-broken")
    assert [line.split(" (")[0] for line in _lines(out)] == ["docs/api.md:8: broken: util.md#usage"]
    assert code == 1


def test_a_deleted_file_does_not_break_a_path_the_base_never_resolved_to_it(
    repo: Path, run: Run, failing: Failing
) -> None:
    _put(repo, "backend/extra/thing.py", "THING = 1\n")
    _put(repo, "tools/extra/gone.py", "def gone():\n    return 1\n")
    _put(repo, "tools/extra/other.py", "def other():\n    return 1\n")
    _put(repo, "docs/api.md", DOC + "\nSee `extra/gone.py`.\n")
    _commit(repo, "tool")
    assert "extra/gone.py" in failing()
    (repo / "backend/extra/thing.py").unlink()
    (repo / "tools/extra/gone.py").unlink()
    assert run("--fail-on-broken") == (0, "", "")


def test_a_removed_method_does_not_break_a_qualified_name_the_base_could_not_resolve(
    repo: Path, run: Run, failing: Failing
) -> None:
    # The symbol index skips `venv`, so `Tool.run` (a backend class head) failed at the base.
    _put(repo, "backend/svc/tool.py", "class Tool:\n    def keep(self):\n        return 2\n")
    _put(repo, "venv/tools.py", "class Tool:\n    def run(self):\n        return 1\n")
    _put(repo, "docs/api.md", DOC + "\nCall `Tool.run` and `Tool.keep`.\n")
    _commit(repo, "tools")
    assert "Tool.run" in failing()
    _put(repo, "venv/tools.py", "class Tool:\n    pass\n")
    assert run("--fail-on-broken") == (0, "", "")


def test_a_removed_script_does_not_break_a_mention_of_another_name_that_ends_with_it(
    repo: Path, run: Run, failing: Failing
) -> None:
    _put(repo, "package.json", json.dumps({"scripts": {"unit": "vitest", "lint": "eslint ."}}))
    _put(repo, "README.md", "Run `npm run test:unit` or `npm run unit`.\n")
    _commit(repo, "scripts")
    assert "npm run test:unit" in failing()
    _put(repo, "package.json", json.dumps({"scripts": {"lint": "eslint ."}}))
    code, out, _ = run("--fail-on-broken")
    assert [line.split(" (")[0] for line in _lines(out)] == ["README.md:1: broken: `npm run unit`"]
    assert code == 1


ROUTER_MAIN = """\
from fastapi import APIRouter, FastAPI

app = FastAPI()
router = APIRouter(prefix="/api/v1")


@router.post("/printers/{id}/test")
def test_printer(id: int):
    return id


app.include_router(router)
"""


def test_a_changed_method_does_not_break_a_mention_whose_prefix_the_base_did_not_serve(
    repo: Path, run: Run, failing: Failing
) -> None:
    _put(repo, "backend/svc/main.py", ROUTER_MAIN)
    _put(repo, "docs/api.md", DOC + "\nAlso `POST /api/v2/printers/{id}/test`.\n")
    _commit(repo, "router")
    assert "POST /api/v2/printers/{id}/test" in failing()
    _put(repo, "backend/svc/main.py", ROUTER_MAIN.replace("/api/v1", "/api/v2").replace("router.post(", "router.put("))
    out = run("--fail-on-broken")[1]
    assert "broken: POST /api/v2/printers/{id}/test" not in out


def test_the_routes_of_one_base_are_built_once_and_of_other_inputs_again(repo: Path) -> None:
    backend = BackendConfig("backend", "svc", "svc.main:app", "backend/uv.lock", None)
    built: list[Path] = []

    def build_at(root: Path, visible: AbstractSet[str]) -> object:
        built.append(root)
        return router_graph.build_backend_model(
            root / "backend", "svc", "svc.main:app", root, lock=backend.lock, visible=visible
        )

    def routes(base: str, config: BackendConfig = backend) -> object:
        return doc_impact_facts.base_routes(repo, config, base, build_at)

    first = _git(repo, "rev-parse", "HEAD").strip()
    once = routes(first)
    assert once is not None
    assert routes(first) == once
    assert len(built) == 1
    routes(first, dataclasses.replace(backend, app="svc.main:other"))
    assert len(built) == 2
    _put(repo, "backend/uv.lock", "version = 1\n")
    routes(_commit(repo, "a lock"))
    assert len(built) == 3
    _put(repo, "backend/svc/main.py", MAIN.replace("printers/{id}/test", "printers/{id}/probe"))
    moved = _commit(repo, "another route")
    assert routes(moved) != once
    assert len(built) == 4


@pytest.mark.parametrize(
    "value",
    [
        [],
        {"routes": []},
        {"routes": [], "gaps": []},
        {"routes": [["GET", "/a", "a.py"]], "gaps": [], "others": []},
        {"routes": [["GET", "/a", "a.py", 1]], "gaps": [], "others": []},
        {"routes": [], "gaps": [], "others": [["GET"]]},
        {"routes": [], "gaps": [["kind", None, "message"]], "others": []},
        {"routes": [], "gaps": [["kind", 1, "message", ""]], "others": []},
    ],
    ids=[
        "no table",
        "no gaps",
        "no second app",
        "a short route",
        "a number in a route",
        "a short second-app route",
        "a short gap",
        "a number in a gap",
    ],
)
def test_a_stored_row_of_another_shape_is_not_taken_for_the_routes_of_a_base(repo: Path, value: object) -> None:
    backend = BackendConfig("backend", "svc", "svc.main:app", None, None)
    base = _git(repo, "rev-parse", "HEAD").strip()
    built = doc_impact_facts.base_routes(repo, backend, base)
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(fact_store.FactStore, "get", lambda *_: value)
        assert doc_impact_facts.base_routes(repo, backend, base) == built


def test_the_routes_of_a_base_with_a_diagnostic_are_built_each_time(repo: Path) -> None:
    backend = BackendConfig("backend", "svc", "svc.main:app", None, None)
    built: list[Path] = []

    def build_at(root: Path, visible: AbstractSet[str]) -> object:
        built.append(root)
        return router_graph.build_backend_model(root / "backend", "svc", "svc.main:app", root, visible=visible)

    _put(repo, "backend/svc/broken.py", "def (:\n")
    base = _commit(repo, "a file that does not parse")
    for _ in range(2):
        assert doc_impact_facts.base_routes(repo, backend, base, build_at) is not None
    assert len(built) == 2


def test_the_kept_routes_of_a_base_still_prove_a_removed_route_broken(repo: Path, run: Run) -> None:
    _put(repo, "backend/svc/main.py", MAIN.replace("/api/printers/{id}/test", "/api/printers/{id}/check"))
    first = run("--fail-on-broken")
    assert "broken: POST /api/printers/{id}/test" in first[1]
    assert run("--fail-on-broken")[:2] == first[:2]


def test_routes_the_base_cannot_analyze_break_only_a_mention_the_change_wrote(
    repo: Path, run: Run, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(doc_impact_facts, "base_routes", lambda *_: None)
    _put(repo, "backend/svc/main.py", MAIN.replace("/api/printers/{id}/test", "/api/printers/{id}/check"))
    _put(repo, "docs/api.md", DOC + "\nRetry with `POST /api/printers/{id}/test?retry=1`.\n")
    code, out, err = run("--fail-on-broken")
    assert [line.split(" (")[0] for line in _lines(out)] == [
        "docs/api.md:8: broken: POST /api/printers/{id}/test?retry=1"
    ]
    assert code == 0
    assert "base_routes_unavailable" in err


def test_an_error_in_the_base_build_is_named(repo: Path, run: Run, monkeypatch: pytest.MonkeyPatch) -> None:
    base_routes = doc_impact_facts.base_routes

    def failing(*_: object) -> None:
        raise TypeError("planted")

    monkeypatch.setattr(
        doc_impact_facts, "base_routes", lambda root, backend, base, _=None: base_routes(root, backend, base, failing)
    )
    _put(repo, "backend/svc/main.py", MAIN.replace("/api/printers/{id}/test", "/api/printers/{id}/check"))
    _, _, err = run()

    assert "base_routes_unavailable" in err
    assert "could not be analyzed (TypeError)" in err


def test_an_unreadable_base_is_said_for_a_removed_route_no_doc_word_names(
    repo: Path, run: Run, monkeypatch: pytest.MonkeyPatch
) -> None:
    router = "from fastapi import APIRouter\n\nfrom svc.settings import P\n\nrouter = APIRouter(prefix=P)\n"
    _put(repo, "backend/svc/odd.py", router + '\n\n@router.get("")\ndef odd():\n    return 1\n')
    _commit(repo)
    monkeypatch.setattr(doc_impact_facts, "base_routes", lambda *_: None)
    _put(repo, "backend/svc/odd.py", router)
    _, _, err = run()

    assert err.count("base_routes_unavailable") == 1, err


def test_an_error_outside_the_base_build_is_not_taken_for_one(
    repo: Path, run: Run, monkeypatch: pytest.MonkeyPatch
) -> None:
    def failing(*_: object) -> None:
        raise TypeError("planted")

    monkeypatch.setattr(doc_impact_facts, "write_inside", failing)
    _put(repo, "backend/svc/main.py", MAIN.replace("/api/printers/{id}/test", "/api/printers/{id}/check"))

    code, _, err = run()

    assert "planted" in err, (code, err)
    assert "base_routes_unavailable" not in err


def _mktree(repo: Path, entries: Sequence[str]) -> str:
    listing = "".join(f"{entry}\n" for entry in entries)
    return subprocess.run(
        ["git", "mktree"], cwd=repo, input=listing, check=True, capture_output=True, text=True
    ).stdout.strip()


def _blob(repo: Path, text: str) -> str:
    return subprocess.run(
        ["git", "hash-object", "-w", "--stdin"], cwd=repo, input=text, check=True, capture_output=True, text=True
    ).stdout.strip()


def _with_entries(repo: Path, tree: str, path: str, extra: Sequence[str]) -> str:
    """``tree`` with ``extra`` ``ls-tree`` lines added to its subtree at ``path``, rebuilt up to the root."""
    entries = _git(repo, "ls-tree", tree).splitlines()
    if not path:
        return _mktree(repo, [*entries, *extra])
    head, _, rest = path.partition("/")
    rebuilt = []
    for entry in entries:
        meta, name = entry.split("\t", 1)
        if name == head:
            child = _with_entries(repo, meta.split()[2], rest, extra)
            rebuilt.append(f"040000 tree {child}\t{name}")
        else:
            rebuilt.append(entry)
    return _mktree(repo, rebuilt)


def _crafted_base(repo: Path, extra: Sequence[str]) -> str:
    """A base commit whose backend package also holds ``extra``: a route a doc names, which the work
    tree then removes, so the analysis reads the base's routes.
    """
    _put(repo, "backend/svc/main.py", MAIN + USERS_ROUTE)
    _put(repo, "docs/api.md", DOC + "\n- `GET /api/users/{id}` reads a user.\n")
    _git(repo, "add", "-A")
    tree = _with_entries(repo, _git(repo, "write-tree"), "backend/svc", extra)
    base = _git(repo, "commit-tree", tree, "-p", "HEAD", "-m", "crafted")
    _git(repo, "update-ref", "HEAD", base)
    _put(repo, "backend/svc/main.py", MAIN)
    return base


def _escaped(tmp_path: Path, repo: Path) -> list[Path]:
    return [path for path in tmp_path.rglob("escape-proof.txt") if not path.is_relative_to(repo)]


def test_a_base_tree_entry_named_dot_dot_writes_nothing_outside_the_scratch_directory(
    repo: Path, run: Run, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(scratch))
    chain = _mktree(repo, [f"100644 blob {_blob(repo, 'escaped\n')}\tescape-proof.txt"])
    # Four levels up from backend/svc in the scratch copy is tmp_path, where the test looks.
    for _ in range(3):
        chain = _mktree(repo, [f"040000 tree {chain}\t.."])
    base = _crafted_base(repo, [f"040000 tree {chain}\t.."])
    assert any(".." in line.split("/") for line in _git(repo, "ls-tree", "-r", "--name-only", base).splitlines())
    code, out, err = run("--fail-on-broken")
    assert _escaped(tmp_path, repo) == []
    assert list(scratch.iterdir()) == []
    assert (code, out) == (0, "")
    assert "base_routes_unavailable" in err


def test_a_base_symlink_with_a_file_under_its_name_writes_nothing_outside_the_scratch_directory(
    repo: Path, run: Run, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(scratch))
    under = _mktree(repo, [f"100644 blob {_blob(repo, 'escaped\n')}\tescape-proof.txt"])
    link = _blob(repo, "../../../..")
    _crafted_base(repo, [f"120000 blob {link}\tlink", f"040000 tree {under}\tlink"])
    code, _, _ = run("--fail-on-broken")
    assert code in (0, 1)
    assert _escaped(tmp_path, repo) == []
    assert list(scratch.iterdir()) == []


@pytest.mark.os_dependent
def test_write_inside_refuses_paths_that_leave_the_root_or_pass_a_symlink(tmp_path: Path) -> None:
    root = (tmp_path / "root").resolve()
    outside = tmp_path / "outside"
    root.mkdir()
    outside.mkdir()
    (root / "link").symlink_to(outside, target_is_directory=True)
    (root / "file").symlink_to(outside / "target.txt")
    for rel in ("../escape.txt", "a/../../escape.txt", "/abs.txt", "a//b.txt", "./a.txt", "a\\b.txt", "link/x.txt"):
        assert doc_impact_facts.write_inside(root, rel, b"x") is None, rel
    assert doc_impact_facts.write_inside(root, "file", b"x") is None
    assert list(outside.iterdir()) == []
    written = doc_impact_facts.write_inside(root, "pkg/mod.py", b"x = 1\n")
    assert written == root / "pkg/mod.py"
    assert written.read_bytes() == b"x = 1\n"


@pytest.mark.parametrize(("heading", "broken"), [("Breaking changes", False), ("Rendering", True)])
def test_a_removed_name_in_a_breaking_changes_section_is_history_not_broken(
    repo: Path, run: Run, heading: str, broken: bool
) -> None:
    _put(repo, "docs/guide.md", f"# Guide\n\n## {heading}\n\nCall `render_page()` to render a page.\n")
    _commit(repo, "guide")
    _put(repo, "backend/svc/models.py", MODELS.replace('def render_page():\n    return "page"\n', ""))
    _commit(repo, "remove")
    lines = _lines(run("--base", "HEAD~1")[1])
    assert any(line.startswith("docs/api.md:5: broken: `render_page()`") for line in lines)
    assert any(line.startswith("docs/guide.md:5: broken: `render_page()`") for line in lines) is broken


# The hooks resolve only what a change of docs alone can break (``_Analysis._focus``); the ``focused``
# run of every test in this file is theirs. Each test below holds one thing the focus must still see,
# or one it must not turn into an impact.

QUEUE = "class Queue:\n    def drain(self):\n        return 1\n"
SILENT = (0, "", "")


def _written(repo: Path, text: str, rel: str = "docs/api.md") -> None:
    _put(repo, rel, (repo / rel).read_text(encoding="utf-8") + text)


def test_a_method_only_the_symbol_index_resolves_is_not_broken_when_a_doc_line_names_it(repo: Path, run: Run) -> None:
    """No code spells ``Queue.drain``, so without the symbol table the call would be ``missing``."""
    _put(repo, "backend/svc/queue.py", QUEUE)
    _commit(repo, "queue")
    _written(repo, "\nCall `Queue.drain()` first.\n")
    assert run("--fail-on-broken") == SILENT
    _written(repo, "Never `Queue.flush()`.\n")
    code, out, err = run("--fail-on-broken")
    assert (code, err) == (0, "")
    assert _lines(out) == [
        (
            "docs/api.md:9: broken: `Queue.flush()` (no definition in the symbol index and no use in tracked code). "
            "Fix: remove the mention, or ignore it with a reason in [[docs.ignore]]" + SPARED
        )
    ]


ROUTE_FORMS = {
    "a code span": ("\nUse `{route}` again.\n", 8),
    "a run of prose": ("\nThen {route} runs again.\n", 8),
    "a fence line": ("\n```http\n{route}\n```\n", 9),
}


@pytest.mark.parametrize("form", ROUTE_FORMS)
def test_a_route_the_app_serves_is_not_broken_when_a_doc_line_names_it_and_a_missing_one_is(
    repo: Path, run: Run, form: str
) -> None:
    text, line = ROUTE_FORMS[form]
    _written(repo, text.format(route="POST /api/printers/{id}/test"))
    assert run("--fail-on-broken") == SILENT
    _put(repo, "docs/api.md", DOC + text.format(route="GET /api/nowhere"))
    code, out, err = run("--fail-on-broken")
    assert (code, err) == (0, "")
    assert _lines(out) == [
        (
            f"docs/api.md:{line}: broken: GET /api/nowhere (not in the analyzed backend routes). "
            f"Fix: remove the mention, or add the route{SPARED}"
        )
    ]


def test_a_generated_routes_region_a_change_writes_is_no_impact_and_no_failure(repo: Path, run: Run) -> None:
    _written(repo, "\n<!-- stack-intel:begin routes -->\n<!-- stack-intel:end routes -->\n")
    assert run("--fail-on-broken") == SILENT
    assert cli.main(["doc-sync", "--repo-root", str(repo), "docs/api.md"]) == 0
    assert "| `POST` | `/api/printers/{id}/test` |" in (repo / "docs/api.md").read_text(encoding="utf-8")
    assert run("--fail-on-broken") == SILENT


def test_a_file_claim_that_can_fail_is_judged_by_the_symbol_table_when_a_doc_line_writes_it(
    repo: Path, run: Run
) -> None:
    """The claim is no symbol span, so only the claim itself asks for the table."""
    _written(repo, "\nSee `backend/svc/models.py::render_page`.\n")
    assert run("--fail-on-broken") == SILENT
    _put(repo, "docs/api.md", DOC + "\nSee `backend/svc/util.py::render_page`.\n")
    code, out, err = run("--fail-on-broken")
    assert (code, err) == (0, "")
    assert _lines(out) == [
        (
            "docs/api.md:8: broken: `backend/svc/util.py::render_page` (backend/svc/util.py does not contain "
            "render_page). Fix: render_page is defined in backend/svc/models.py:14; point the mention there" + SPARED
        )
    ]


def test_the_agent_names_an_agent_file_line_writes_are_not_broken(repo: Path, run: Run) -> None:
    _put(repo, ".claude/commands/deploy.md", "Deploy the service.\n")
    _put(repo, ".claude/agents/code-review.md", "---\nname: code-review\ndescription: Reviews code.\n---\n\nReview.\n")
    _commit(repo, "agent names")
    _written(repo, "\nRun `/deploy` when asked, and hand reviews to the `code-review` agent.\n", "AGENTS.md")
    assert run("--fail-on-broken") == SILENT


@pytest.mark.parametrize("declared_in", ["docs/roots.md", "docs/api.md"])
def test_a_bare_path_under_a_root_any_doc_declares_is_a_missing_route_when_a_doc_line_writes_it(
    repo: Path, run: Run, declared_in: str
) -> None:
    """``GET /reports/daily`` declares ``/reports`` an API root, on a line the change leaves alone;
    without it a bare ``/reports/weekly`` is not taken for a route at all.
    """
    _put(repo, "docs/roots.md", "# Roots\n\nNothing yet.\n")
    _written(repo, "\nCall `GET /reports/daily`.\n", declared_in)
    _commit(repo, "a root")
    _written(repo, "\nOpen `/reports/weekly` and `/elsewhere/weekly`.\n")
    code, out, err = run("--fail-on-broken")
    assert (code, err) == (0, "")
    line = len((repo / "docs/api.md").read_text(encoding="utf-8").splitlines())
    assert _lines(out) == [
        (
            f"docs/api.md:{line}: broken: /reports/weekly (not in the analyzed backend routes). "
            f"Fix: remove the mention, or add the route{SPARED}"
        )
    ]


STEPS = """\
# Steps

Create `tools/server.js` first.

```sh
touch tools/made.js
```

End.
"""


@pytest.mark.parametrize(
    ("old", "new", "broken"),
    [
        ("End.", "Run `cd tools && node server`.", None),
        ("End.", "Run `cd tools && node absent`.", "docs/steps.md:9: broken: `node absent`"),
        ("touch tools/made.js\n", "touch tools/made.js\ncd tools && node made\n", None),
        (
            "touch tools/made.js\n",
            "touch tools/made.js\ncd tools && node other\n",
            "docs/steps.md:7: broken: `node other`",
        ),
    ],
    ids=[
        "a span after its creation",
        "a span never created",
        "a fence line after its creation",
        "a fence line never created",
    ],
)
def test_a_file_a_doc_line_runs_is_not_broken_when_an_earlier_unchanged_line_creates_it(
    repo: Path, run: Run, old: str, new: str, broken: str | None
) -> None:
    _put(repo, "tools/keep.js", "1\n")
    _put(repo, "docs/steps.md", STEPS)
    _commit(repo, "steps")
    _put(repo, "docs/steps.md", STEPS.replace(old, new))
    code, out, err = run("--fail-on-broken")
    assert err == ""
    assert [line.split(" (")[0] for line in _lines(out)] == ([] if broken is None else [broken])
    assert code == 0


def test_a_heading_a_change_renames_breaks_the_links_to_it_on_unchanged_lines(repo: Path, run: Run) -> None:
    _put(repo, "docs/guide.md", "# Guide\n\n## Setup\n\nSee [setup](#setup).\n\nText.\n")
    _put(repo, "docs/links.md", "See [setup](guide.md#setup).\n")
    _commit(repo, "links")
    _put(repo, "docs/guide.md", "# Guide\n\n## Install\n\nSee [setup](#setup).\n\nText.\n")
    code, out, err = run("--fail-on-broken")
    assert (code, err) == (1, "")
    assert [line.split(" (")[0] for line in _lines(out)] == [
        "docs/guide.md:5: broken: #setup",
        "docs/links.md:1: broken: guide.md#setup",
    ]


LINKS = "Run `make lint`, read `data/sample.csv` and call `render_page()`.\n\nEnd.\n"


@pytest.fixture
def named(repo: Path) -> Path:
    """A doc that names a make target, a data file and a function on its first line."""
    _put(repo, "Makefile", "build:\n\ttrue\n\nlint:\n\ttrue\n")
    _put(repo, "data/sample.csv", "a,b\n")
    _put(repo, "data/keep.csv", "a,b\n")
    _put(repo, "docs/links.md", LINKS)
    _commit(repo, "named")
    return repo


def _remove_the_function(repo: Path) -> None:
    _put(repo, "backend/svc/models.py", _models_without_render_page())


def _remove_the_target(repo: Path) -> None:
    _put(repo, "Makefile", "build:\n\ttrue\n")


def _delete_the_file(repo: Path) -> None:
    (repo / "data/sample.csv").unlink()


def _rename_the_file(repo: Path) -> None:
    (repo / "data/sample.csv").rename(repo / "data/example.csv")


BESIDE_A_DOC_EDIT = {
    "a removed function": (
        _remove_the_function,
        "docs/links.md:1: broken: `render_page()` (render_page was removed from backend/svc/models.py)",
    ),
    "a removed make target": (
        _remove_the_target,
        "docs/links.md:1: broken: `make lint` (make target `lint` was removed from Makefile)",
    ),
    "a deleted file": (_delete_the_file, "docs/links.md:1: broken: `data/sample.csv` (data/sample.csv was deleted)"),
    "a renamed file": (
        _rename_the_file,
        "docs/links.md:1: broken: `data/sample.csv` (data/sample.csv was renamed to data/example.csv)",
    ),
}


@pytest.mark.parametrize("what", BESIDE_A_DOC_EDIT)
@pytest.mark.parametrize("edited", [True, False], ids=["with an edit of the doc", "alone"])
def test_what_a_change_removes_breaks_an_unchanged_doc_line_whatever_docs_it_also_edits(
    named: Path, run: Run, what: str, edited: bool
) -> None:
    change, broken = BESIDE_A_DOC_EDIT[what]
    change(named)
    if edited:
        _put(named, "docs/links.md", LINKS.replace("End.", "The end."))
    _written(named, "\nNothing about the code.\n", "docs/other.md")
    code, out, err = run("--fail-on-broken")
    assert (code, err) == (1, "")
    assert [line.split(". Fix: ")[0] for line in _lines(out) if "render_page" not in line or "links.md" in line] == [
        broken
    ]


NEW_DOC = "# New\n\nSee `backend/svc/none.py`.\n\nCall `Printer.flush()`.\n\nUse `GET /api/nowhere`.\n"


@pytest.mark.parametrize("staged", [False, True], ids=["untracked", "staged"])
def test_every_failing_reference_of_an_added_doc_is_broken(repo: Path, run: Run, staged: bool) -> None:
    _put(repo, "docs/new.md", NEW_DOC)
    if staged:
        _git(repo, "add", "docs/new.md")
    code, out, err = run("--fail-on-broken", *(["--staged"] if staged else []))
    assert (code, err) == (0, "")
    assert [line.split(" (")[0] for line in _lines(out)] == [
        "docs/new.md:3: broken: `backend/svc/none.py`",
        "docs/new.md:5: broken: `Printer.flush()`",
        "docs/new.md:7: broken: GET /api/nowhere",
    ]


def test_the_report_is_focused_only_for_docs_edited_alone_and_gets_the_symbols_only_for_a_removal(
    repo: Path,
) -> None:
    config = load_config(repo, None)

    def asked(*, focus: bool) -> list[tuple[Lines | None, bool]]:
        head = _Counting(repo)
        doc_impact.analyze(repo, config, "base", "HEAD", head, focus=focus)
        return head.options

    _written(repo, "\nSee `backend/svc/none.py`.\n")
    assert asked(focus=True) == [({"docs/api.md": (range(7, 9),)}, False)]
    assert asked(focus=False) == [(None, False)]
    _put(
        repo,
        "backend/svc/models.py",
        MODELS.replace("def save(self, force: bool = False):", "def save(self, force: bool = False, extra: int = 0):"),
    )
    assert asked(focus=True) == [(None, False)]
    _put(repo, "backend/svc/models.py", _models_without_render_page())
    assert asked(focus=True) == [(None, True)]


def test_a_removed_typescript_definition_is_said_unmatched_when_the_frontend_is_not_indexed(
    repo: Path, run: Run, typescript_toolchain: ts_bridge.Toolchain, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The doc names the function in prose, so only the removal asks for the symbols, and with them
    for whether the frontend was indexed.
    """
    monkeypatch.setenv(ts_bridge.TS_DIR_ENV, str(typescript_toolchain.typescript_dir))
    _put(repo, ".stack-intel/config.toml", FRONTEND_CONFIG)
    _put(repo, "web/tsconfig.json", "{}\n")
    _put(repo, "web/lib/price.ts", "export function formatPrice(value: number): string {\n  return String(value)\n}\n")
    (repo / "web/lib/odd.ts").write_bytes(b"export const odd = '\xff\xfe'\n")
    _put(repo, "docs/web.md", "The formatPrice helper prints a price.\n")
    _commit(repo, "web")
    _put(repo, "web/lib/price.ts", "export const nothing = 1\n")
    code, out, err = run()
    assert (code, out) == (0, "")
    assert (
        "doc-impact: frontend_unavailable: frontend definitions were not indexed, so removed TypeScript "
        "definitions were not matched to docs"
    ) in err


def test_a_route_change_under_an_app_that_does_not_resolve_is_not_silent(repo: Path, run: Run) -> None:
    _put(repo, ".stack-intel/config.toml", CONFIG.replace('"svc.main:app"', '"svc.main:create_app()"'))
    _commit(repo, "factory")
    _put(repo, "backend/svc/main.py", MAIN.replace("/api/printers/{id}/test", "/api/printers/{id}/check"))
    code, _, err = run("--base", "HEAD")
    assert code == 0
    assert "unresolved_app" in err
    assert err.count("Fix: ") == 1
    assert err.count("backend/svc/main.py") == 1
    note = json.loads(run("--base", "HEAD", "--json")[1])["limitations"][0]
    assert (note["file"], "backend/svc/main.py" in note["message"]) == ("backend/svc/main.py", False)


def _moved(repo: Path, name: str, *, staged: bool) -> None:
    moved = name.replace(".py", "_new.py")
    if staged:
        _git(repo, "mv", name, moved)
    else:
        (repo / name).rename(repo / moved)
    path = repo / moved
    path.write_text(path.read_text(encoding="utf-8") + "\n\ndef more():\n    return 2\n", encoding="utf-8")


_PART = "def one():\n    return 1\n\n\ndef two():\n    return 2\n\n\ndef three():\n    return 3\n"

# Each kind of change: the file of a number, what it holds, and what is done to it.
_KINDS: dict[str, tuple[str, str, Callable[[Path, str], object]]] = {
    "modify": ("backend/svc/part{}.py", _PART, lambda repo, name: _put(repo, name, _PART + "X = 1\n")),
    "delete": ("backend/svc/part{}.py", _PART, lambda repo, name: (repo / name).unlink()),
    "git-mv": ("backend/svc/part{}.py", _PART, partial(_moved, staged=True)),
    "mv": ("backend/svc/part{}.py", _PART, partial(_moved, staged=False)),
    "makefile": ("part{}/Makefile", "build:\n\ttrue\n\nlint:\n\ttrue\n", lambda r, n: _put(r, n, "build:\n\ttrue\n")),
    "cargo": (
        "part{}/Cargo.toml",
        '[package]\nname = "part"\n',
        lambda repo, name: _put(repo, name, '[package]\nname = "other"\n'),
    ),
    "rust": ("part{}/src/bin/tool.rs", "fn main() {{}}\n", lambda repo, name: (repo / name).unlink()),
}


@pytest.mark.parametrize("kind", _KINDS)
def test_the_git_starts_do_not_grow_with_the_changed_files(
    repo: Path, run: Run, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, kind: str
) -> None:
    pattern, held, change = _KINDS[kind]
    names = [pattern.format(number) for number in range(4)]
    for name in names:
        _put(repo, name, held)
    _put(repo, "docs/run.md", "".join(f"Run `make -C part{number} lint`.\n" for number in range(4)))
    _commit(repo, "parts")

    def starts(changed: int) -> list[str]:
        _git(repo, "reset", "-q", "--hard")
        _git(repo, "clean", "-qfd")
        for name in names[:changed]:
            change(repo, name)
        trace = tmp_path / f"trace-{changed}"
        monkeypatch.setenv("GIT_TRACE", str(trace))
        code, _, err = run("--base", "HEAD")
        monkeypatch.delenv("GIT_TRACE")
        assert code == 0, err
        return sorted(re.findall(r"trace: built-in: git (\S+)", trace.read_text(encoding="utf-8")))

    assert starts(4) == starts(1)


UNNAMED_HEAD = 'from fastapi import APIRouter, FastAPI\n\napp = FastAPI()\nrouter = APIRouter(prefix="/places")\n\n\n'


UNNAMED_TAIL = '\n\n@router.get("/all")\ndef all_places():\n    return []\n\n\napp.include_router(router)\n'


UNNAMED = '@router.patch("/{id}")\ndef update_place(id: int):\n    return id\n'


@pytest.mark.parametrize(
    ("after", "line"),
    [
        pytest.param(
            UNNAMED.replace("patch", "put"),
            "broken: PATCH /places/{id} (the route declaration at backend/svc/main.py:8 no longer serves PATCH)",
            id="method",
        ),
        pytest.param(
            UNNAMED.replace("patch", "put").replace("update_place", "replace_place"),
            "broken: PATCH /places/{id} (the route PATCH /places/{id} was removed)",
            id="method-and-name",
        ),
        pytest.param(
            "def update_place(id: int):\n    return id\n",
            "broken: PATCH /places/{id} (the route PATCH /places/{id} was removed)",
            id="removed-decorator",
        ),
        pytest.param("", "broken: PATCH /places/{id} (the route PATCH /places/{id} was removed)", id="removed-handler"),
        pytest.param(UNNAMED.replace('"/{id}"', '"/{id}", summary="x"'), None, id="still-served"),
    ],
)
def test_a_route_that_is_only_a_parameter_on_a_prefixed_router_is_connected_to_its_doc(
    repo: Path, run: Run, after: str, line: str | None
) -> None:
    _put(repo, "backend/svc/main.py", UNNAMED_HEAD + UNNAMED + UNNAMED_TAIL)
    _put(repo, "docs/places.md", "`PATCH /places/{id}` updates a place.\n\n`PATCH /plaices/{id}` was never served.\n")
    _commit(repo)
    _put(repo, "backend/svc/main.py", UNNAMED_HEAD + after + UNNAMED_TAIL)
    _, out, _ = run()
    broken = [f.partition("docs/places.md:")[2].partition(". Fix:")[0] for f in _lines(out) if ": broken: " in f]
    assert broken == ([] if line is None else [f"1: {line}"]), out


@pytest.mark.parametrize(
    ("path", "mention"),
    [
        pytest.param("/{id}", "PATCH /api/places/{id}", id="configured-prefix"),
        pytest.param("", "PATCH /places", id="router-root"),
    ],
)
def test_a_removed_route_of_a_prefixed_router_is_found_however_the_doc_reaches_it(
    repo: Path, run: Run, path: str, mention: str
) -> None:
    _put(repo, "backend/svc/main.py", UNNAMED_HEAD + UNNAMED.replace("/{id}", path) + UNNAMED_TAIL)
    _put(repo, "docs/places.md", f"`{mention}` updates a place.\n")
    _commit(repo)
    _put(repo, "backend/svc/main.py", UNNAMED_HEAD + UNNAMED_TAIL)
    _, out, _ = run()
    assert any(line.startswith("docs/places.md:1: broken: ") for line in _lines(out)), out


def test_a_tail_mention_is_not_the_route_of_an_edited_parameter_only_handler(repo: Path, run: Run) -> None:
    orders = '\n\n@app.get("/orders")\ndef orders():\n    return []\n\n\n@app.get("/v2/orders")\ndef more():\n    return []\n'
    route = '@router.get("/{id}")\ndef get_place(id: str):\n    return id\n'
    _put(repo, "backend/svc/main.py", UNNAMED_HEAD + route + UNNAMED_TAIL + orders)
    _put(repo, "docs/places.md", "`GET .../orders` lists the orders.\n")
    _commit(repo)
    _put(
        repo,
        "backend/svc/main.py",
        UNNAMED_HEAD + route.replace('"/{id}"', '"/{id}", summary="x"') + UNNAMED_TAIL + orders,
    )
    assert not any(": broken: " in line for line in _lines(run()[1]))


TWO_ITEMS = 'from fastapi import APIRouter, FastAPI\n\napp = FastAPI()\nitems = APIRouter(prefix="/items")\n\n\n'


PLAIN = '@items.get("/{id}")\ndef read(id: int):\n    return id\n\n\n'


PREFIXED = '@app.patch("/api/items/{id}")\ndef write(id: int):\n    return id\n\n\n'


BOTH_ON_ONE = '@items.get("/{id}")\n@items.patch("")\ndef read(id: int):\n    return id\n\n\n'


@pytest.mark.parametrize(
    ("before", "after"),
    [
        pytest.param(PLAIN + PREFIXED, "", id="both-removed"),
        pytest.param(
            BOTH_ON_ONE + PREFIXED,
            BOTH_ON_ONE.replace('patch("")', 'patch("", summary="x")') + PREFIXED,
            id="second-decorator-edited",
        ),
    ],
)
def test_a_mention_that_failed_at_the_base_is_not_broken_by_the_change(
    repo: Path, run: Run, before: str, after: str
) -> None:
    tail = "app.include_router(items)\n"
    _put(repo, "backend/svc/main.py", TWO_ITEMS + before + tail)
    _put(repo, "docs/items.md", "`PATCH /items/{id}` updates an item.\n")
    _commit(repo)
    _put(repo, "backend/svc/main.py", TWO_ITEMS + after + tail)
    _, out, _ = run()
    assert not any("items.md" in line and ": broken: " in line for line in _lines(out)), out


@pytest.mark.parametrize(
    ("outer", "listed"),
    [pytest.param("class Places:\n", ["3"], id="class"), pytest.param("def Places():\n", [], id="factory")],
)
def test_a_first_member_s_route_change_leaves_the_outer_name_unlisted(
    repo: Path, run: Run, outer: str, listed: list[str]
) -> None:
    head = 'from fastapi import APIRouter, FastAPI\n\napp = FastAPI()\nrouter = APIRouter(prefix="/places")\n\n\n'
    member = '    @router.patch("/{id}")\n    def update_place(id: int):\n        return id\n\n\n'
    member += ("Places()\n" if outer.startswith("def") else "") + "app.include_router(router)\n"
    _put(repo, "backend/svc/main.py", head + outer + member)
    _put(repo, "docs/places.md", "`Places` holds the handlers.\n\n`PATCH /places/{id}` updates a place.\n")
    _commit(repo)
    _put(repo, "backend/svc/main.py", head + outer + member.replace("patch", "put"))
    _, out, _ = run()
    found = [line.partition("docs/places.md:")[2].split(": ")[0] for line in _lines(out) if "places.md" in line]
    assert found == listed, out


CALLER = (
    "from fastapi import APIRouter, FastAPI\n\napp = FastAPI()\nrouter = APIRouter({prefix})\n"
    'ME, YOU = "/v1/me", "/v1/you"\n\n\n{outer}\n    @router.{method}({path})\n    def me(self):\n        return 1\n'
    "{tail}\n\napp.include_router(router)\n"
)


FACTORY = {"outer": "def Places():", "tail": "\n    Places()\n", "prefix": ""}


CLASS = {"outer": "class Places:", "tail": "", "prefix": 'prefix="/v1"'}


@pytest.mark.parametrize(
    ("shape", "before", "after", "listed"),
    [
        pytest.param(FACTORY, {"path": '"/v1/me"'}, {"path": '"/v2/me"'}, ["3"], id="factory"),
        pytest.param(CLASS, {"path": '"/me"'}, {"path": '"/me"', "method": "put"}, ["3"], id="short-path"),
        pytest.param(
            CLASS | {"prefix": ""}, {"path": "ME"}, {"path": "ME", "method": "put"}, ["3"], id="constant-path"
        ),
        pytest.param(CLASS, {"path": '"/me"'}, {"path": '"/you"'}, ["3"], id="short-path-moved"),
        pytest.param(CLASS | {"prefix": ""}, {"path": "ME"}, {"path": "YOU"}, ["3"], id="constant-path-moved"),
        pytest.param(CLASS, {"path": '"/me"'}, {"path": '"/me"', "outer": "class Places(object):"}, ["1"], id="outer"),
    ],
)
def test_a_first_member_s_route_change_still_opens_the_docs_of_its_path(
    repo: Path, run: Run, shape: dict[str, str], before: dict[str, str], after: dict[str, str], listed: list[str]
) -> None:
    _put(repo, "backend/svc/main.py", CALLER.format_map({"method": "get"} | shape | before))
    _put(repo, "docs/me.md", "`Places` serves the caller.\n\n`GET /v1/me` reads it.\n")
    _commit(repo)
    _put(repo, "backend/svc/main.py", CALLER.format_map({"method": "get"} | shape | after))
    _, out, _ = run()
    found = [line.partition("docs/me.md:")[2].split(": ")[0] for line in _lines(out) if "docs/me.md:" in line]
    assert found == listed, out


@pytest.mark.parametrize(
    ("path", "written"),
    [('"/"', "/"), ('"/{id}"', "/{id}"), ('"/api/me"', "/me"), ('"/a{id}"', "/a1")],
)
def test_a_redeclared_route_opens_a_doc_by_its_handler(repo: Path, run: Run, path: str, written: str) -> None:
    text = "from fastapi import FastAPI\n\napp = FastAPI()\n\n\n@app.{}({})\ndef me():\n    return 1\n"
    _put(repo, "backend/svc/main.py", text.format("get", path))
    _put(repo, "docs/me.md", f"`me` serves the caller.\n\n`GET {written}` reads it.\n")
    _commit(repo)
    _put(repo, "backend/svc/main.py", text.format("put", path))
    _, out, _ = run()
    found = [line.partition("docs/me.md:")[2].split(": ")[0] for line in _lines(out) if "docs/me.md:" in line]
    assert found == ["3"], out


@pytest.mark.parametrize("head_report", ["broken"], indirect=True)
@pytest.mark.parametrize(
    ("decorated", "method", "opened"),
    [
        pytest.param("@cache", "get", [], id="unrelated-decorator"),
        pytest.param("", "put", ["docs/route.md"], id="route-changed"),
    ],
)
def test_the_hooks_open_by_handler_name_only_docs_a_route_change_can_break(
    repo: Path, run: Run, monkeypatch: pytest.MonkeyPatch, decorated: str, method: str, opened: list[str]
) -> None:
    text = "from functools import cache\nfrom fastapi import FastAPI\n\napp = FastAPI()\n\n\n@app.{}('/me')\ndef me():\n    return 1\n\n\n{}\ndef create():\n    return 2\n"
    _put(repo, "backend/svc/main.py", text.format("get", ""))
    _put(repo, "docs/route.md", "`me` serves the caller.\n\n`GET /api/x` is another.\n")
    _put(repo, "docs/words.md", "Tell me how to create one.\n")
    _commit(repo)
    _put(repo, "backend/svc/main.py", text.format(method, decorated))
    found: list[str] = []
    candidates = doc_impact._Analysis._candidates

    def spy(self: Any, *args: Any) -> list[str]:
        out = candidates(self, *args)
        if self.broken_only:
            found.extend(doc for doc in out if doc in ("docs/route.md", "docs/words.md"))
        return out

    monkeypatch.setattr(doc_impact._Analysis, "_candidates", spy)
    run("--fail-on-broken")
    assert found == opened


@pytest.mark.parametrize(
    "written",
    [
        "**GET** /v1/me",
        "GET [/v1/me](x.md)",
        "**GET** [/v1/me](x.md)",
        "GET **/v1/me**",
        "GET */v1/me*",
        "`GET\n/v1/me`",
        "`  /v1/me  ` with `GET /v1/me`",
        "get `GET /v1/me`",
    ],
)
def test_the_hooks_open_every_form_of_a_route_mention(repo: Path, run: Run, written: str) -> None:
    text = "from fastapi import FastAPI\n\napp = FastAPI()\n\n\n@app.{}('/v1/me')\ndef me():\n    return 1\n"
    _put(repo, "backend/svc/main.py", text.format("get"))
    _put(repo, "docs/x.md", "# X\n")
    _put(repo, "docs/me.md", f"`me` serves the caller.\n\n{written} reads it.\n")
    _commit(repo)
    _put(repo, "backend/svc/main.py", text.format("put"))
    _, out, _ = run()
    assert any("docs/me.md:3: broken" in line for line in _lines(out)), out


SERVED = (
    'from fastapi import FastAPI\n\napp = FastAPI()\nP = "/api/me"\n\n\n'
    "class Places:\n    @app.get(P)\n    def home(self):\n        return 1\n\n\ndef other():\n    return 2\n"
)


@pytest.mark.parametrize(
    ("named", "after"),
    [
        pytest.param("Places", SERVED.replace("app.get", "app.put").replace("home", "start"), id="renamed"),
        pytest.param(
            "other",
            SERVED.replace("    @app.get(P)\n    def home(self):\n        return 1\n", "    pass\n").replace(
                "def other():", "def other(limit=1):"
            ),
            id="deleted",
        ),
    ],
)
def test_a_constant_path_handler_that_is_gone_opens_docs_by_name(repo: Path, run: Run, named: str, after: str) -> None:
    _put(repo, "backend/svc/main.py", SERVED)
    _put(repo, "docs/me.md", f"`{named}` is here.\n\n`GET /me` reads it.\n")
    _commit(repo)
    _put(repo, "backend/svc/main.py", after)
    _, out, _ = run()
    assert any("docs/me.md:3: broken" in line for line in _lines(out)), out


def test_a_tracked_doc_that_gitignore_matches_is_still_opened(repo: Path, run: Run) -> None:
    _put(repo, "backend/svc/gone.py", "def vanishing_rule():\n    return 1\n")
    _put(repo, "docs/kept/rules.md", "See `backend/svc/gone.py`.\n")
    _commit(repo)
    _put(repo, ".gitignore", "docs/kept/\n")
    _commit(repo)
    (repo / "backend/svc/gone.py").unlink()
    _, out, _ = run()
    assert any("docs/kept/rules.md:1:" in line for line in _lines(out)), out


def test_a_root_handler_moved_to_another_file_with_a_new_method_opens_docs_by_name(repo: Path, run: Run) -> None:
    head = "from fastapi import FastAPI\nfrom svc.pages import router\n\napp = FastAPI()\napp.include_router(router)\n"
    handler = "\n\n@{}('/')\ndef home():\n    return 1\n"
    pages = "from fastapi import APIRouter\n\nrouter = APIRouter()\n"
    _put(repo, "backend/svc/main.py", head + handler.format("app.get"))
    _put(repo, "backend/svc/pages.py", pages)
    _put(repo, "docs/home.md", "`home` is the start.\n\n`GET /` reads it.\n")
    _commit(repo)
    _put(repo, "backend/svc/main.py", head)
    _put(repo, "backend/svc/pages.py", pages + handler.format("router.post"))
    _, out, _ = run()
    assert any("docs/home.md:3: broken" in line for line in _lines(out)), out


def test_an_inner_decorator_does_not_turn_a_method_change_into_a_signature_change(repo: Path, run: Run) -> None:
    text = (
        "from fastapi import FastAPI\nfrom svc.tools import retry, twice\n\napp = FastAPI()\n\n\n"
        '@app.{}("/things/{{id}}")\ndef thing(id: int):\n    @{}\n    def inner():\n        return id\n\n    return inner()\n'
    )
    _put(repo, "backend/svc/main.py", text.format("get", "retry"))
    _put(repo, "docs/things.md", "`thing` reads one.\n\n`GET /things/{id}` reads it.\n")
    _commit(repo)
    _put(repo, "backend/svc/main.py", text.format("post", "twice"))
    _, out, _ = run()
    assert not any("signature changed" in line for line in _lines(out)), out
    assert any("docs/things.md:3" in line for line in _lines(out)), out


@pytest.mark.parametrize("renamed_before", [False, True])
def test_the_docs_check_names_a_rename_not_committed_yet(
    repo: Path, capsys: pytest.CaptureFixture[str], *, renamed_before: bool
) -> None:
    _put(repo, "app/rules.py", "def rules():\n    return 1\n")
    _put(repo, "docs/billing.md", "Rules live in `app/rules.py`.\n")
    _commit(repo)
    held = "app/rules.py"
    if renamed_before:
        _git(repo, "mv", held, "app/terms.py")
        _commit(repo)
        held = "app/terms.py"
    _git(repo, "mv", held, "app/limits.py")
    assert cli.main(["doc-check", "--repo-root", str(repo)]) == 1
    assert "Fix: renamed to app/limits.py, not committed yet; point the mention at app/limits.py" in (
        capsys.readouterr().out
    )


def test_a_staged_move_of_files_with_the_same_content_names_no_new_path(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    for package in ("p", "q"):
        _put(repo, f"app/{package}/__init__.py", '"""Package."""\n')
        _put(repo, f"app/{package}/{package}.py", f"def {package}():\n    return 1\n")
    _put(repo, "docs/packages.md", "See `app/p/__init__.py` and `app/q/__init__.py`.\n")
    _commit(repo)
    _git(repo, "mv", "app/p", "app/z")
    _git(repo, "mv", "app/q", "app/y")
    assert cli.main(["doc-check", "--repo-root", str(repo)]) == 1
    out = capsys.readouterr().out
    assert "not committed yet" not in out, out
    assert "restore app/p/__init__.py" in out, out


def _packages(repo: Path, held: str, moves: dict[str, str]) -> None:
    for package in moves:
        _put(repo, f"app/{package}/__init__.py", held)
        _put(repo, f"app/{package}/{package}.py", f"def {package}():\n    return 1\n")
    _put(repo, "docs/packages.md", "See `app/p/__init__.py`.\n")
    _commit(repo)
    for old, new in moves.items():
        _git(repo, "mv", f"app/{old}", f"app/{new}")


def _merge_a_branch(repo: Path) -> None:
    _git(repo, "checkout", "-q", "-b", "side", "HEAD~1")
    _put(repo, "side.txt", "side\n")
    _commit(repo)
    _git(repo, "checkout", "-q", "-")
    _git(repo, "merge", "-q", "--no-edit", "side")


@pytest.mark.parametrize("merged", [False, True], ids=["one-line history", "merged history"])
@pytest.mark.parametrize("held", ['"""Package."""\n', ""], ids=["same line", "empty"])
def test_a_committed_move_of_files_with_the_same_content_names_no_new_path(
    repo: Path, capsys: pytest.CaptureFixture[str], held: str, *, merged: bool
) -> None:
    _packages(repo, held, {"p": "z", "q": "y"})
    _commit(repo)
    if merged:
        _merge_a_branch(repo)
    assert cli.main(["doc-check", "--repo-root", str(repo)]) == 1
    out = capsys.readouterr().out
    assert "renamed to app/" not in out, out
    assert "restore app/p/__init__.py" in out, out


@pytest.mark.parametrize("merged", [False, True], ids=["one-line history", "merged history"])
def test_a_committed_move_of_content_no_other_file_holds_names_the_new_path(
    repo: Path, capsys: pytest.CaptureFixture[str], *, merged: bool
) -> None:
    _packages(repo, '"""Package."""\n', {"p": "z"})
    _commit(repo)
    if merged:
        _merge_a_branch(repo)
    assert cli.main(["doc-check", "--repo-root", str(repo)]) == 1
    assert "renamed to app/z/__init__.py in " in capsys.readouterr().out


@pytest.mark.parametrize("held", ['"""Package."""\n', ""], ids=["same line", "empty"])
@pytest.mark.parametrize("staged", [True, False], ids=["staged", "not staged"])
def test_doc_impact_names_no_new_path_for_files_with_the_same_content(
    repo: Path, run: Run, held: str, *, staged: bool
) -> None:
    _packages(repo, held, {"p": "z", "q": "y"})
    if not staged:
        _git(repo, "reset", "-q")
    code, out, err = run()
    assert code == 0, err
    assert "app/p/__init__.py was deleted" in out, out
    assert "renamed to app/y" not in out, out
    assert "renamed to app/z" not in out, out


@pytest.mark.os_dependent
@pytest.mark.parametrize("form", ["crlf", "symlink", "large"])
@pytest.mark.parametrize("args", [(), ("--base", "HEAD")], ids=["default", "base"])
def test_doc_impact_compares_what_git_stores_not_the_bytes_on_disk(
    repo: Path, run: Run, form: str, args: tuple[str, ...]
) -> None:
    held = {"crlf": "A = 1\n", "symlink": "A = 1\n", "large": "x" * 1_200_000}[form]
    if form == "crlf":
        _git(repo, "config", "core.autocrlf", "true")
    for package in ("p", "q"):
        _put(repo, f"app/{package}/{package}.py", f"def {package}():\n    return 1\n")
        if form == "symlink":
            (repo / f"app/{package}/__init__.py").symlink_to("base.py")
        else:
            _put(repo, f"app/{package}/__init__.py", held)
    _put(repo, "docs/packages.md", "See `app/p/__init__.py`.\n")
    _commit(repo)
    if form == "crlf":
        for package in ("p", "q"):
            (repo / f"app/{package}/__init__.py").write_bytes(b"A = 1\r\n")
    _git(repo, "mv", "app/p", "app/z")
    _git(repo, "mv", "app/q", "app/y")

    code, out, err = run(*args)

    assert code == 0, err
    assert "renamed to app/y" not in out, out
    assert "renamed to app/z" not in out, out


@pytest.mark.parametrize("state", ["staged", "not staged", "committed"])
def test_a_copy_edited_on_the_way_leaves_the_other_without_a_new_path(
    repo: Path, run: Run, capsys: pytest.CaptureFixture[str], state: str
) -> None:
    held = "".join(f"LINE_{i} = {i}\n" for i in range(10))
    _packages(repo, held, {"p": "z", "q": "y"})
    _put(repo, "docs/packages.md", "See `app/q/__init__.py`.\n")
    _put(repo, "app/z/__init__.py", held + "MORE = 1\n")
    _git(repo, "add", "-A")
    if state == "not staged":
        _git(repo, "reset", "-q")
    if state == "committed":
        _commit(repo)
    else:
        _, out, _ = run()
        assert "renamed to app/" not in out, out

    cli.main(["doc-check", "--repo-root", str(repo)])
    out = capsys.readouterr().out
    assert "renamed to app/" not in out, out


def test_a_sibling_that_was_only_edited_does_not_hide_a_rename(repo: Path, capsys: pytest.CaptureFixture[str]) -> None:
    _packages(repo, '"""Package."""\n', {"p": "z"})
    _put(repo, "app/q/__init__.py", '"""Package."""\n')
    _commit(repo)
    _git(repo, "rm", "-q", "app/z/__init__.py")
    _commit(repo)
    _put(repo, "app/z/__init__.py", '"""Package."""\n')
    _commit(repo)
    _git(repo, "mv", "app/z/__init__.py", "app/z/core.py")
    _put(repo, "app/q/__init__.py", "Q = 1\n")
    _put(repo, "docs/packages.md", "See `app/z/__init__.py`.\n")
    _commit(repo)
    _merge_a_branch(repo)

    assert cli.main(["doc-check", "--repo-root", str(repo)]) == 1
    assert "renamed to app/z/core.py in " in capsys.readouterr().out


@pytest.mark.parametrize("staged", [True, False], ids=["staged", "not staged"])
def test_a_doc_with_a_twin_is_still_broken_and_gets_no_path_of_the_other(repo: Path, run: Run, *, staged: bool) -> None:
    for package in ("p", "q"):
        _put(repo, f"pkg/{package}/AGENTS.md", "See [style](../../STYLE.md).\n")
        _put(repo, f"pkg/{package}/{package}.py", f"def {package}():\n    return 1\n")
    _put(repo, "STYLE.md", "# Style\n")
    _commit(repo)
    (repo / "libs/py").mkdir(parents=True)
    for package in ("p", "q"):
        _git(repo, "mv", f"pkg/{package}", f"libs/py/{package}")
    if not staged:
        _git(repo, "reset", "-q")

    code, out, err = run("--fail-on-broken")

    assert code == 1, err
    assert "libs/py/p/AGENTS.md:1: broken:" in out, out
    assert "libs/py/q/AGENTS.md:1: broken:" in out, out
    assert "moved from" not in out, out
    assert "point the link at" not in out, out


@pytest.mark.parametrize("staged", [True, False], ids=["staged", "not staged"])
def test_moved_twins_change_no_definition(repo: Path, run: Run, *, staged: bool) -> None:
    for package in ("p", "q"):
        _put(repo, f"fn/{package}/util.py", "def helper(a):\n    return a\n")
    _put(repo, "docs/fn.md", "Call `helper`.\n")
    _commit(repo)
    (repo / "src").mkdir(exist_ok=True)
    _git(repo, "mv", "fn", "src/fn")
    if not staged:
        _git(repo, "reset", "-q")

    code, out, err = run()

    assert code == 0, err
    assert "changed: `helper`" not in out, out


@pytest.mark.parametrize(
    ("before", "after"),
    [
        pytest.param(["tests/__init__.py"], ["e2e/__init__.py", "backend/tests/__init__.py"], id="a-like-name-added"),
        pytest.param(["CLAUDE.md", "web/CLAUDE.md"], ["frontend/CLAUDE.md"], id="one-of-two-deleted"),
        pytest.param(["tests/__init__.py"], ["a/tests/__init__.py", "b/tests/__init__.py"], id="copied-twice"),
    ],
)
@pytest.mark.parametrize("committed", [True, False], ids=["committed", "staged"])
def test_a_like_name_is_no_proof_where_the_content_does_not_all_fit(
    repo: Path, run: Run, capsys: pytest.CaptureFixture[str], before: list[str], after: list[str], *, committed: bool
) -> None:
    for path in before:
        _put(repo, path, "held\n")
    _put(repo, "docs/moves.md", "".join(f"See `{path}`.\n" for path in before))
    _commit(repo)
    for path in before:
        _git(repo, "rm", "-q", path)
    for path in after:
        _put(repo, path, "held\n")
    _git(repo, "add", "-A")
    if committed:
        _commit(repo)
    else:
        _, out, _ = run()
        assert "renamed to" not in out, out

    cli.main(["doc-check", "--repo-root", str(repo)])
    out = capsys.readouterr().out
    assert "renamed to" not in out, out


@pytest.mark.parametrize("state", ["staged", "not staged", "committed"])
def test_a_repo_root_below_the_top_of_the_git_repository(
    repo: Path, capsys: pytest.CaptureFixture[str], state: str
) -> None:
    root = repo / "svc"
    _put(root, ".stack-intel/config.toml", '[docs]\nscope = ["docs/**/*.md"]\n')
    _put(root, "app/rules.py", "def helper():\n    return 1\n")
    _put(root, "app/core.py", "def load(a):\n    return a\n\n\ndef drop():\n    return 2\n")
    _put(root, "docs/a.md", "See `app/rules.py`. Call `load` and `drop`.\n\n[core](../app/core.py)\n")
    _put(root, "docs/guide.md", "Read [setup](setup.md).\n")
    _put(root, "docs/setup.md", "# Setup\n")
    _commit(repo)
    _git(repo, "mv", "svc/app/rules.py", "svc/app/limits.py")
    _put(root, "app/core.py", "def load(a, b):\n    return a\n")
    (root / "docs/deep").mkdir()
    _git(repo, "mv", "svc/docs/guide.md", "svc/docs/deep/guide.md")
    if state == "committed":
        _commit(repo)
    else:
        _git(repo, "add", "-A")
    if state == "not staged":
        _git(repo, "reset", "-q")
    base = ["--base", "HEAD~1"] if state == "committed" else []

    code = cli.main(["doc-impact", "--repo-root", str(root), "--fail-on-broken", *base])
    out, err = capsys.readouterr()

    assert code == 1, out + err
    assert "could not be read" not in err, err
    assert "app/rules.py was renamed to app/limits.py" in out, out
    assert "`drop`" in out, out
    assert "changed: `load`" in out, out
    assert "docs/deep/guide.md was moved from docs/guide.md" in out, out


@pytest.mark.parametrize("work_tree", [None, "."])
def test_a_git_hook_of_a_linked_worktree_reads_a_subfolder(
    repo: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    work_tree: str | None,
) -> None:
    _put(repo, "svc/.stack-intel/config.toml", '[docs]\nscope = ["docs/**/*.md"]\n')
    _put(repo, "svc/app/rules.py", "def helper():\n    return 1\n")
    _put(repo, "svc/docs/a.md", "See `app/rules.py`.\n")
    _commit(repo)
    linked = tmp_path / "linked"
    _git(repo, "worktree", "add", "-q", str(linked), "-b", "other")
    _git(linked, "mv", "svc/app/rules.py", "svc/app/limits.py")
    # What git exports to such a hook: the git directory, and under ``git --work-tree=.`` that too.
    if work_tree is not None:
        monkeypatch.setenv("GIT_WORK_TREE", work_tree)
        monkeypatch.chdir(linked)
    monkeypatch.setenv("GIT_DIR", _git(linked, "rev-parse", "--absolute-git-dir"))

    code = cli.main(["doc-impact", "--repo-root", str(linked / "svc"), "--staged", "--fail-on-broken"])
    out, err = capsys.readouterr()

    assert code == 1, out + err
    assert "could not be read" not in err, err
    assert "app/rules.py was renamed to app/limits.py" in out, out


def test_a_superproject_s_own_check_in_its_hook_reads_past_its_submodule(
    repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    library = git_init(tmp_path / "library")
    _put(library, "lib.py", "X = 1\n")
    _commit(library)
    _git(repo, "-c", "protocol.file.allow=always", "submodule", "add", "-q", str(library), "vendor")
    _commit(repo, "a submodule")
    _git(repo, "mv", "backend/svc/util.py", "backend/svc/helpers.py")
    argv = ["doc-impact", "--repo-root", str(repo), "--staged"]
    outside = (cli.main(argv), *capsys.readouterr())
    # A plain commit in the main checkout gets the index by a relative path.
    monkeypatch.setenv("GIT_INDEX_FILE", ".git/index")
    monkeypatch.chdir(repo)

    assert (cli.main(argv), *capsys.readouterr()) == outside


def test_a_work_tree_the_hook_names_is_not_a_submodule_s(
    repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    library = git_init(tmp_path / "library")
    _put(library, "lib.py", "X = 1\n")
    # A second file, so the submodule still reads as checked out.
    _put(library, "keep.py", "Y = 1\n")
    _commit(library)
    _git(repo, "-c", "protocol.file.allow=always", "submodule", "add", "-q", str(library), "vendor")
    _put(repo, "docs/other.md", "# Other\n\nSee `vendor/lib.py`.\n")
    _commit(repo, "a submodule")
    (repo / "vendor" / "lib.py").unlink()
    argv = ["doc-check", "--repo-root", str(repo)]
    outside = (cli.main(argv), *capsys.readouterr())
    # ``git --work-tree=. commit`` exports it to the hook.
    monkeypatch.setenv("GIT_WORK_TREE", ".")
    monkeypatch.chdir(repo)

    assert "vendor/lib.py" in outside[1], outside
    assert (cli.main(argv), *capsys.readouterr()) == outside


@pytest.mark.parametrize("work_tree", [None, "."])
@pytest.mark.parametrize("index", ["absolute", "relative"])
@pytest.mark.parametrize("checkout", ["main", "linked"])
def test_a_superproject_s_hook_checks_its_submodule(
    repo: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    checkout: str,
    index: str,
    work_tree: str | None,
) -> None:
    library = git_init(tmp_path / "library")
    _put(library, ".stack-intel/config.toml", '[docs]\nscope = ["docs/**/*.md"]\n')
    _put(library, "app/rules.py", "def helper():\n    return 1\n")
    _put(library, "docs/a.md", "See `app/rules.py` and `app/gone.py`.\n")
    _commit(library)
    _git(repo, "-c", "protocol.file.allow=always", "submodule", "add", "-q", str(library), "vendor")
    _commit(repo, "a submodule")
    top = repo
    if checkout == "linked":
        top = tmp_path / "linked"
        _git(repo, "worktree", "add", "-q", str(top), "-b", "other")
        _git(top, "-c", "protocol.file.allow=always", "submodule", "update", "-q", "--init")
    argv = ["doc-check", "--repo-root", str(top / "vendor")]
    outside = (cli.main(argv), *capsys.readouterr())
    # What git exports to the superproject's pre-commit hook: its index, and in a linked worktree its git directory.
    git_dir = _git(top, "rev-parse", "--absolute-git-dir")
    if checkout == "linked":
        monkeypatch.setenv("GIT_DIR", git_dir)
    # A linked worktree's index is always given in full; a subfolder is where the relative one misleads.
    exported = ".git/index" if index == "relative" and checkout == "main" else f"{git_dir}/index"
    monkeypatch.setenv("GIT_INDEX_FILE", exported)
    monkeypatch.chdir(top / "docs" if index == "relative" else top)
    # Under ``git --work-tree=.`` it gets both, from the top of the work tree.
    if work_tree is not None:
        monkeypatch.setenv("GIT_WORK_TREE", work_tree)
        monkeypatch.setenv("GIT_DIR", ".git" if checkout == "main" else git_dir)
        monkeypatch.chdir(top)

    inside = (cli.main(argv), *capsys.readouterr())

    assert outside[0] == 1, outside
    assert inside == outside
    assert os.environ["GIT_INDEX_FILE"] == exported


@pytest.mark.parametrize("spelled", ["absolute", "relative"])
@pytest.mark.parametrize("store", ["bare", "separate", "core-worktree"])
def test_a_hook_of_a_store_kept_elsewhere_checks_its_submodule(
    repo: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    store: str,
    spelled: str,
) -> None:
    library = git_init(tmp_path / "library")
    _put(library, ".stack-intel/config.toml", '[docs]\nscope = ["docs/**/*.md"]\n')
    _put(library, "app/rules.py", "def helper():\n    return 1\n")
    _put(library, "docs/a.md", "See `app/rules.py`.\n")
    _commit(library)
    home = tmp_path / "home-tree"
    home.mkdir()
    git_dir = home / ".dotfiles" if store == "bare" else tmp_path / "separate.git"
    if store == "separate":
        subprocess.run(["git", "init", "-q", "--separate-git-dir", str(git_dir), str(home)], check=True)
    else:
        subprocess.run(["git", "init", "-q", "--bare", str(git_dir)], check=True)
    at = (f"--git-dir={git_dir}", f"--work-tree={home}")
    if store == "core-worktree":
        # The store's own settings name the work tree, so git exports no ``GIT_WORK_TREE``.
        (home / ".git").unlink(missing_ok=True)
        _git(tmp_path, f"--git-dir={git_dir}", "config", "core.bare", "false")
        _git(tmp_path, f"--git-dir={git_dir}", "config", "core.worktree", str(home))
        at = (f"--git-dir={git_dir}",)
    _git(home, *at, "-c", "protocol.file.allow=always", "submodule", "add", "-q", str(library), "vendor")
    _git(home, *at, "commit", "-q", "-m", "a submodule")
    _git(home / "vendor", "mv", "app/rules.py", "app/limits.py")
    argv = ["doc-impact", "--repo-root", str(home / "vendor"), "--staged", "--fail-on-broken"]
    outside = (cli.main(argv), *capsys.readouterr())
    # What git exports to the store's pre-commit hook under ``--git-dir`` and ``--work-tree``.
    exported = str(git_dir) if spelled == "absolute" else os.path.relpath(git_dir, home)
    monkeypatch.setenv("GIT_DIR", exported)
    if store != "core-worktree":
        monkeypatch.setenv("GIT_WORK_TREE", ".")
    monkeypatch.setenv("GIT_INDEX_FILE", f"{exported}/index")
    monkeypatch.chdir(home)

    assert outside[0] == 1, outside
    assert (cli.main(argv), *capsys.readouterr()) == outside


def test_a_hook_that_changed_folder_keeps_the_store_that_names_no_work_tree(
    repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A second repository over the same folder, used through an alias: not bare, and it names no work tree.
    store = git_init(tmp_path / "private") / ".git"
    monkeypatch.setenv("GIT_DIR", str(store))
    monkeypatch.chdir(repo / "backend")

    with code_paths.hook_git_variables(repo):
        assert os.environ["GIT_DIR"] == str(store)


@pytest.mark.os_dependent
def test_a_core_worktree_in_another_letter_case_is_the_same_folder(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project = git_init(tmp_path / "CaseProj")
    if not (tmp_path / "caseproj").exists():
        pytest.skip("this file system tells letter case apart")
    store = tmp_path / "overlay.git"
    subprocess.run(["git", "init", "-q", "--bare", str(store)], check=True)
    _git(tmp_path, f"--git-dir={store}", "config", "core.bare", "false")
    _git(tmp_path, f"--git-dir={store}", "config", "core.worktree", str(tmp_path / "caseproj"))
    monkeypatch.setenv("GIT_DIR", str(store))
    monkeypatch.chdir(tmp_path)

    with code_paths.hook_git_variables(project):
        assert os.environ["GIT_DIR"] == str(store)


def test_an_overlay_s_store_stays_for_the_work_tree_it_is_laid_over(
    repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = tmp_path / "overlay.git"
    subprocess.run(["git", "init", "-q", "--bare", str(store)], check=True)
    monkeypatch.setenv("GIT_DIR", str(store))
    monkeypatch.setenv("GIT_WORK_TREE", ".")
    monkeypatch.chdir(repo)
    for folder in (repo, repo / "backend"):
        with code_paths.hook_git_variables(folder):
            assert (os.environ["GIT_DIR"], os.environ["GIT_WORK_TREE"]) == (str(store), str(Path.cwd()))


def test_a_removed_current_folder_is_no_traceback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    gone = tmp_path / "gone"
    gone.mkdir()
    monkeypatch.chdir(gone)
    gone.rmdir()

    assert cli.main(["doc-check"]) == 2
    assert "pass --repo-root" in capsys.readouterr().err


def test_a_git_dir_no_folder_leads_to_stays_in_the_environment(
    repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bare = tmp_path / "bare.git"
    subprocess.run(["git", "init", "-q", "--bare", str(bare)], check=True)
    monkeypatch.setenv("GIT_DIR", str(bare))
    for folder in (tmp_path, repo):
        with code_paths.hook_git_variables(folder):
            assert os.environ["GIT_DIR"] == str(bare)


@pytest.mark.parametrize(
    ("edited", "fix"),
    [
        pytest.param(
            "".join(f"LINE_{i} = {i}\n" for i in range(9)) + "LINE_9 = 0\n",
            "possibly renamed to app/limits.py, not committed yet (",
            id="edited",
        ),
        pytest.param(
            "".join(f"LINE_{i} = {i}\n" for i in reversed(range(10))),
            "possibly renamed to app/limits.py, not committed yet (99% similar)",
            id="reordered",
        ),
        pytest.param(None, "remove the mention, or restore app/rules.py", id="deleted"),
    ],
)
def test_the_fix_of_a_staged_change_says_only_what_git_shows(
    repo: Path, capsys: pytest.CaptureFixture[str], edited: str | None, fix: str
) -> None:
    _put(repo, "app/rules.py", "".join(f"LINE_{i} = {i}\n" for i in range(10)))
    _put(repo, "app/other.py", "OTHER = 1\n")
    _put(repo, "docs/billing.md", "Rules live in `app/rules.py`.\n")
    _commit(repo)
    if edited is None:
        _git(repo, "rm", "-q", "app/rules.py")
    else:
        _git(repo, "mv", "app/rules.py", "app/limits.py")
        _put(repo, "app/limits.py", edited)
        _git(repo, "add", "app/limits.py")
    assert cli.main(["doc-check", "--repo-root", str(repo)]) == 1
    out = capsys.readouterr().out
    assert fix in out, out


KEPT = "class Ref:\n    line: int = 0\n\n    def read(self):\n        return self.line\n"
ADDED = "\n\nclass Row:\n    line: int = 0\n"
FETCH = "def fetch(url):\n    return url\n"
METHOD = "class {}:\n    def fetch(self, url, retries):\n        return url\n"
STORE = "\n\nclass SessionStore:\n    pass\n"


@pytest.mark.parametrize(
    ("mention", "before", "after", "listed"),
    [
        pytest.param("line", {}, {"a.py": KEPT + ADDED}, [], id="new-field"),
        pytest.param("line", {}, {"b.py": ADDED}, [], id="new-file"),
        pytest.param("Row.line", {}, {"a.py": KEPT + ADDED}, ["3"], id="named-ahead"),
        pytest.param("line", {}, {"a.py": KEPT.replace("line: int = 0", 'line: str = ""')}, ["3"], id="changed"),
        pytest.param(
            "line",
            {},
            {"a.py": "x = 1\n", "b.py": KEPT.replace("line: int = 0", 'line: str = ""')},
            ["3"],
            id="moved-and-changed",
        ),
        pytest.param(
            "fetch()",
            {"a.py": FETCH, "o.py": METHOD.format("Other")},
            {"a.py": METHOD.format("Client")},
            ["3"],
            id="replaced",
        ),
        pytest.param(
            "fetch()",
            {"a.py": FETCH, "o.py": FETCH},
            {"a.py": METHOD.format("Client"), "o.py": FETCH + "X = 1\n"},
            ["3"],
            id="replaced-beside-a-changed-twin",
        ),
        pytest.param(
            "SessionStore", {}, {"a.py": KEPT + STORE, "s.rs": "pub struct SessionStore;\n"}, ["3"], id="rust-too"
        ),
        pytest.param(
            "fetch()",
            {"test_a.py": "def test_it():\n    def fetch(url):\n        return url\n"},
            {"a.py": KEPT + "\n\n" + FETCH},
            ["3"],
            id="only-a-local-before",
        ),
    ],
)
def test_a_new_definition_of_a_name_that_already_resolved_is_not_listed(
    repo: Path, run: Run, mention: str, before: dict[str, str], after: dict[str, str], listed: list[str]
) -> None:
    for name, text in ({"a.py": KEPT} | before).items():
        _put(repo, f"backend/svc/{name}", text)
    _put(repo, "docs/refs.md", f"# Refs\n\nEvery finding has a `{mention}`.\n")
    _commit(repo)
    for name, text in after.items():
        _put(repo, f"backend/svc/{name}", text)
    _git(repo, "add", "-A")
    _, out, _ = run()
    found = [line.partition("docs/refs.md:")[2].split(": ")[0] for line in _lines(out) if "docs/refs.md:" in line]
    assert found == listed, out


def test_a_route_a_second_app_no_longer_serves_is_broken(repo: Path, run: Run) -> None:
    served = (
        'from fastapi import FastAPI\n\nadmin = FastAPI()\n\n\n@admin.get("/admin/users")\ndef users():\n    pass\n'
    )
    _put(repo, "backend/svc/admin.py", served)
    _put(repo, "docs/admin.md", "# Admin\n\nList with `GET /admin/users`.\n")
    _commit(repo)
    _put(repo, "backend/svc/admin.py", served.replace("/admin/users", "/admin/people"))
    code, out, err = run("--base", "HEAD")
    assert code == 0, err
    assert [line for line in _lines(out) if "docs/admin.md" in line and "broken" in line], out


_SECOND = "from fastapi import FastAPI\n\nadmin = FastAPI()\n"


def _admin(*routes: str) -> str:
    return _SECOND + "".join(f"\n\n@admin.{route}\ndef h{n}():\n    pass\n" for n, route in enumerate(routes))


_PRINT = '@app.post("/api/printers/{id}/test")'


@pytest.mark.parametrize(
    ("admin", "gap"),
    [
        pytest.param(_admin('post("/admin/api/printers/{id}/test")'), "", id="end-of-its-path"),
        pytest.param(_admin('get("/api/printers/{id}/test")'), "", id="another-method"),
        pytest.param(_admin('post("/api/printers/{id}/{action}")'), "", id="a-word-in-a-parameter"),
        pytest.param(_admin('post("/{full_path:path}")'), "", id="its-catch-all"),
        pytest.param(
            _admin('get("/api/printers/{id}/test")'),
            '\n\napp.include_router(getattr(__import__("x"), "router"))\n',
            id="another-method-under-a-gap",
        ),
        pytest.param(
            _admin('post("/api/printers/{a}/{b}")'),
            '\n\napp.include_router(getattr(__import__("x"), "router"))\n',
            id="weakly-under-a-gap",
        ),
    ],
)
def test_a_second_app_hides_no_removed_route_it_does_not_serve(repo: Path, run: Run, admin: str, gap: str) -> None:
    _put(repo, "backend/svc/admin.py", admin)
    _put(repo, "backend/svc/main.py", MAIN + gap)
    _commit(repo)
    _put(repo, "backend/svc/main.py", MAIN.replace(_PRINT, '@app.post("/api/printers/{id}/probe")') + gap)
    code, out, err = run("--base", "HEAD")
    assert code == 0, err
    assert [line for line in _lines(out) if line.startswith("docs/api.md:3: broken:")], out


_GAP = '\n\napp.include_router(getattr(__import__("x"), "router"))\n'
_USERS = _admin('get("/admin/users")')


@pytest.mark.parametrize("gap", ["", _GAP], ids=["read", "under-a-gap"])
@pytest.mark.parametrize(
    ("after", "broken"),
    [
        pytest.param(_USERS + '\n\n@admin.get("/admin/new")\ndef new():\n    pass\n', False, id="another-route"),
        pytest.param(_USERS.replace('users")', 'users", tags=["x"])'), False, id="another-keyword"),
        pytest.param(_admin('post("/admin/users")'), True, id="another-method"),
        pytest.param(_admin('get("/admin/people")'), True, id="another-path"),
        pytest.param(_SECOND, True, id="removed"),
    ],
)
def test_a_second_apps_route_is_broken_only_once_it_stops_serving_it(
    repo: Path, run: Run, gap: str, after: str, *, broken: bool
) -> None:
    _put(repo, "backend/svc/admin.py", _USERS)
    _put(repo, "backend/svc/main.py", MAIN + gap)
    _put(repo, "docs/admin.md", "# Admin\n\nList with `GET /admin/users`.\n")
    _commit(repo)
    _put(repo, "backend/svc/admin.py", after)
    code, out, err = run("--base", "HEAD")
    assert code == 0, err
    assert bool([line for line in _lines(out) if line.startswith("docs/admin.md:3: broken:")]) is broken, out


@pytest.mark.parametrize("gap", ["", _GAP], ids=["read", "under-a-gap"])
def test_a_route_the_app_drops_and_a_second_app_serves_is_not_broken(repo: Path, run: Run, gap: str) -> None:
    _put(repo, "backend/svc/admin.py", _admin('post("/api/printers/{id}/test")'))
    _put(repo, "backend/svc/main.py", MAIN + gap)
    _commit(repo)
    _put(repo, "backend/svc/main.py", MAIN.replace(_PRINT, '@app.post("/api/printers/{id}/probe")') + gap)
    code, out, err = run("--base", "HEAD")
    assert code == 0, err
    assert not [line for line in _lines(out) if line.startswith("docs/api.md:3: broken:")], out


@pytest.mark.parametrize(
    "after",
    [
        pytest.param(_admin('get("/kiosk/checkout", tags=["x"])'), id="another-keyword"),
        pytest.param(_SECOND, id="removed"),
    ],
)
def test_a_tail_that_was_ambiguous_at_the_base_is_not_broken(repo: Path, run: Run, after: str) -> None:
    shop = "".join(f'\n\n@app.get("/{name}/checkout")\ndef {name}():\n    pass\n' for name in ("shop", "cart"))
    _put(repo, "backend/svc/main.py", MAIN + shop)
    _put(repo, "backend/svc/admin.py", _admin('get("/kiosk/checkout")'))
    _put(repo, "docs/tail.md", "# Tail\n\nPay with `GET .../checkout`.\n")
    _commit(repo)
    _put(repo, "backend/svc/admin.py", after)
    _put(repo, "backend/svc/main.py", MAIN + shop + "\nX = 1\n")
    _put(repo, "docs/tail.md", "# Tail\n\nPay with `GET .../checkout`.\n\nMore.\n")
    code, out, err = run("--base", "HEAD")
    assert code == 0, err
    assert not [line for line in _lines(out) if "broken" in line], out


_ROUTERS = (
    "from fastapi import APIRouter, FastAPI\n\napp = FastAPI()\nrouter = APIRouter()\n\n\n"
    '@router.get("/v1/me")\ndef me():\n    return 1\n\n\n'
)
_UNROUTED: dict[str, tuple[str, tuple[str, str], str]] = {
    "a short module constant": (
        'ME = "/v1/me"\n\n\n@app.get(ME)\ndef me():\n    return 1\n',
        ('"/v1/me"', '"/v1/zz"'),
        "GET /v1/me",
    ),
    "a prefix on a settings class": (
        (
            'class Settings:\n    prefix: str = "/v1"\n\n\nrouter = APIRouter(prefix=Settings.prefix)\n\n\n'
            '@router.get("/users")\ndef users():\n    return 1\n\n\napp.include_router(router)\n'
        ),
        ('"/v1"', '"/v2"'),
        "GET /v1/users",
    ),
    "an include that is gone": (
        _ROUTERS + "app.include_router(router)\n",
        ("app.include_router(router)\n", ""),
        "GET /v1/me",
    ),
    "a removed route whose path is kept in a name": (
        '@app.get("/v1/me")\ndef me():\n    return 1\n',
        ('@app.get("/v1/me")\ndef me():\n    return 1\n', 'OLD = "/v1/me"\n'),
        "GET /v1/me",
    ),
    "an added route that is gone": (
        'def me():\n    return 1\n\n\napp.add_api_route("/v1" + "/me", me)\n',
        ('app.add_api_route("/v1" + "/me", me)\n', ""),
        "GET /v1/me",
    ),
}
_UNREAD = '\n\nfrom svc import plugins\n\napp.include_router(getattr(plugins, "extra"))\n'


@pytest.mark.parametrize("edit", ["", "the app partly unread", "the mention's line reworded"])
@pytest.mark.parametrize("form", _UNROUTED)
def test_a_route_the_change_takes_away_is_broken(repo: Path, run: Run, form: str, edit: str) -> None:
    source, (old, new), mention = _UNROUTED[form]
    main = "from fastapi import APIRouter, FastAPI\n\napp = FastAPI()\n" + source
    if edit == "the app partly unread":
        main += _UNREAD
        _put(repo, "backend/svc/plugins.py", "")
    _put(repo, "backend/svc/main.py", main)
    _put(repo, "docs/api.md", f"# API\n\nCall `{mention}`.\n")
    _commit(repo)
    _put(repo, "backend/svc/main.py", main.replace(old, new))
    if edit == "the mention's line reworded":
        _put(repo, "docs/api.md", f"# API\n\nPlease call `{mention}` now.\n")

    code, out, _ = run("--fail-on-broken")

    assert code == (0 if edit == "the mention's line reworded" else 1)
    assert [line.split(" (")[0] for line in _lines(out)] == [f"docs/api.md:3: broken: {mention}"]


@pytest.mark.parametrize(
    ("old", "new"),
    [('ME = "/api/me"\n', "from svc.paths import ME\n"), ('DATA = "/srv/data"\n', "")],
    ids=["a constant that moved", "a file path constant removed"],
)
def test_a_route_still_served_is_not_broken_by_a_removed_path_constant(
    repo: Path, run: Run, old: str, new: str
) -> None:
    main = (
        'from fastapi import FastAPI\n\napp = FastAPI()\nME = "/api/me"\nDATA = "/srv/data"\n\n\n'
        "@app.get(ME)\ndef me():\n    return 1\n"
    )
    _put(repo, "backend/svc/main.py", main)
    _put(repo, "docs/api.md", "# API\n\nCall `GET /api/me`.\n")
    _commit(repo)
    _put(repo, "backend/svc/paths.py", 'ME = "/api/me"\n')
    _put(repo, "backend/svc/main.py", main.replace(old, new))

    assert run("--fail-on-broken") == (0, "", "")


_UNSEARCHABLE: dict[str, tuple[dict[str, str], str]] = {
    "a link": ({"docs/link.md": "../notes/run.md"}, "docs/link.md"),
    "a chain of links": ({"notes/hop.md": "run.md", "docs/link.md": "../notes/hop.md"}, "docs/link.md"),
    "a link into a submodule": ({"docs/link.md": "library/guide.md"}, "docs/link.md"),
    "a link to an ignored file": ({"docs/link.md": "../ignored/run.md"}, "docs/link.md"),
    "a rules folder that is a link": ({".claude/rules": "../team"}, "team/run.md"),
}


def _library(repo: Path, tmp_path: Path, text: str) -> None:
    library = git_init(tmp_path / "library")
    _put(library, "guide.md", text)
    _commit(library)
    _git(repo, "-c", "protocol.file.allow=always", "submodule", "add", "-q", str(library), "docs/library")


@pytest.mark.os_dependent
@pytest.mark.parametrize("form", _UNSEARCHABLE)
def test_docs_git_grep_cannot_search_are_read_as_doc_check_reads_them(repo: Path, tmp_path: Path, form: str) -> None:
    links, doc = _UNSEARCHABLE[form]
    claim = "Run `python tools/mail.py`.\n"
    _library(repo, tmp_path, claim)
    _put(repo, "tools/mail.py", "def send():\n    return 1\n")
    _put(repo, "notes/run.md", claim)
    _put(repo, "ignored/run.md", claim)
    _put(repo, "team/run.md", claim)
    _put(repo, ".gitignore", "ignored/\n")
    (repo / ".claude").mkdir()
    for link, target in links.items():
        (repo / link).symlink_to(target)
    (repo / "docs/loop.md").symlink_to("loop.md")
    (repo / "docs/dangling.md").symlink_to("../notes/gone.md")
    (repo / "docs/outside.md").symlink_to("../../library/guide.md")
    _commit(repo)
    _git(repo, "mv", "tools/mail.py", "tools/post.py")

    config, head = _analysis(repo)
    report = doc_impact.analyze(repo, config, "base", "HEAD", head)

    broken = {impact.doc for impact in report.impacts if impact.cls == "broken"}
    assert broken >= {doc, "docs/library/guide.md"}
    assert not broken & {"docs/loop.md", "docs/dangling.md", "docs/outside.md"}


def test_a_submodule_doc_that_names_nothing_the_change_touched_is_not_read(
    repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _library(repo, tmp_path, "Nothing about the code here.\n")
    _commit(repo)
    _put(repo, "backend/svc/util.py", "def helper():\n    return 1\n")
    config, head = _analysis(repo)
    read: list[str] = []
    report = head.report

    def recorded(docs: Sequence[str], **kwargs: Any) -> DocReportResult:
        read.extend(docs)
        return report(docs, **kwargs)

    monkeypatch.setattr(head, "report", recorded)
    doc_impact.analyze(repo, config, "base", "HEAD", head)

    assert "docs/api.md" in read
    assert "docs/library/guide.md" not in read


def test_a_submodule_that_cannot_be_listed_is_a_limitation(repo: Path, tmp_path: Path) -> None:
    _library(repo, tmp_path, "Nothing about the code here.\n")
    _commit(repo)
    (repo / "docs/library").rename(tmp_path / "moved")
    _put(repo, "docs/api.md", DOC + "More.\n")

    config, head = _analysis(repo)
    report = doc_impact.analyze(repo, config, "base", "HEAD", head)

    assert not report.impacts
    assert [limitation["kind"] for limitation in report.limitations] == ["analysis_unavailable"]


def test_git_searches_and_definition_reads_do_not_grow_with_the_mentions(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    old = "".join(f"def old_{i}():\n    return {i}\n\n\n" for i in range(200))
    _put(repo, "backend/svc/many.py", old)
    _commit(repo)
    _put(repo, "backend/svc/many.py", old + "".join(f"def new_{i}():\n    return {i}\n\n\n" for i in range(40)))
    commands: list[str] = []
    reads: list[None] = []
    git_bytes = git_history.git_bytes
    key = doc_impact_facts.Definition.key.fget
    assert key is not None

    def counted_git(*args: Any, **kwargs: Any) -> tuple[int | None, bytes]:
        commands.append(args[1])
        return git_bytes(*args, **kwargs)

    def counted_key(definition: doc_impact_facts.Definition) -> object:
        reads.append(None)
        return key(definition)

    monkeypatch.setattr(git_history, "git_bytes", counted_git)
    monkeypatch.setattr(doc_impact_facts.Definition, "key", property(counted_key))

    def cost(mentions: int) -> tuple[list[str], int]:
        _put(repo, "docs/api.md", DOC + "".join(f"- Call `new_{i}()` after `old_{i}()`.\n" for i in range(mentions)))
        commands.clear()
        reads.clear()
        config, head = _analysis(repo)
        doc_impact.analyze(repo, config, "base", "HEAD", head)
        return sorted(commands), len(reads)

    few, many = cost(5), cost(40)

    assert many[0] == few[0]
    assert many[1] - few[1] < 35 * 20


@pytest.mark.parametrize(
    ("change", "cause"),
    [
        (("rm", "-q", "gen/table.py"), "gen/table.py was deleted"),
        (("mv", "gen/table.py", "gen/rows.py"), "gen/table.py was renamed to gen/rows.py"),
        # Untracked and deleted are one thing to any other checkout.
        (("rm", "-q", "--cached", "gen/table.py"), "gen/table.py was deleted"),
        # Only the path as written: a deeper file of the same name is another file.
        (("rm", "-q", "deep/gen/other.py"), None),
    ],
    ids=["deleted", "renamed", "untracked", "another file"],
)
@pytest.mark.parametrize("alone", [True, False], ids=["the only file", "beside another"])
def test_a_tracked_file_deleted_from_an_ignored_directory_is_listed_and_never_fails(
    repo: Path, change: tuple[str, ...], cause: str | None, *, alone: bool
) -> None:
    _put(repo, ".gitignore", "gen/\n")
    tracked = ["gen/table.py", "deep/gen/other.py", *([] if alone else ["gen/kept.py"])]
    for rel in tracked:
        _put(repo, rel, f"ROWS = {rel!r}\n")
    _put(repo, "docs/gen.md", "# Generated\n\nThe table is in `gen/table.py`, and `gen/other.py` is local.\n")
    _git(repo, "add", "-f", *tracked)
    _commit(repo)
    _git(repo, *change)
    config, head = _analysis(repo)
    report = doc_impact.analyze(repo, config, "base", "HEAD", head)
    found = [(impact.doc, impact.text, impact.cls, impact.cause) for impact in report.impacts]
    assert found == ([] if cause is None else [("docs/gen.md", "gen/table.py", "changed", cause)])
    assert doc_impact.analyze(repo, config, "base", "HEAD", head, broken_only=True).impacts == ()


@pytest.mark.os_dependent
@pytest.mark.parametrize("args", [(), ("--base", "HEAD")], ids=["default", "base"])
def test_an_edit_of_the_file_a_linked_doc_points_at_is_an_edit_of_the_doc(
    repo: Path, run: Run, args: tuple[str, ...]
) -> None:
    _put(repo, "notes/real.md", "Nothing yet.\n")
    (repo / "docs").mkdir(exist_ok=True)
    (repo / "docs/link.md").symlink_to("../notes/real.md")
    _commit(repo)
    _put(repo, "notes/real.md", "See [the guide](gone.md).\n")
    lines = _lines(run(*args)[1])
    assert any(line.startswith("docs/link.md:1: broken: ") for line in lines), lines


@pytest.mark.parametrize(("imported", "reported"), [(True, True), (False, False)], ids=["imported", "named by nothing"])
def test_an_edit_of_an_imported_file_is_an_edit_of_a_doc(
    repo: Path, run: Run, *, imported: bool, reported: bool
) -> None:
    _put(repo, "CLAUDE.md", "@notes/real.md\n" if imported else "Notes are in the notes folder.\n")
    _put(repo, "notes/real.md", "Nothing yet.\n")
    _commit(repo)
    _put(repo, "notes/real.md", "See [the guide](gone.md).\n")
    lines = _lines(run()[1])
    assert any(line.startswith("notes/real.md:1: broken: ") for line in lines) is reported, lines


_STALE = "intro one\ntwo three\nfour five\nSee [x](gone.md) here.\nsix seven\neight nine\n"


def _moved_import(repo: Path) -> None:
    _git(repo, "mv", "notes/a.md", "notes/b.md")
    _put(repo, "CLAUDE.md", "@notes/b.md\n")
    _put(repo, "notes/b.md", _STALE.replace("here.", "right here."))


def _split_import(repo: Path) -> None:
    (repo / "notes/a.md").unlink()
    _put(repo, "CLAUDE.md", "@notes/b.md\n")
    _put(repo, "notes/b.md", "Another file.\nSee [x](gone.md) here.\n")


@pytest.mark.parametrize("change", [_moved_import, _split_import], ids=["renamed", "split"])
def test_a_failure_older_than_the_move_of_an_imported_file_is_not_new(
    repo: Path, run: Run, change: Callable[[Path], None]
) -> None:
    _put(repo, "notes/a.md", _STALE)
    _put(repo, "CLAUDE.md", "@notes/a.md\n")
    _commit(repo)
    change(repo)
    _git(repo, "add", "-A")

    lines = _lines(run()[1])

    assert not any(": broken: " in line for line in lines), lines


@pytest.mark.os_dependent
def test_a_failure_older_than_the_move_of_a_link_target_is_not_new(repo: Path, run: Run) -> None:
    _put(repo, "notes/a.md", _STALE)
    (repo / "docs/link.md").symlink_to("../notes/a.md")
    _commit(repo)
    _git(repo, "mv", "notes/a.md", "notes/b.md")
    (repo / "docs/link.md").unlink()
    (repo / "docs/link.md").symlink_to("../notes/b.md")
    _put(repo, "notes/b.md", _STALE.replace("here.", "right here."))
    _git(repo, "add", "-A")

    lines = _lines(run()[1])

    assert not any(": broken: " in line for line in lines), lines


@pytest.mark.parametrize("importer", ["CLAUDE.md", ".claude/rules/r.md"])
def test_a_failure_older_than_the_move_of_a_file_imported_through_another_is_not_new(
    repo: Path, run: Run, importer: str
) -> None:
    back = "../" * importer.count("/")
    _put(repo, "notes/a.md", _STALE)
    _put(repo, "notes/mid.md", "@a.md\n")
    _put(repo, importer, f"@{back}notes/mid.md\n")
    _commit(repo)
    (repo / "notes/a.md").unlink()
    _put(repo, "notes/mid.md", "@b.md\n")
    _put(repo, "notes/b.md", "Another file.\nSee [x](gone.md) here.\n")
    _git(repo, "add", "-A")

    lines = _lines(run()[1])

    assert not any(": broken: " in line for line in lines), lines


@pytest.mark.os_dependent
def test_a_failure_older_than_the_move_of_an_import_behind_a_linked_folder_is_not_new(repo: Path, run: Run) -> None:
    _put(repo, "shared/a.md", _STALE)
    _put(repo, "shared/mid.md", "@a.md\n")
    (repo / "notes").symlink_to("shared")
    _put(repo, "CLAUDE.md", "@notes/mid.md\n")
    _commit(repo)
    (repo / "shared/a.md").unlink()
    _put(repo, "shared/mid.md", "@b.md\n")
    _put(repo, "shared/b.md", "Another file.\nSee [x](gone.md) here.\n")
    _git(repo, "add", "-A")

    lines = _lines(run()[1])

    assert not any(": broken: " in line for line in lines), lines


def test_a_failing_line_from_a_file_no_doc_read_is_new_in_an_imported_one(repo: Path, run: Run) -> None:
    _put(repo, "notes/a.md", _STALE)
    _commit(repo)
    _split_import(repo)
    _git(repo, "add", "-A")

    lines = _lines(run()[1])

    assert any(line.startswith("notes/b.md:2: broken: ") for line in lines), lines


def test_moving_an_imported_file_breaks_its_relative_link(repo: Path, run: Run) -> None:
    _put(repo, "notes/a.md", "intro one\ntwo three\nfour five\nSee [the guide](sib.md).\n")
    _put(repo, "notes/sib.md", "A guide.\n")
    _put(repo, "CLAUDE.md", "@notes/a.md\n")
    _commit(repo)
    (repo / "other").mkdir()
    _git(repo, "mv", "notes/a.md", "other/a.md")
    _put(repo, "CLAUDE.md", "@other/a.md\n")
    _git(repo, "add", "-A")

    lines = _lines(run()[1])

    assert any(line.startswith("other/a.md:4: broken: ") for line in lines), lines


def test_a_heading_removed_from_an_imported_file_breaks_a_link_to_it(repo: Path, run: Run) -> None:
    _put(repo, "notes/a.md", "# Setup\n\nText.\n")
    _put(repo, "CLAUDE.md", "@notes/a.md\n")
    _put(repo, "docs/api.md", "See [setup](../notes/a.md#setup).\n")
    _commit(repo)
    _put(repo, "notes/a.md", "# Install\n\nText.\n")

    lines = _lines(run()[1])

    assert any(line.startswith("docs/api.md:1: broken: ") for line in lines), lines


def test_a_deleted_file_a_doc_only_names_was_not_read_as_a_doc(repo: Path, run: Run) -> None:
    _put(repo, "AGENTS.md", "Start with README.md.\n")
    _put(repo, "pkg/setup.md", "s\n")
    _put(repo, "pkg/README.md", "P\nSee [setup](setup.md).\n")
    _put(repo, "docs/guide.md", "Guide.\n")
    _commit(repo)
    (repo / "pkg/README.md").unlink()
    _put(repo, "docs/guide.md", "Guide.\n\nSee [setup](setup.md).\n")
    _git(repo, "add", "-A")

    lines = _lines(run()[1])

    assert any(line.startswith("docs/guide.md:3: broken: ") for line in lines), lines


@pytest.mark.os_dependent
def test_a_rule_renamed_under_a_linked_rules_folder_brings_no_old_failure(repo: Path, run: Run) -> None:
    _put(repo, "shared/rules/a.md", _STALE)
    (repo / ".claude").mkdir(exist_ok=True)
    (repo / ".claude/rules").symlink_to("../shared/rules")
    _commit(repo)
    _git(repo, "mv", "shared/rules/a.md", "shared/rules/b.md")
    _put(repo, "shared/rules/b.md", _STALE.replace("here.", "right here."))
    _git(repo, "add", "-A")

    lines = _lines(run()[1])

    assert not any(": broken: " in line for line in lines), lines


@pytest.mark.os_dependent
def test_the_renamed_target_of_a_linked_import_brings_no_old_failure(repo: Path, run: Run) -> None:
    _put(repo, "notes/real.md", _STALE)
    (repo / "notes/a.md").symlink_to("real.md")
    _put(repo, "CLAUDE.md", "@notes/a.md\n")
    _commit(repo)
    _git(repo, "mv", "notes/real.md", "notes/new.md")
    (repo / "notes/a.md").unlink()
    (repo / "notes/a.md").symlink_to("new.md")
    _put(repo, "notes/new.md", _STALE.replace("here.", "right here."))
    _git(repo, "add", "-A")

    lines = _lines(run()[1])

    assert not any(": broken: " in line for line in lines), lines


def test_a_readme_moved_into_the_docs_breaks_the_path_beside_it(repo: Path, run: Run) -> None:
    _put(repo, "web/src/app.py", "A = 1\n")
    _put(repo, "docs/src/k.py", "K = 1\n")
    _put(repo, "web/README.md", "one two\nthree\nfive\nRead `./src/app.py` here.\nsix\nseven\n")
    _commit(repo)
    _git(repo, "mv", "web/README.md", "docs/web.md")
    _put(repo, "docs/web.md", "one two\nthree\nfive\nRead `./src/app.py` now.\nsix\nseven\n")
    _git(repo, "add", "-A")

    lines = _lines(run()[1])

    assert any(line.startswith("docs/web.md:4: broken: ") for line in lines), lines


@pytest.mark.os_dependent
def test_the_replaced_target_of_a_linked_import_brings_no_old_failure(repo: Path, run: Run) -> None:
    _put(repo, "notes/real.md", _STALE)
    (repo / "notes/a.md").symlink_to("real.md")
    _put(repo, "CLAUDE.md", "@notes/a.md\n")
    _commit(repo)
    (repo / "notes/real.md").unlink()
    (repo / "notes/a.md").unlink()
    (repo / "notes/a.md").symlink_to("new.md")
    _put(repo, "notes/new.md", "Another file.\nSee [x](gone.md) here.\n")
    _git(repo, "add", "-A")

    lines = _lines(run()[1])

    assert not any(": broken: " in line for line in lines), lines


@pytest.mark.parametrize(
    ("script", "name", "mention", "listed"),
    [
        (".standards/new_lines.py", "ruff", "ruff", False),
        (".standards/new_lines.py", "ruff", "ruff()", True),
        (".standards/new_lines.py", "bump_version", "bump_version", True),
        ("scripts/new_lines.py", "ruff", "ruff", True),
        ("scripts/new_lines.py", "main", "main", False),
        ("scripts/new_lines.py", "main", "main()", True),
        (".standards/new_lines.py", "publish", "publish` in `.standards/new_lines.py`, and `publish", True),
        ("app/cli.py", "main", "main` in `app/cli.py` as `main", True),
    ],
    ids=[
        "a tool's word",
        "a call of it",
        "a name prose would not use",
        "a script outside a dot directory",
        "the branch",
        "the entry point",
        "the line names the file",
        "main with its file",
    ],
)
@pytest.mark.parametrize("change", ["signature", "renamed"])
def test_a_plain_word_is_not_a_helper_of_a_tooling_script(
    repo: Path, run: Run, script: str, name: str, mention: str, listed: bool, change: str
) -> None:
    _put(repo, script, f"def {name}(files):\n    return files\n")
    _put(repo, "docs/api.md", f"# CI\n\nCI runs `{mention}`.\n")
    _commit(repo)
    changed = f"def {name}(files, old=None):" if change == "signature" else f"def {name}_all(files):"
    _put(repo, script, f"{changed}\n    return files\n")

    _, out, _ = run()

    assert any("docs/api.md:3:" in line for line in _lines(out)) is listed, out


@pytest.mark.parametrize(("edited", "listed"), [("app", True), (".standards", False)])
def test_a_word_a_tooling_script_shares_with_the_app_follows_the_apps_definition(
    repo: Path, run: Run, edited: str, listed: bool
) -> None:
    for folder in ("app", ".standards"):
        _put(repo, f"{folder}/render.py", "def render(a):\n    return a\n")
    _put(repo, "docs/api.md", "# CI\n\nPages are built by `render`.\n")
    _commit(repo)
    _put(repo, f"{edited}/render.py", "def render(a, b=None):\n    return a\n")

    _, out, _ = run()

    assert any("docs/api.md:3:" in line for line in _lines(out)) is listed, out


def test_a_name_moved_from_the_app_into_a_dot_directory_is_still_listed(repo: Path, run: Run) -> None:
    _put(repo, "app/render.py", "def render(a):\n    return a\n")
    _put(repo, "docs/api.md", "# CI\n\nPages are built by `render`.\n")
    _commit(repo)
    (repo / "app/render.py").unlink()
    _put(repo, ".standards/render.py", "def render(a, b):\n    return a\n")
    _git(repo, "add", "-A")

    _, out, _ = run()

    assert any("docs/api.md:3:" in line for line in _lines(out)), out


def test_a_deleted_script_does_not_bring_back_the_rows_for_the_branch(repo: Path, run: Run) -> None:
    for name in ("a", "b"):
        _put(repo, f"scripts/{name}.py", "def main(argv):\n    return argv\n")
    _put(repo, "docs/api.md", "# CI\n\nPush to `main`.\n")
    _commit(repo)
    (repo / "scripts/b.py").unlink()
    _put(repo, "scripts/a.py", "def main(argv, env=None):\n    return argv\n")

    _, out, _ = run()

    assert not any("docs/api.md:3:" in line for line in _lines(out)), out


def test_a_main_that_left_the_file_its_line_names_is_listed(repo: Path, run: Run) -> None:
    _put(repo, "app/cli.py", "def main(argv):\n    return argv\n")
    _put(repo, "app/run.py", "VALUE = 1\n")
    _put(repo, "docs/api.md", "# CLI\n\nThe `main` function in `app/cli.py` starts it.\n")
    _commit(repo)
    _put(repo, "app/cli.py", "VALUE = 2\n")
    _put(repo, "app/run.py", "def main(argv, env=None):\n    return argv\n")

    _, out, _ = run()

    assert any("docs/api.md:3: changed: `main`" in line for line in _lines(out)), out


def test_a_route_moved_into_a_test_is_said_removed_from_the_file_it_left(repo: Path, run: Run) -> None:
    main = "from fastapi import FastAPI\nfrom svc import auth\n\napp = FastAPI()\napp.include_router(auth.router)\n"
    auth = AUTH.replace("APIRouter()", 'APIRouter(prefix="/api/auth")')
    _put(repo, "backend/svc/auth.py", auth)
    _put(repo, "backend/svc/main.py", main)
    _put(repo, "docs/auth.md", "The client calls `POST /api/auth/reset`.\n")
    _commit(repo)
    (repo / "backend/svc/auth.py").unlink()
    _put(repo, "tests/auth.py", auth)
    _put(repo, "backend/svc/main.py", "from fastapi import FastAPI\n\napp = FastAPI()\n")
    _git(repo, "add", "-A")
    _, out, _ = run()
    (line,) = [line for line in _lines(out) if line.startswith("docs/auth.md:1: broken: ")]
    assert "removed from backend/svc/auth.py" in line, out


@pytest.mark.parametrize(
    ("moved_to", "imported", "broken"),
    [
        ("tools/old_setup.py", "", True),
        ("tests/old_setup.py", "", True),
        ("tools/old_setup.py.bak", "", True),
        ("backend/svc/wiring.py", "import svc.wiring\n", False),
    ],
)
def test_wiring_moved_out_of_the_backend_root_counts_as_removed(
    repo: Path, run: Run, moved_to: str, imported: str, broken: bool
) -> None:
    setup = (
        "from svc import auth\nfrom svc.main import app\nfrom vendor_auth import library\n\n"
        'app.include_router(library.router(), prefix="/api/auth")\n'
        'app.include_router(auth.router, prefix="/api/auth")\n'
    )
    main = "from fastapi import FastAPI\n\napp = FastAPI()\n\nimport svc.setup\n"
    for name, text in {"auth": AUTH, "setup": setup, "main": main}.items():
        _put(repo, f"backend/svc/{name}.py", text)
    _put(repo, "docs/auth.md", "The client calls `POST /api/auth/reset`.\n")
    _commit(repo)
    (repo / "backend/svc/setup.py").unlink()
    _put(repo, moved_to, setup)
    _put(repo, "backend/svc/main.py", main.replace("import svc.setup\n", imported))
    _git(repo, "add", "-A")
    _, out, _ = run()
    assert any(line.startswith("docs/auth.md:1: broken: ") for line in _lines(out)) == broken, out


@pytest.mark.parametrize(
    ("line", "listed"), [("`router` lists every route.", 0), ("`router` of `a.py` lists them.", 1)]
)
def test_a_name_many_files_define_is_not_tied_to_the_one_that_changed(
    repo: Path, run: Run, line: str, listed: int
) -> None:
    for name in "abc":
        _put(repo, f"backend/svc/{name}.py", f'router = object("{name}")\n')
    _put(repo, "docs/api.md", DOC + f"\n{line}\n")
    _commit(repo, "routers")
    _put(repo, "backend/svc/a.py", 'router = object("changed")\n')
    _, out, _ = run()
    assert len([row for row in _lines(out) if "`router`" in row]) == listed


def test_a_member_several_files_define_is_listed_where_the_line_names_its_class(repo: Path, run: Run) -> None:
    for name, owner in (("a", "Connector"), ("b", "Other")):
        _put(
            repo, f"backend/svc/{name}.py", f"class {owner}:\n    def healthcheck(self) -> bool:\n        return True\n"
        )
    _put(repo, "docs/api.md", DOC + "\nEvery `Connector` has `healthcheck()`.\n\nCall `healthcheck()` first.\n")
    _commit(repo, "members")
    _put(
        repo,
        "backend/svc/a.py",
        "class Connector:\n    def healthcheck(self, wait: int) -> bool:\n        return True\n",
    )
    _, out, _ = run()
    assert len([row for row in _lines(out) if "`healthcheck()`" in row]) == 1


@pytest.mark.parametrize(
    "other",
    [
        "tests/test_svc.py",
        ".claude/scripts/fake.py",
        "backend/svc/fake.py",
    ],
)
def test_a_fake_or_a_local_of_the_same_name_does_not_make_a_name_common(repo: Path, run: Run, other: str) -> None:
    inner = "def build():\n    def healthcheck():\n        return 1\n    return healthcheck\n"
    fake = "class Fake:\n    def healthcheck(self):\n        return True\n"
    _put(repo, "backend/svc/a.py", "def healthcheck():\n    return True\n")
    _put(repo, other, inner if other == "backend/svc/fake.py" else fake)
    _put(repo, "docs/api.md", DOC + "\nCall `healthcheck()` first.\n")
    _commit(repo, "fakes")
    _put(repo, "backend/svc/a.py", "def healthcheck(wait):\n    return True\n")
    _, out, _ = run()
    assert len([row for row in _lines(out) if "`healthcheck()`" in row]) == 1, out


def test_a_common_name_is_listed_when_every_file_that_defines_it_changed_it(repo: Path, run: Run) -> None:
    for name in "ab":
        _put(repo, f"backend/svc/{name}.py", "def healthcheck():\n    return True\n")
    _put(repo, "docs/api.md", DOC + "\nCall `healthcheck()` first.\n")
    _commit(repo, "both")
    for name in "ab":
        _put(repo, f"backend/svc/{name}.py", "def healthcheck(wait):\n    return True\n")
    _, out, _ = run()
    assert len([row for row in _lines(out) if "`healthcheck()`" in row]) == 1, out


SKILL_DOC = ".claude/skills/use/SKILL.md"
SKILL_TEXT = "---\nname: use\ndescription: Use\n---\n"


@pytest.mark.parametrize("move", [True, False])
def test_a_file_a_skill_named_is_broken_by_the_change_that_takes_it_away(repo: Path, run: Run, move: bool) -> None:
    _put(repo, SKILL_DOC, SKILL_TEXT + "- `svc/util.py` holds the helper (under `backend/`)\n")
    _commit(repo, "skill")
    if move:
        _git(repo, "mv", "backend/svc/util.py", "backend/svc/helpers.py")
    else:
        _git(repo, "rm", "-q", "backend/svc/util.py")
    code, out, _ = run("--fail-on-broken")
    said = "renamed to backend/svc/helpers.py" if move else "deleted"
    assert [row.split(". Fix:")[0] for row in _lines(out) if row.startswith(SKILL_DOC)] == [
        f"{SKILL_DOC}:5: broken: `svc/util.py` (backend/svc/util.py was {said})"
    ]
    assert code == 1


@pytest.mark.parametrize(
    ("before", "after"),
    [
        ("Nothing yet.\n", "- `backend/svc/util.py` was here\n"),
        ("- `docs/adr/` holds the decisions\n", "- `docs/adr/` holds the decisions\n"),
        ("- `util.py` is a helper\n", "- `util.py` is a helper\n"),
        ("- `scripts/test.sh` runs the tests\n", "- `scripts/test.sh` runs the tests\n"),
    ],
)
def test_a_skill_line_that_named_no_file_taken_away_says_nothing(repo: Path, run: Run, before: str, after: str) -> None:
    _put(repo, "docs/adr/0001.md", "# One\n")
    _put(repo, SKILL_DOC, SKILL_TEXT + before)
    _commit(repo, "skill")
    _git(repo, "rm", "-q", "-r", "docs/adr", "backend/svc/util.py")
    _put(repo, SKILL_DOC, SKILL_TEXT + after)
    _, out, _ = run()
    assert [row for row in _lines(out) if row.startswith(SKILL_DOC)] == []


@pytest.mark.parametrize(
    ("file", "written", "listed"),
    [
        (".github/lsp.json", ".github/lsp.json", 0),
        (".claude/skills/other/plugin.json", ".claude/skills/other/plugin.json", 0),
        (".claude/skills/use/scripts/run.py", ".claude/skills/use/scripts/run.py", 1),
    ],
)
def test_a_tools_own_place_named_by_a_skill_is_not_this_projects(
    repo: Path, run: Run, file: str, written: str, listed: int
) -> None:
    _put(repo, file, "{}\n")
    _put(repo, SKILL_DOC, SKILL_TEXT + f"Another tool reads `{written}`.\n")
    _commit(repo, "skill")
    _git(repo, "rm", "-q", file)
    _, out, _ = run()
    assert len([row for row in _lines(out) if row.startswith(f"{SKILL_DOC}:5: broken:")]) == listed, out


def test_a_file_a_change_untracks_and_ignores_is_not_broken_for_a_skill(repo: Path, run: Run) -> None:
    _put(repo, "scripts/local.sh", "true\n")
    _put(repo, SKILL_DOC, SKILL_TEXT + "Put your settings in `scripts/local.sh`.\n")
    _commit(repo, "skill")
    _git(repo, "rm", "-q", "--cached", "scripts/local.sh")
    _put(repo, ".gitignore", "scripts/local.sh\n")
    (repo / "scripts/local.sh").unlink()
    _git(repo, "add", ".gitignore")
    _, out, _ = run()
    assert [row for row in _lines(out) if row.startswith(f"{SKILL_DOC}:5: broken:")] == [], out


def test_a_folder_whose_files_all_moved_together_is_renamed_not_deleted(repo: Path, run: Run) -> None:
    _put(repo, "docs/specs/a.json", '{"a": 1}\n')
    _put(repo, "docs/specs/b.json", '{"b": 2}\n')
    _put(repo, "docs/api.md", DOC + "\nSee [specs](specs/).\n")
    _commit(repo, "specs")
    _git(repo, "mv", "docs/specs", "specs")
    _, out, _ = run()
    (line,) = [line for line in _lines(out) if "specs" in line]
    assert "(docs/specs was renamed to specs). Fix: renamed to ../specs/; point the mention at ../specs/" in line


def test_a_folder_whose_only_file_differs_is_not_called_renamed(repo: Path, run: Run) -> None:
    text = "".join(f"line {n}\n" for n in range(20))
    _put(repo, "old/package.json", text)
    _put(repo, "docs/api.md", DOC + "\nSee [old](../old/).\n")
    _commit(repo, "old")
    _git(repo, "mv", "old", "new")
    _put(repo, "new/package.json", text.replace("line 3", "other"))
    _git(repo, "add", "-A")
    _, out, _ = run()
    (line,) = [line for line in _lines(out) if "old/" in line]
    assert "(old was deleted)" in line


LISTED = """
```text
backend/    the API
specs/      shared fixtures
```

```
.
├── backend/
│   └── svc/
│       ├── util.py   # helper
│       └── models.py
└── specs/
```

```mermaid
flowchart LR
  A["svc/util.py<br/>(helper)"] --> B(backend/svc/models.py)
```
"""


def _listed_repo(repo: Path) -> None:
    _put(repo, "specs/a.json", "{}\n")
    _put(repo, "docs/layout.md", "# Layout\n" + LISTED)
    _commit(repo, "layout")


def test_a_listing_and_a_diagram_label_are_broken_by_the_move_that_takes_their_path(repo: Path, run: Run) -> None:
    _listed_repo(repo)
    _git(repo, "mv", "backend/svc/util.py", "backend/svc/helpers.py")
    _git(repo, "mv", "specs", "contracts")
    code, out, _ = run("--fail-on-broken")
    lines = [line.split(". Fix:")[0] for line in _lines(out) if line.startswith("docs/layout.md")]
    renamed = "(backend/svc/util.py was renamed to backend/svc/helpers.py)"
    assert lines == [
        "docs/layout.md:5: broken: `specs/` (specs was renamed to contracts)",
        f"docs/layout.md:12: broken: `util.py` {renamed}",
        "docs/layout.md:14: broken: `specs/` (specs was renamed to contracts)",
        f"docs/layout.md:19: broken: `svc/util.py` {renamed}",
    ]
    assert code == 1


def test_a_listing_of_another_tree_and_a_line_written_after_the_move_say_nothing(repo: Path, run: Run) -> None:
    _put(repo, "docs/layout.md", "```\nmy-app/\n├── specs/\n└── app.py\n```\n")
    _listed_repo(repo)
    _put(repo, "docs/layout.md", "```\nmy-app/\n├── specs/\n└── app.py\n```\n")
    _commit(repo, "other tree")
    _git(repo, "rm", "-q", "-r", "specs")
    _put(repo, "docs/new.md", "```mermaid\nflowchart LR\n  A[specs/a.json]\n```\n")
    _, out, _ = run()
    assert [line for line in _lines(out) if line.startswith("docs/layout.md")] == []
    assert [line for line in _lines(out) if "`specs/a.json`" in line] == []


def test_a_listed_folder_left_empty_by_the_move_of_all_it_held_is_broken(repo: Path, run: Run) -> None:
    _put(repo, "docs2/contracts/a.json", "{}\n")
    _put(repo, "docs/layout.md", "```\nbackend/    the API\ndocs2/      fixtures\n```\n")
    _commit(repo, "layout")
    _git(repo, "mv", "docs2/contracts", "contracts")
    _, out, _ = run()
    (line,) = [line for line in _lines(out) if line.startswith("docs/layout.md")]
    assert line.startswith("docs/layout.md:3: broken: `docs2/` (docs2 holds no file now)")


def test_a_straggler_does_not_say_where_its_folder_went(repo: Path, run: Run) -> None:
    for name in "abz":
        _put(repo, f"docs2/specs/{name}.json", f"{name}\n")
    _put(repo, "docs/api.md", DOC + "\nSee [specs](../docs2/specs/).\n")
    _commit(repo, "specs")
    _put(repo, "contracts/.keep", "")
    _git(repo, "mv", "docs2/specs/a.json", "contracts/a.json")
    _git(repo, "mv", "docs2/specs/b.json", "contracts/b.json")
    _commit(repo, "most")
    _put(repo, "archive/.keep", "")
    _git(repo, "mv", "docs2/specs/z.json", "archive/z.json")
    _, out, _ = run()
    (line,) = [line for line in _lines(out) if "specs/" in line]
    assert "(docs2/specs was deleted)" in line


def test_a_moved_folder_with_an_edited_file_is_only_possibly_renamed(repo: Path, run: Run) -> None:
    _put(repo, "docs2/specs/a.json", "a\n")
    _put(repo, "docs2/specs/b.json", "".join(f"line {n}\n" for n in range(20)))
    _put(repo, "docs/api.md", DOC + "\nSee [specs](../docs2/specs/).\n")
    _commit(repo, "specs")
    _git(repo, "mv", "docs2/specs", "specs")
    _put(repo, "specs/b.json", "".join(f"line {n}\n" for n in range(20)) + "more\n")
    _git(repo, "add", "-A")
    _, out, _ = run()
    (line,) = [line for line in _lines(out) if "specs/" in line]
    assert "Fix: possibly renamed to ../specs/; check" in line


@pytest.mark.parametrize(
    ("moved_to", "listed"), [("backend/svc/helpers.py", 1), ("backend/svc/util/__init__.py", 0), ("lib/svc/util.py", 0)]
)
def test_an_import_in_a_python_block_is_broken_by_the_move_of_its_module(
    repo: Path, run: Run, moved_to: str, listed: int
) -> None:
    _put(
        repo,
        "docs/use.md",
        "# Use\n\n```python\nfrom svc.util import slug\nimport os.path\nimport requests.util\n```\n",
    )
    _commit(repo, "use")
    (repo / moved_to).parent.mkdir(parents=True, exist_ok=True)
    _git(repo, "mv", "backend/svc/util.py", moved_to)
    _, out, _ = run()
    assert len([row for row in _lines(out) if row.startswith("docs/use.md:4: broken: `svc.util`")]) == listed, out


@pytest.mark.parametrize(
    ("doc", "block", "lines"),
    [
        # From the repository root, the doc's folder, and the folder a first line names.
        ("docs/l.md", "backend/svc/util.py\nbackend/svc/models.py", [2]),
        ("backend/CLAUDE.md", "svc/util.py\nsvc/models.py", [2]),
        ("docs/l.md", "backend/\n└── svc/\n    ├── util.py\n    └── models.py", [4]),
        ("docs/l.md", "backend/svc/\n├── util.py\n└── models.py", [3]),
        ("backend/CLAUDE.md", "svc/\n├── util.py\n└── models.py", [3]),
        # One entry of the repository's, or less than half, is another project's tree.
        ("docs/l.md", "backend/svc/\n├── util.py\n└── a.py", []),
        ("docs/l.md", "backend/svc/\n├── util.py\n├── models.py\n├── a.py\n├── b.py\n└── c.py", []),
        ("docs/l.md", "my-app/\n├── util.py\n└── models.py", []),
    ],
)
def test_where_a_listing_is_read_from(repo: Path, run: Run, doc: str, block: str, lines: list[int]) -> None:
    _put(repo, doc, f"```\n{block}\n```\n")
    _commit(repo, "listing")
    _git(repo, "rm", "-q", "backend/svc/util.py")
    _, out, _ = run()
    found = [int(line.split(":")[1]) for line in _lines(out) if line.startswith(f"{doc}:")]
    assert found == lines


_PAIR = "```\nbackend/svc/util.py\nbackend/svc/models.py\n```\n\n```python\nfrom svc.util import util\n```\n"


def _imports(module: str) -> str:
    return f"```python\nfrom {module} import x\n```\n"


_UTIL_GONE = "git rm -q backend/svc/util.py"


@pytest.mark.parametrize(
    ("files", "setup", "change"),
    [
        # The entry still exists from another starting folder.
        (
            {
                **{f"{at}{name}": f"{at}{name}\n" for at in ("", "docs/web/") for name in ("src/a.py", "tests/t.py")},
                "docs/web/README.md": "```\nsrc/\ntests/\n```\n",
            },
            "",
            "git mv tests e2e",
        ),
        (
            {"svc/a": "a\n", "specs/b": "b\n", "README.md": "```\nsvc/\nspecs/\n```\n"},
            "",
            "git mv svc elsewhere",
        ),
        # The path still stands in the package the doc is about, wherever in the repository the doc sits.
        (
            {
                ".stack-intel/config.toml": CONFIG.replace('"docs/**/*.md"', '"docs/**/*.md", "packages/**/*.md"'),
                **{
                    f"{at}{name}": f"{at}{name}\n"
                    for at in ("", "packages/web/")
                    for name in ("src/a.py", "tests/t.py", "pyproject.toml")
                },
                "packages/web/docs/layout.md": "```\nsrc/\ntests/\npyproject.toml\n```\n",
            },
            "",
            "git mv tests e2e",
        ),
        (
            {
                "src/index.ts": "a\n",
                "services/api/src/index.ts": "b\n",
                "docs/arch.md": "```mermaid\nflowchart LR\n  A[src/index.ts]\n```\n",
            },
            "",
            "git mv src/index.ts src/main.ts",
        ),
        (
            {
                "src/index.ts": "a\n",
                "src/db.ts": "d\n",
                "services/api/src/index.ts": "b\n",
                "docs/layout.md": "```\nsrc/index.ts\nsrc/db.ts\n```\n",
            },
            "",
            "git mv src/index.ts src/main.ts",
        ),
        # A tree drawn under a first line that is no folder of this repository.
        *(
            (
                {
                    "skills/a": "a\n",
                    "agents/b": "b\n",
                    "README.md": f"```\n{first}\n├── skills/\n└── agents/\n```\n",
                },
                "",
                "git mv agents workers",
            )
            for first in ("~/.claude/", "/app", "<output>/", "$ tree")
        ),
        # The change took nothing from the path: a folder of links, a sparse checkout, a tracked link left in it.
        (
            {
                "shared/foo/SKILL.md": "x\n",
                "tools/x.sh": "x\n",
                "old.txt": "o\n",
                "README.md": "old.txt\n\n```\nskills/\ntools/\n```\n",
            },
            "mkdir skills && ln -s ../shared/foo skills/foo",
            "git rm -q old.txt",
        ),
        (
            {
                "a/x": "x\n",
                "b/y": "y\n",
                "c/z": "z\n",
                "a/old.txt": "o\n",
                "README.md": "old.txt\n\n```\na/\nb/\nc/\n```\n",
            },
            "",
            "git sparse-checkout set a backend docs .stack-intel && git rm -q a/old.txt",
        ),
        (
            {"specs/a.json": "{}\n", "README.md": "```\nbackend/\nspecs/\n```\n"},
            "ln -s ../backend specs/link",
            "git rm -q specs/a.json",
        ),
        # Git ignores the path now: a build output that is no longer committed.
        (
            {"dist/b.js": "b\n", "README.md": "```\nbackend/    the code\ndist/       the build output\n```\n"},
            "",
            "git rm -rq dist && echo dist/ > .gitignore && git add .gitignore",
        ),
        (
            {"out/b.js": "b\n", "README.md": "```\nbackend/svc/util.py\nout/b.js\n```\n"},
            "",
            "git rm -q out/b.js && echo b.js > .gitignore && git add .gitignore",
        ),
        # A column of a table is no folder.
        (
            {
                "api/a": "a\n",
                "worker/b": "b\n",
                "web/c": "c\n",
                "README.md": "```\napi     8000\nweb     3000\nworker  5555\n```\n",
            },
            "",
            "git mv worker jobs",
        ),
        # The rules a path mention of the doc would be under.
        ({"docs/plans/move.md": _PAIR}, "", _UTIL_GONE),
        ({"docs/layout.md": f"## History\n\n{_PAIR}"}, "", _UTIL_GONE),
        ({"docs/CHANGELOG.md": f"# Changelog\n\n## 1.0.0 - 2024-01-01\n\n{_PAIR}"}, "", _UTIL_GONE),
        (
            {
                ".stack-intel/config.toml": CONFIG
                + '[[docs.rules]]\npaths = ["docs/old/**"]\nchecks = []\nreason = "x"\n',
                "docs/old/layout.md": _PAIR,
            },
            "",
            _UTIL_GONE,
        ),
        (
            {
                ".stack-intel/config.toml": CONFIG
                + "".join(
                    f'[[docs.ignore]]\nfile = "docs/layout.md"\nkind = "path"\ntext = "{text}"\nreason = "x"\n'
                    for text in ("backend/svc/util.py", "svc.util")
                ),
                "docs/layout.md": _PAIR,
            },
            "",
            _UTIL_GONE,
        ),
        (
            {
                ".claude/skills/demo/SKILL.md": "---\nname: demo\n---\n\n```\nbackend/svc/\n├── util.py\n└── models.py\n```\n"
            },
            "",
            _UTIL_GONE,
        ),
        # The module still imports, or may.
        (
            {"app/core/__init__.py": "", "app/core/pol.py": "p = 1\n", "README.md": _imports("app.core")},
            "",
            "git rm -q app/core/__init__.py",
        ),
        (
            {"app/_version.py": "v = 1\n", "README.md": _imports("app._version")},
            "",
            "git rm -q --cached app/_version.py && echo _version.py > .gitignore && git add .gitignore",
        ),
        (
            {"app/api_pb2.py": "v = 1\n", "README.md": _imports("app.api_pb2")},
            "",
            "git rm -q app/api_pb2.py && echo '*_pb2.py' > .gitignore && git add .gitignore",
        ),
        ({"app/fast.py": "f = 1\n", "README.md": _imports("app.fast")}, "", "git mv app/fast.py app/fast.pyx"),
        (
            {"app/_vendor/requests/utils.py": "u = 1\n", "README.md": _imports("requests.utils")},
            "",
            "git rm -rq app/_vendor",
        ),
    ],
    ids=[
        "in-the-doc-folder",
        "under-a-path-root",
        "above-the-doc",
        "a-label-of-another-package",
        "a-whole-path-of-another-package",
        "under-home",
        "under-an-absolute-folder",
        "under-a-placeholder",
        "under-a-command",
        "a-folder-of-links",
        "a-sparse-checkout",
        "a-link-left-in-the-folder",
        "an-ignored-folder",
        "an-ignored-file",
        "a-column-table",
        "a-record-doc",
        "a-history-section",
        "a-changelog",
        "checks-off",
        "an-ignore-entry",
        "a-skill",
        "a-namespace-package",
        "an-ignored-module",
        "a-generated-module",
        "a-compiled-module",
        "a-vendored-copy",
    ],
)
def test_a_drawn_line_says_nothing(repo: Path, run: Run, files: dict[str, str], setup: str, change: str) -> None:
    for name, text in files.items():
        _put(repo, name, text)
    subprocess.run(["sh", "-c", setup], cwd=repo, check=True)
    _commit(repo, "layout")
    subprocess.run(["sh", "-c", change], cwd=repo, check=True)
    _, out, _ = run()
    docs = tuple(f"{name}:" for name in files if name.endswith(".md"))
    assert [line for line in _lines(out) if line.startswith(docs)] == []


@pytest.mark.parametrize(
    ("block", "old", "new", "fix"),
    [
        ("a/\n├── x.py\n└── y.py", "a/x.py", "a/z.py", "renamed to z.py; point the mention at z.py"),
        ("a/\n├── x.py\n└── y.py", "a/x.py", "b/x.py", "renamed to b/x.py; move the entry there"),
        ("a/\n├── sub/\n└── y.py", "a/sub", "a/other", "renamed to other/; point the mention at other/"),
        ("a/x.py\na/y.py", "a/x.py", "b/z.py", "renamed to b/z.py; point the mention at b/z.py"),
        ("a/sub/\na/y.py", "a/sub", "b/sub", "renamed to b/sub/; point the mention at b/sub/"),
        ("a/x.py  one\na/y.py  two", "a/x.py", "a/z.py", "renamed to a/z.py; point the mention at a/z.py"),
    ],
    ids=["tree-same-folder", "tree-other-folder", "tree-folder", "whole-path", "whole-folder", "columns"],
)
def test_the_fix_of_a_listed_entry(repo: Path, run: Run, block: str, old: str, new: str, fix: str) -> None:
    for name in ("a/x.py", "a/y.py", "a/sub/s.py"):
        _put(repo, name, f"{name}\n")
    _put(repo, "docs/layout.md", f"```\n{block}\n```\n")
    _commit(repo, "layout")
    (repo / new).parent.mkdir(parents=True, exist_ok=True)
    _git(repo, "mv", old, new)
    _, out, _ = run()
    (line,) = [line for line in _lines(out) if line.startswith("docs/layout.md:")]
    assert line.partition(". Fix: ")[2] == fix


@pytest.mark.parametrize(
    ("module", "old", "new", "fix"),
    [
        ("app.fast", "app/fast.py", "app/quick.py", "renamed to app.quick; point the mention at app.quick"),
        (
            "svc.util",
            "backend/svc/util.py",
            "backend/svc/text.py",
            "renamed to svc.text; point the mention at svc.text",
        ),
        ("app.core.pol", "app/core", "app/kernel", "renamed to app.kernel.pol; point the mention at app.kernel.pol"),
        ("app.fast", "app/fast.py", "src/app/quick.py", ""),
        ("app.fast", "app/fast.py", "app/quick-run.py", ""),
    ],
    ids=["beside", "under-the-backend", "a-package-leaving-its-bytecode", "another-import-root", "no-module-name"],
)
def test_an_import_of_a_moved_module_is_broken(repo: Path, run: Run, module: str, old: str, new: str, fix: str) -> None:
    for name in ("app/fast.py", "app/core/__init__.py", "app/core/pol.py"):
        _put(repo, name, f"# {name}\n")
    _put(repo, "docs/use.md", _imports(module))
    _put(repo, ".gitignore", "__pycache__/\n")
    _commit(repo, "use")
    _put(repo, "app/core/__pycache__/pol.pyc", "x")
    (repo / new).parent.mkdir(parents=True, exist_ok=True)
    _git(repo, "mv", old, new)
    if old == "app/core":
        _put(repo, "app/core/__pycache__/pol.pyc", "x")
    _, out, _ = run()
    (line,) = [line for line in _lines(out) if line.startswith("docs/use.md:2: broken: ")]
    assert line.partition(". Fix: ")[2] == fix


@pytest.mark.parametrize(
    ("entries", "found"),
    [("notes.txt\nsetup.cfg", 0), ("backend/svc/util.py\nbackend/svc/models.py", 1)],
    ids=["no-entry-can-match", "an-entry-matches"],
)
def test_listings_add_git_processes_by_the_run_not_by_the_doc(
    repo: Path, run: Run, monkeypatch: pytest.MonkeyPatch, entries: str, found: int
) -> None:
    calls: list[tuple[str, ...]] = []
    real = git_history.git_bytes

    def counted(root: Path, *args: str, **kwargs: Any) -> tuple[int | None, bytes]:
        calls.append(args)
        return real(root, *args, **kwargs)

    monkeypatch.setattr(git_history, "git_bytes", counted)

    def added(docs: int) -> int:
        """The git processes the listings of ``docs`` docs add to a run over the same docs without them."""
        counts = []
        for block in ("", f"```\n{entries}\n```\n"):
            for at in range(docs):
                _put(repo, f"docs/p{at}/README.md", f"Calls `backend/svc/util.py`.\n\n{block}")
                _put(repo, f"docs/p{at}/notes.txt", "n\n")
                _put(repo, f"docs/p{at}/setup.cfg", "s\n")
            _put(repo, "backend/svc/util.py", "def util():\n    return 1\n")
            _commit(repo, f"{docs} {len(block)}")
            (repo / "backend/svc/util.py").unlink()
            calls.clear()
            _, out, _ = run()
            listed = sum("docs/p0/README.md:4: broken" in line for line in _lines(out))
            assert listed == (found if block else 0)
            counts.append(len(calls))
            _git(repo, "checkout", "-q", "--", "backend/svc/util.py")
        return counts[1] - counts[0]

    few, many = added(2), added(6)
    assert few == many
    assert found or few == 0


@pytest.mark.parametrize(
    ("block", "folder", "found"),
    [
        ("```mermaid\nflowchart LR\n  A[app/main.py]\n```\n", "app", "app/main.py"),
        ("```mermaid\nflowchart LR\n  A[specs/]\n```\n", "specs", "specs/"),
        ("```\napp/main.py\napp/db.py\n```\n", "app", "app/main.py"),
    ],
    ids=["a-label", "a-folder-label", "a-whole-path"],
)
def test_a_path_moved_below_another_folder_is_broken(repo: Path, run: Run, block: str, folder: str, found: str) -> None:
    # No backend table: `backend/` is no path root, which `app/main.py` would still be read from.
    _put(repo, ".stack-intel/config.toml", '[docs]\nscope = ["docs/**/*.md"]\n')
    for name in ("app/main.py", "app/db.py", "specs/a.json"):
        _put(repo, name, f"{name}\n")
    _put(repo, "docs/layout.md", block)
    _commit(repo, "layout")
    _git(repo, "mv", folder, f"backend/{folder}")
    _, out, _ = run()
    assert any(f"broken: `{found}`" in line for line in _lines(out) if line.startswith("docs/layout.md:")), out
