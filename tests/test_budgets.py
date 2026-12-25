"""What a run may compute, counted on a generated checkout of about 1,600
files: a warm check runs no extractor and builds no backend model, an edit
costs its own file, and a scoped check reads only what its docs name.

Counts gate every run. The wall-clock limits (D9) depend on the machine, so
they run only when asked for: ``pytest -m budget``.
"""

from __future__ import annotations

import os
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from fact_cache_repo import BACKEND_LAYOUT, FILES, Checkout, Counts, git, make_checkout
from fixture_repo import hermetic_git
from test_agent_card import SHAPES

from stack_intel import agent_card, code_paths
from stack_intel.analysis_runtime import AnalysisRuntime
from stack_intel.config import parse_config
from stack_intel.launcher import Launcher
from stack_intel.problems import Problem

pytestmark = pytest.mark.usefixtures("ctime_follows_mtime")

MODULES = 900
FRONTEND_FILES = 600
DOCS = 100

# Blocks per file for the wall-clock run: files of an ordinary size (about 190
# and 70 lines), since the store's share of a cold run means something only
# when parsing a file costs what it costs in a real checkout.
ORDINARY = 12

MODULE_HEAD = "from dataclasses import dataclass\n"
MODULE_BLOCK = """

@dataclass
class Record{i}{part}:
    name: str
    size: int = {i}

    def label(self) -> str:
        if self.size > {i}:
            return f"{{self.name}}-{{self.size}}"
        return self.name.strip().lower()


def load_record_{i}{part}(name: str) -> Record{i}{part}:
    return Record{i}{part}(name)
"""

FRONTEND_BLOCK = """\
export interface Row{i}{part} {{ id: number; label: string }}

export function formatRow{i}{part}(row: Row{i}{part}): string {{
  return `${{row.id}}: ${{row.label}}`;
}}
"""


def parts(blocks: int) -> list[str]:
    return ["", *(f"_{n}" for n in range(1, blocks))]


def module(i: int, blocks: int = 1) -> str:
    return MODULE_HEAD + "".join(MODULE_BLOCK.format(i=i, part=part) for part in parts(blocks))


def frontend_file(i: int, blocks: int = 1) -> str:
    return "\n".join(FRONTEND_BLOCK.format(i=i, part=part) for part in parts(blocks))


DOC = """\
# Page {i}

`Record{i}` is loaded by `load_record_{i}` in `backend/service_backend/records/record_{i}.py`.
The table shows it through `formatRow{i}`. See [the next page](page_{next}.md).
"""


def generated_files(blocks: int = 1) -> dict[str, str]:
    files = dict(FILES)
    files["backend/service_backend/records/__init__.py"] = ""
    for i in range(MODULES):
        files[f"backend/service_backend/records/record_{i}.py"] = module(i, blocks)
    for i in range(FRONTEND_FILES):
        files[f"frontend/src/rows/row_{i}.ts"] = frontend_file(i, blocks)
    for i in range(DOCS):
        files[f"docs/pages/page_{i}.md"] = DOC.format(i=i, next=(i + 1) % DOCS)
    files["docs/README.md"] = FILES["docs/README.md"] + "- [Pages](pages/page_0.md)\n"
    return files


