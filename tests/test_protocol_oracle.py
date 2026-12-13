"""The Protocol oracle: every case of ``oracles/protocol_cases.py`` gets from the locked ty the
verdict its id declares, in one ty run, and the runner reads ty's output exactly.

``STACK_INTEL_TY_CANARY=1`` (the weekly job on the newest ty) skips only the check that the
installed ty is the locked one.
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from stack_intel import nav_python
from stack_intel.oracles import protocol_oracle
from stack_intel.oracles.protocol_cases import PROTOCOL_CASES, REJECTED, UNDECIDED, ProtocolCase, ty_accepts, verdict
from stack_intel.oracles.protocol_oracle import OracleRun

CANARY_ENV = "STACK_INTEL_TY_CANARY"


@pytest.fixture(scope="module")
def oracle(tmp_path_factory: pytest.TempPathFactory) -> OracleRun:
    return protocol_oracle.run(tmp_path_factory.mktemp("protocol-oracle"))


def test_the_installed_ty_is_the_locked_one() -> None:
    if os.environ.get(CANARY_ENV) == "1":
        pytest.skip("the canary runs the newest ty")
    assert nav_python.installed_version() == nav_python.TESTED_TY


def test_the_probe_has_no_diagnostic_but_the_verdicts(oracle: OracleRun) -> None:
    assert oracle.fixture_errors == []


@pytest.mark.parametrize("case_id", sorted(PROTOCOL_CASES))
def test_ty_gives_each_case_its_declared_verdict(oracle: OracleRun, case_id: str) -> None:
    case = PROTOCOL_CASES[case_id]
    found = oracle.verdicts[case_id]
    assert found.accepts == ty_accepts(case_id, case), found.explanation
    assert found.member == case.member, found.explanation
    assert oracle.case_diagnostics[case_id] == case.diagnostics


@pytest.mark.parametrize("case_id", sorted(PROTOCOL_CASES))
def test_each_case_declares_what_its_verdict_leaves_open(case_id: str) -> None:
    case = PROTOCOL_CASES[case_id]
    open_verdict = verdict(case_id) in ("undecided", "unlisted")
    assert (case.accepts is not None) == open_verdict, "only an undecided or unlisted case gives ty's verdict"
    assert (case.member is not None) == (not ty_accepts(case_id, case)), "a rejected case names ty's member"
    if verdict(case_id) in REJECTED:
        assert case.accepts is None


def test_every_undecided_case_has_a_reason() -> None:
    assert set(UNDECIDED) == {case_id for case_id in PROTOCOL_CASES if verdict(case_id) == "undecided"}
    assert all(UNDECIDED.values())


def test_a_case_id_without_a_verdict_is_refused() -> None:
    with pytest.raises(ValueError, match="does not end in a verdict"):
        verdict("renamed_param__wrong")


_OUTPUT = """\
error[invalid-assignment]: Object of type `C` is not assignable to `Runner`
   --> /work/_probe.py:156:21
    |
156 |     p: _p1.Runner = c
    |        ----------   ^ Incompatible value of type `C`
info: type `C` is not assignable to protocol `Runner`
info: └── protocol member `run` is incompatible
info:     └── incompatible return types: `Resp` is not assignable to `AsyncIterator[Ev]`
info:         └── protocol member `__aiter__` is not defined on type `Resp`

warning[ambiguous-protocol-member]: Cannot assign to an undeclared attribute in a protocol method
  --> /work/case_x__structural/m.py:10:9
   |
10 |         self.hidden = 1
info: Assigning to an undeclared attribute in a protocol method leads to an ambiguous interface
 --> /work/case_x__structural/m.py:8:7
error[invalid-syntax]: no location
Found 3 diagnostics
"""


def test_parse_reads_code_location_and_the_outermost_member() -> None:
    first, second, third = protocol_oracle.parse(_OUTPUT)
    assert (first.code, first.path, first.line, first.member) == (
        "invalid-assignment",
        "/work/_probe.py",
        156,
        "run",
    )
    assert first.message == "Object of type `C` is not assignable to `Runner`"
    assert first.text.endswith("`__aiter__` is not defined on type `Resp`")
    assert (second.code, second.path, second.line, second.member) == (
        "ambiguous-protocol-member",
        "/work/case_x__structural/m.py",
        10,
        None,
    )
    assert (third.code, third.path, third.line) == ("invalid-syntax", None, None)
    assert third.text == "error[invalid-syntax]: no location"


def test_any_other_probe_diagnostic_is_a_fixture_error(tmp_path: Path) -> None:
    good = PROTOCOL_CASES["renamed_param__mismatch"]
    cases = {
        "renamed_param__mismatch": good,
        "misspelt_class__mismatch": ProtocolCase(good.files, implementer="m:Missing", protocol=good.protocol),
    }
    found = protocol_oracle.run(tmp_path, cases)
    assert [error.splitlines()[0] for error in found.fixture_errors] == [
        "error[missing-attribute]: Module `case_misspelt_class__mismatch.m` has no member `Missing`"
    ]
    assert found.verdicts["renamed_param__mismatch"].member == "run"
