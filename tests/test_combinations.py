"""The route analysis against wrappers combined at random (``combinations``), judged by the runtime.

``scripts/combine-wrappers.py`` runs the same with any seed, count and revisions.
"""

from __future__ import annotations

from pathlib import Path

import combinations as combined
import pytest
from fixture_repo import git_init
from test_route_map import write_tree
from test_value_oracle import run_cases, tree

from stack_intel import ts_bridge

pytestmark = pytest.mark.usefixtures("module_git")

SOURCE = Path(__file__).resolve().parent.parent / "src"
SEED, COUNT = 1, 1500
PARTS = 4


def test_every_piece_is_a_program_that_runs(typescript_toolchain: ts_bridge.Toolchain, tmp_path: Path) -> None:
    shapes = [(), *((p.name,) for p in combined.PIECES if p.kind == "shape")]
    programs = [
        combined.Program(tuple(dict.fromkeys((*shape, piece.name))), caller)
        for piece in combined.PIECES
        for shape in shapes
        if piece.kind != "shape" or not shape
        for caller in ("none", "post")
    ]
    rendered = [combined.render(program, number) for number, program in enumerate(programs)]
    library = dict(combined.LIBRARY)
    for item in rendered:
        library.update(item.files)
    table = [item.case for item in rendered]
    repo = git_init(tmp_path / "repo")
    write_tree(repo, tree(table, library))
    ran = run_cases(tmp_path, repo, table, typescript_toolchain)
    assert not {str(programs[int(key[1:])]): error for key, error in ran["errors"].items()}
    assert all(ran["requests"].values())


@pytest.mark.parametrize("part", range(PARTS))
def test_combined_wrappers_neither_crash_the_scan_nor_give_false_rows(
    typescript_toolchain: ts_bridge.Toolchain, tmp_path: Path, part: int
) -> None:
    programs = combined.generate(SEED, COUNT)[part::PARTS]
    verdicts, together = combined.evaluate(programs, typescript_toolchain, SOURCE, work=tmp_path)
    assert not together
    stopped = [f"{p}: {v.error}" for p, v in zip(programs, verdicts, strict=True) if not v.runs]
    assert len(stopped) <= len(programs) // 100, stopped[:5]
    failing = [(p, v) for p, v in zip(programs, verdicts, strict=True) if v.failed]
    ways: dict[tuple[str, str], list[tuple[combined.Program, combined.Verdict]]] = {}
    for program, verdict in failing:
        for way in verdict.failed.items():
            ways.setdefault(way, []).append((program, verdict))
    # The smallest of each way of failing. The script shrinks them, which takes longer than a test should.
    report = "\n".join(
        f"{kind} ({detail}), {len(found)} programs, such as {program}\n{verdict.shown}"
        for (kind, detail), found in ways.items()
        for program, verdict in [min(found, key=lambda item: len(item[0].pieces))]
    )
    shrink = f"uv run python scripts/combine-wrappers.py --seed {SEED} --count {COUNT}"
    assert not failing, f"{len(failing)} programs of seed {SEED} fail (shrunk: {shrink}):\n{report}"
