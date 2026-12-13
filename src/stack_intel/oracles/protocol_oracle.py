"""Protocol oracle: what the pinned ty decides about a class against a Protocol.

``run`` writes every case of ``protocol_cases.PROTOCOL_CASES`` (or the cases given) into one
directory, one package per case, plus ``_probe.py`` with one function per case::

    def _probe_3(c: _c3.C) -> None:
        p: _p3.P[Any] = c

and runs ``ty check`` once over the directory. ty accepts the class exactly when it reports no
diagnostic at the probe's assignment line; a rejection is an ``invalid-assignment`` there, and its
``protocol member `m``` line names the member ty blames. Any other diagnostic in ``_probe.py`` is a
fixture error, and the diagnostics in a case's own files are returned by code.

ty runs as ``nav_python`` starts it: the binary this package installed, without the variables that
select another Python environment, and here without the user's ty configuration, at a fixed
Python version.
"""

from __future__ import annotations

import re
import subprocess
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path

from stack_intel import nav_python
from stack_intel.oracles import case_package
from stack_intel.oracles.protocol_cases import PROTOCOL_CASES, ProtocolCase

PROBE = "_probe.py"
PYTHON_VERSION = "3.14"

_HEADER = re.compile(r"^(?:error|warning)\[(?P<code>[\w-]+)\]: (?P<message>.*)$")
_LOCATION = re.compile(r"^ *--> (?P<path>.+):(?P<line>\d+):(?P<column>\d+)$")
_SUMMARY = re.compile(r"^(?:Found \d+ diagnostics?|All checks passed!)$")
_MEMBER = re.compile(r"protocol member `(?P<member>[^`]+)`")


@dataclass(frozen=True)
class Diagnostic:
    code: str
    message: str
    path: str | None
    line: int | None
    member: str | None
    text: str


@dataclass(frozen=True)
class TyVerdict:
    accepts: bool
    member: str | None = None
    explanation: str = ""


@dataclass
class OracleRun:
    verdicts: dict[str, TyVerdict] = field(default_factory=dict)
    case_diagnostics: dict[str, set[str]] = field(default_factory=dict)
    fixture_errors: list[str] = field(default_factory=list)


def parse(output: str) -> list[Diagnostic]:
    """The diagnostics of ``ty check --output-format full``, each with the lines that follow its
    header up to the next one or the closing summary."""
    blocks: list[list[str]] = []
    for line in output.splitlines():
        if _SUMMARY.match(line):
            break
        if _HEADER.match(line):
            blocks.append([line])
        elif blocks:
            blocks[-1].append(line)
    diagnostics = []
    for block in blocks:
        header = _HEADER.match(block[0])
        assert header is not None
        location = next((m for m in map(_LOCATION.match, block[1:3]) if m), None)
        member = next((m["member"] for m in map(_MEMBER.search, block) if m), None)
        diagnostics.append(
            Diagnostic(
                code=header["code"],
                message=header["message"],
                path=location["path"] if location else None,
                line=int(location["line"]) if location else None,
                member=member,
                text="\n".join(block).strip(),
            )
        )
    return diagnostics


def _reference(alias: str, target: str) -> str:
    return f"{alias}.{target.partition(':')[2]}"


def write(root: Path, cases: Mapping[str, ProtocolCase]) -> dict[int, str]:
    """Writes the case packages and the probe under ``root``; returns each probe line's case id."""
    imports = ["from typing import Any", ""]
    probes: list[str] = []
    assignments: dict[int, str] = {}
    for index, (case_id, case) in enumerate(cases.items()):
        package = case_package(case_id)
        for rel, text in case.files.items():
            path = root / package / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text, encoding="utf-8")
        impl_alias, protocol_alias = f"_c{index}", f"_p{index}"
        imports.append(f"import {package}.{case.implementer.partition(':')[0]} as {impl_alias}")
        imports.append(f"import {package}.{case.protocol.partition(':')[0]} as {protocol_alias}")
        protocol = _reference(protocol_alias, case.protocol)
        if case.type_params:
            protocol += "[" + ", ".join(["Any"] * case.type_params) + "]"
        probes += ["", "", f"def _probe_{index}(c: {_reference(impl_alias, case.implementer)}) -> None:"]
        probes.append(f"    p: {protocol} = c")
        assignments[len(probes)] = case_id
    (root / PROBE).write_text("\n".join(imports + probes) + "\n", encoding="utf-8")
    (root / "ty.toml").write_text("", encoding="utf-8")
    return {len(imports) + line: case_id for line, case_id in assignments.items()}


def check(root: Path) -> str:
    import ty

    config_home = root / ".ty-config-home"
    config_home.mkdir(exist_ok=True)
    command = [ty.find_ty_bin(), "check", "--output-format", "full", "--color", "never", "--no-progress"]
    command += ["--python-version", PYTHON_VERSION, "--project", str(root)]
    environment = nav_python.engine_environment() | {"XDG_CONFIG_HOME": str(config_home)}
    done = subprocess.run(command, cwd=root, env=environment, capture_output=True, text=True, timeout=120, check=False)
    if done.returncode not in (0, 1):
        raise RuntimeError(f"ty check exited {done.returncode}: {done.stderr.strip()}")
    return done.stdout


def _relative(path: str | None, root: Path) -> str | None:
    """ty prints absolute paths, through the root as given or resolved."""
    if path is None:
        return None
    for base in (root, root.resolve()):
        if Path(path).is_relative_to(base):
            return Path(path).relative_to(base).as_posix()
    return path


def run(root: Path, cases: Mapping[str, ProtocolCase] = PROTOCOL_CASES) -> OracleRun:
    lines = write(root, cases)
    result = OracleRun(case_diagnostics={case_id: set() for case_id in cases})
    rejected: dict[str, Diagnostic] = {}
    packages = {case_package(case_id): case_id for case_id in cases}
    for diagnostic in parse(check(root)):
        path = _relative(diagnostic.path, root)
        case_id = lines.get(diagnostic.line or 0)
        if path == PROBE:
            if case_id is None or diagnostic.code != "invalid-assignment" or case_id in rejected:
                result.fixture_errors.append(diagnostic.text)
            else:
                rejected[case_id] = diagnostic
            continue
        owner = packages.get((path or "").partition("/")[0])
        if owner is None:
            result.fixture_errors.append(diagnostic.text)
        else:
            result.case_diagnostics[owner].add(diagnostic.code)
    for case_id in cases:
        found = rejected.get(case_id)
        result.verdicts[case_id] = TyVerdict(False, found.member, found.text) if found else TyVerdict(True)
    return result
