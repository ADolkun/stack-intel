"""The route analysis against requests put together where they are made (``caller_matrix``), judged by the runtime."""

from __future__ import annotations

from pathlib import Path

import caller_matrix as matrix
import pytest

from stack_intel import ts_bridge

pytestmark = pytest.mark.usefixtures("module_git")

SOURCE = Path(__file__).resolve().parent.parent / "src"
PARTS = 4
FALSE = {"wrong", "extra", "silent", "crash", "invalid"}
# Nothing changes the value and the scan reads it: ``UNKNOWN`` for every program would pass the test of false rows.
READ = [
    "init|none|const|direct|fetch",
    "init|none|const|alias|call",
    "config-method|none|const|alias|axios.request",
    "config-url|none|const|alias|axios.request",
    "method|none|nested|direct|fetch",
    "method|none|member|direct|options",
    "method|none|const|alias|axios.request",
    "url|none|nested|direct|fetch",
    "url|none|const|direct|axios.get",
    "url|none|member|alias|axios.get",
    "url|none|const|alias|call",
    "url|none|nested|direct|options",
    "method|none|member|via-copy|fetch",
    "method|none|nested|via-factory|call",
    "url|none|member|via-pattern|axios.get",
]


@pytest.mark.parametrize("part", range(PARTS))
def test_no_row_states_what_is_not_sent(typescript_toolchain: ts_bridge.Toolchain, tmp_path: Path, part: int) -> None:
    cells = matrix.cells()[part::PARTS]
    outcomes = matrix.judged(cells, typescript_toolchain, SOURCE, work=tmp_path)
    failed = [
        f"{cell}: {outcome.status}\n{outcome.shown}"
        for cell, outcome in zip(cells, outcomes, strict=True)
        if outcome.status in FALSE
    ]
    assert not failed, f"{len(failed)} of {len(cells)} programs:\n" + "\n".join(failed[:5])


def test_an_unchanged_value_is_read(typescript_toolchain: ts_bridge.Toolchain, tmp_path: Path) -> None:
    cells = [matrix.Cell(*key.split("|")) for key in READ]
    outcomes = matrix.judged(cells, typescript_toolchain, SOURCE, work=tmp_path)
    assert [outcome.status for outcome in outcomes] == ["right"] * len(cells), "\n".join(o.shown for o in outcomes)