@pytest.fixture
def checkout(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Checkout:
    hermetic_git(monkeypatch, tmp_path / "home")
    return make_checkout(tmp_path / "repo", monkeypatch, generated_files())


def computed(counts: Counts) -> tuple[int, int, int, int, int]:
    return (counts.code_words, counts.doc_facts, counts.python_indexes, counts.backend_models, counts.di_builds)


def test_a_warm_check_computes_nothing_and_an_edit_costs_its_own_file(checkout: Checkout) -> None:
    cold = checkout.counted(checkout.check)
    assert cold.python_indexes >= MODULES
    assert cold.doc_facts >= DOCS
    # A Python file's words come from the parse that indexed it: only the other files are read for words.
    assert FRONTEND_FILES <= cold.code_words < FRONTEND_FILES + 20
    assert (cold.backend_models, cold.di_builds) == (1, 1)

    warm = checkout.counted(checkout.check)
    assert computed(warm) == (0, 0, 0, 0, 0)
    assert warm.typed_rows == 0

    checkout.write("backend/service_backend/records/record_7.py", module(7) + "\nEXTRA = 1\n")
    assert computed(checkout.counted(checkout.check)) == (0, 0, 1, 1, 1)

    checkout.write("docs/pages/page_3.md", DOC.format(i=3, next=4) + "\nMore.\n")
    assert computed(checkout.counted(checkout.check)) == (0, 1, 0, 0, 0)

    checkout.write("frontend/src/rows/row_5.ts", frontend_file(5) + "export const more = 1;\n")
    assert computed(checkout.counted(checkout.check)) == (1, 0, 0, 0, 0)

    assert computed(checkout.counted(checkout.check)) == (0, 0, 0, 0, 0)


def test_a_warm_scoped_check_reads_every_files_symbols_and_words_plainly(checkout: Checkout) -> None:
    """A doc that names symbols needs every code file's symbols and words: a warm run reads them
    from the store without decoding a row into dataclasses, and an edit derives its own file only.
    """
    doc = "docs/pages/page_3.md"
    checkout.check()
    warm = checkout.counted(lambda: checkout.check(doc))
    assert (warm.python_indexes, warm.code_words, warm.typed_rows) == (0, 0, 0)
    checkout.write("backend/service_backend/records/record_7.py", module(7) + "\nEXTRA = 1\n")
    edited = checkout.counted(lambda: checkout.check(doc))
    assert (edited.python_indexes, edited.code_words, edited.typed_rows) == (1, 0, 0)
    checkout.write("frontend/src/rows/row_5.ts", frontend_file(5) + "export const more = 1;\n")
    edited = checkout.counted(lambda: checkout.check(doc))
    assert (edited.python_indexes, edited.code_words, edited.typed_rows) == (0, 1, 0)
    assert checkout.counted(lambda: checkout.check(doc)).extractors == 0


def test_a_scoped_check_of_a_doc_without_route_references_builds_no_route_model(checkout: Checkout) -> None:
    cold = checkout.counted(lambda: checkout.check("docs/notes.md", store=False))
    assert (cold.backend_models, cold.di_builds) == (0, 0)
    # The doc itself and the docs it links to, not every doc in scope.
    assert cold.doc_facts <= 3
    with_routes = checkout.counted(lambda: checkout.check("docs/a.md", store=False))
    assert (with_routes.backend_models, with_routes.di_builds) == (1, 1)


def test_a_warm_symbol_lookup_parses_nothing(checkout: Checkout) -> None:
    def lookup(runtime: AnalysisRuntime) -> list[str]:
        result = runtime.resolve_symbol("load_record_41", side="backend", kind=None, file_hint=None)
        return [candidate.file for candidate in result.candidates]

    with checkout.process() as runtime:
        cold = checkout.counted(lambda: lookup(runtime))
        assert cold.python_indexes >= MODULES
        assert lookup(runtime) == ["backend/service_backend/records/record_41.py"]
        assert checkout.counted(lambda: lookup(runtime)).python_indexes == 0
    with checkout.process() as runtime:
        found: list[list[str]] = []
        warm = checkout.counted(lambda: found.append(lookup(runtime)))
        assert warm.python_indexes == 0
        assert found == [["backend/service_backend/records/record_41.py"]]


def seconds(run: Callable[[], object]) -> float:
    start = time.perf_counter()
    run()
    return time.perf_counter() - start


@pytest.mark.budget
def test_wall_clock_budgets(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    hermetic_git(monkeypatch, tmp_path / "home")
    # Without a frontend, so that the report lacks nothing and a server keeps it.
    checkout = make_checkout(tmp_path / "repo", monkeypatch, generated_files(ORDINARY), layout=BACKEND_LAYOUT)
    git(checkout.root, "commit", "-q", "-m", "all")
    checkout.uncached()
    uncached = seconds(checkout.uncached)
    cold = seconds(checkout.check)
    warm = min(seconds(checkout.check) for _ in range(3))
    scoped = min(seconds(lambda: checkout.check("AGENTS.md")) for _ in range(3))
    with checkout.process() as runtime:
        runtime.resolve_symbol("load_record_41", side="backend", kind=None, file_hint=None)
        lookup = min(
            seconds(lambda: runtime.resolve_symbol("load_record_41", side="backend", kind=None, file_hint=None))
            for _ in range(3)
        )
        runtime.get_doc_report()
        kept = min(seconds(runtime.get_doc_report) for _ in range(3))
    print(
        f"\ncold {cold:.2f}s, uncached {uncached:.2f}s, warm {warm:.2f}s, scoped {scoped:.2f}s, "
        f"symbol lookup {lookup * 1000:.0f}ms, kept report {kept * 1000:.0f}ms"
    )
    # D9's 10% is for the audit repositories; a generated file is smaller than theirs, so a row's fixed cost weighs
    # more.
    assert cold <= uncached * 1.20
    assert warm <= 2.5
    assert lookup <= 0.05
    assert kept <= 0.1
    assert scoped <= 0.6


def test_a_walk_enters_only_directories_that_hold_a_visible_source(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "repo"
    for rel in ("backend/app/main.py", "backend/app/api/items.py", "backend/data/a/b/c/blob.py", "backend/notes/x.md"):
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_text("X = 1\n", encoding="utf-8")
    for i in range(50):
        (root / "backend" / "data" / f"shard-{i}" / "deep").mkdir(parents=True)
    visible = frozenset({"backend/app/main.py", "backend/app/api/items.py", "backend/notes/x.md"})
    entered: list[str] = []
    real = os.scandir

    def scandir(path: str) -> Any:
        entered.append(Path(path).relative_to(root).as_posix())
        return real(path)

    monkeypatch.setattr(os, "scandir", scandir)
    problems: list[Problem] = []
    found = code_paths.iter_source_files(root / "backend", code_paths.PY_SUFFIXES, root, problems, visible=visible)
    assert [file.rel for file in found] == ["backend/app/api/items.py", "backend/app/main.py"]
    assert sorted(entered) == ["backend", "backend/app", "backend/app/api"]
    assert problems == []
    entered.clear()
    everything = code_paths.iter_source_files(root / "backend", code_paths.PY_SUFFIXES, root, problems)
    assert len(everything) == 3
    assert len(entered) > 100


# The launchers init writes (with `-p 3.15`, 40 characters), and the release spellings earlier releases wrote,
# which stay until init runs again and, read as init's, get the unlocked fallback too (46 characters with
# `-p 3.15`, the longest).
INIT_LAUNCHERS = {
    **{f"latest-{python}": Launcher(python).text for python in ("3.14", "3.15")},
    **{
        f"{version}-{python}": f"uvx -p {python} 'stack-intel[locked]@{version}'"
        for version in ("0.3.0", "0.3.0rc6", "0.10.0rc10", "0.3.0.post1", "10.10.10rc10")
        for python in ("3.14", "3.15")
    },
}


@pytest.mark.parametrize("registries", [True, False])
@pytest.mark.parametrize("python", [True, False])
@pytest.mark.parametrize("tools", ["mcp", "cli"])
@pytest.mark.parametrize("launcher", INIT_LAUNCHERS.values(), ids=INIT_LAUNCHERS.keys())
@pytest.mark.parametrize("shape", ["docs-only", "backend-only", "frontend-only", "backend-and-frontend", "no-clients"])
def test_every_generated_text_fits_its_budget_with_inits_launcher(
    shape: str, launcher: str, tools: str, python: bool, registries: bool
) -> None:
    entry = '\n[[registries]]\nname = "plugin"\nconstructor = "PluginSpec"\nkey = "name"\n' if registries else ""
    config = parse_config(f'{SHAPES[shape]}\n[agents]\nlauncher = "{launcher}"\ntools = "{tools}"\n{entry}')
    block = agent_card.render_routing(config, python=python)
    assert len(block) <= agent_card.ROUTING_MAX_CHARS
    assert agent_card.content_lines(block) <= agent_card.ROUTING_MAX_LINES
    for form, limit in agent_card.CARD_MAX_CHARS.items():
        assert len(agent_card.card_text(config, form, python=python)) <= limit, form
    instructions = agent_card.render_instructions(config, python=python)
    assert len(instructions) <= agent_card.INSTRUCTIONS_MAX_CHARS
    head = instructions[: agent_card.INSTRUCTIONS_MAP_CHARS]
    assert len(instructions.splitlines()[0]) <= agent_card.INSTRUCTIONS_LEAD_CHARS
    assert [name for name in agent_card.tool_names(config, python=python) if f"`{name}`" not in head] == []
