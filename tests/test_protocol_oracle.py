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
from stack_intel.oracles.protocol_cases import (
    PROTOCOL_CASES,
    REJECTED,
    UNDECIDED,
    ProtocolCase,
    ty_accepts,
    ty_failure,
    verdict,
)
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
    differences = protocol_oracle.disagreements(case_id, PROTOCOL_CASES[case_id], oracle)
    assert differences == [], oracle.verdicts[case_id].explanation


@pytest.mark.parametrize("case_id", sorted(PROTOCOL_CASES))
def test_each_case_declares_what_its_verdict_leaves_open(case_id: str) -> None:
    case = PROTOCOL_CASES[case_id]
    open_verdict = verdict(case_id) in ("undecided", "unlisted")
    assert (case.accepts is not None) == open_verdict, "only an undecided or unlisted case gives ty's verdict"
    rejected = not ty_accepts(case_id, case)
    assert (case.member is not None) == rejected, "a rejected case names ty's member"
    assert (ty_failure(case_id, case) is not None) == rejected, "a rejected case says how its member fails"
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
info:     └── protocol member `__aiter__` is not defined on type `Resp`
info:     └── incompatible return types: `Resp` is not assignable to `AsyncIterator[Ev]`
info:         └── protocol member `__aiter__` is not defined on type `Resp`

warning[ambiguous-protocol-member]: Cannot assign to an undeclared attribute in a protocol method
  --> /work/case_x__structural/m.py:10:9
   |
10 |         self.hidden = 1
info: Assigning to an undeclared attribute in a protocol method leads to an ambiguous interface
 --> /work/case_x__structural/m.py:8:7
error[invalid-syntax]: no location
info[revealed-type]: Revealed type
 --> /work/_probe.py:3:1
info: └── protocol member `fetch` is not defined on type `C`
Found 4 diagnostics
"""


def test_parse_reads_code_location_and_the_outermost_member() -> None:
    first, second, third, fourth = protocol_oracle.parse(_OUTPUT)
    assert (first.code, first.path, first.line, first.member, first.failure) == (
        "invalid-assignment",
        "/work/_probe.py",
        156,
        "run",
        "incompatible",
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
    assert (fourth.code, fourth.line, fourth.member, fourth.failure) == ("revealed-type", 3, "fetch", "missing")


def _misspelt(case_id: str) -> ProtocolCase:
    """The case with the class's ``run``, defined after the Protocol's, spelt ``rnu``."""
    case = PROTOCOL_CASES[case_id]
    head, _, tail = case.files["m.py"].rpartition("def run(")
    return case._replace(files={**case.files, "m.py": f"{head}def rnu({tail}"})


def test_a_mismatch_case_whose_member_went_missing_disagrees(tmp_path: Path) -> None:
    case_ids = ("renamed_param__mismatch", "coroutine_run__mismatch")
    cases = {case_id: _misspelt(case_id) for case_id in case_ids}
    found = protocol_oracle.run(tmp_path, cases)
    for case_id in case_ids:
        assert found.verdicts[case_id].failure == "missing"
        assert protocol_oracle.disagreements(case_id, cases[case_id], found) != []


def test_a_second_diagnostic_of_a_declared_code_disagrees(tmp_path: Path) -> None:
    case_id = "explicit_incompatible_override__explicit"
    case = PROTOCOL_CASES[case_id]
    doubled = case._replace(
        files={
            **case.files,
            "m.py": case.files["m.py"] + "\n\nclass D(P):\n    def run(self) -> str:\n        return ''\n",
        }
    )
    found = protocol_oracle.run(tmp_path, {case_id: doubled})
    assert found.case_diagnostics[case_id]["incompatible-method-override"] == 2
    assert protocol_oracle.disagreements(case_id, doubled, found) != []


def test_the_user_ty_configuration_is_not_read(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    user_config = tmp_path / "user-ty.toml"
    user_config.write_text('[rules]\ninvalid-assignment = "ignore"\n', encoding="utf-8")
    monkeypatch.setenv("TY_CONFIG_FILE", str(user_config))
    case_id = "renamed_param__mismatch"
    found = protocol_oracle.run(tmp_path / "oracle", {case_id: PROTOCOL_CASES[case_id]})
    assert found.verdicts[case_id].accepts is False


def test_nothing_installed_beside_the_caller_resolves(tmp_path: Path) -> None:
    case_id = "renamed_param__mismatch"
    case = PROTOCOL_CASES[case_id]
    importing = case._replace(files={**case.files, "m.py": "import pytest\n" + case.files["m.py"]})
    found = protocol_oracle.run(tmp_path, {case_id: importing})
    assert found.case_diagnostics[case_id] == {"import-not-found": 1}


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
