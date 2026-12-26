"""What ``scripts/combine-wrappers.py --matrix`` counts as a failure, and its exit status."""

from __future__ import annotations

import importlib.util
import itertools
import sys
from pathlib import Path
from types import ModuleType

import pytest

SCRIPT = Path(__file__).resolve().parent.parent / "scripts/combine-wrappers.py"
STATUSES = ("right", "unknown", "said", "wrong", "extra", "silent", "missing", "crash", "invalid")
ALWAYS_FAIL = {"wrong", "extra", "silent", "missing", "crash", "invalid"}
UNDER_TEST, PRIOR = Path("head"), Path("base")


def _script() -> ModuleType:
    spec = importlib.util.spec_from_file_location("combine_wrappers", SCRIPT)
    assert spec
    assert spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


COMBINE = _script()


def _run(now: tuple[str, ...], before: tuple[str, ...], *, base: bool) -> int:
    def judged(part: slice, source: Path) -> list[tuple[tuple[str, ...], str]]:
        return [(before if source == PRIOR else now, "shown")][part]

    return COMBINE.whole_matrix("held", ["cell"], judged, UNDER_TEST, PRIOR if base else None, jobs=1)


def _named(out: str) -> list[str]:
    return [line.removesuffix(": cell") for line in out.splitlines() if line.endswith(": cell")]


@pytest.mark.parametrize(("now", "before"), list(itertools.product(STATUSES, repeat=2)))
def test_a_status_against_the_base(now: str, before: str, capsys: pytest.CaptureFixture[str]) -> None:
    code = _run((now,), (before,), base=True)

    expected: list[str] = []
    if now in ALWAYS_FAIL:
        expected = [f"{now} (base: {before})"]
    elif before == "right" and now != "right":
        expected = [f"lost, right to {now}"]
    out, err = capsys.readouterr()
    assert _named(out) == expected
    assert f"base: {before}: 1" in out
    # A base that fails to scan measures no loss, so the run is no pass and no plain failure either.
    assert code == (2 if before == "crash" else int(bool(expected)))
    assert ("not measured" in err) is (before == "crash")


@pytest.mark.parametrize("now", STATUSES)
def test_a_status_with_no_base(now: str, capsys: pytest.CaptureFixture[str]) -> None:
    code = _run((now,), ("right",), base=False)
    out = capsys.readouterr().out

    assert _named(out) == ([now] if now in ALWAYS_FAIL else [])
    assert code == (now in ALWAYS_FAIL)
    assert "lost: not measured without --base" in out


def test_each_request_of_a_program_is_held_against_its_own(capsys: pytest.CaptureFixture[str]) -> None:
    code = _run(("right", "unknown", "wrong"), ("unknown", "right", "right"), base=True)

    assert _named(capsys.readouterr().out) == ["lost, right to unknown", "wrong (base: right)"]
    assert code == 1


@pytest.mark.parametrize("name", ["caller", "held"])
def test_only_keeps_the_programs_that_hold_it(name: str, tmp_path: Path) -> None:
    every, _ = COMBINE.matrix(name, "", None, work=tmp_path)
    wanted = every[-1]

    kept, _ = COMBINE.matrix(name, wanted, None, work=tmp_path)

    assert wanted in kept
    assert len(kept) < len(every)
    assert all(wanted in one for one in kept)


@pytest.mark.parametrize("name", ["caller", "held"])
def test_only_that_matches_no_program_is_no_pass(name: str, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    names, judged = COMBINE.matrix(name, "no such program", None, work=tmp_path)

    assert COMBINE.whole_matrix(name, names, judged, UNDER_TEST, None, jobs=1) == 2
    assert "no program holds that" in capsys.readouterr().err


@pytest.mark.parametrize("option", [["--only", "x"], ["--jobs", "2"]])
def test_a_matrix_option_without_a_matrix_is_refused(
    option: list[str], monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(sys, "argv", ["combine-wrappers.py", *option])

    with pytest.raises(SystemExit) as stopped:
        COMBINE.main()

    assert stopped.value.code == 2
    assert "need --matrix" in capsys.readouterr().err
