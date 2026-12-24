"""The `protocol_implementers` tool and its command: every status, the listing mode, the keys of each
mode, the text budget and its truncation notes, the command's exit codes and the refusal on an old
interpreter. Which class gets which verdict is the matcher's (``tests/test_protocol_match.py``).
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

import pytest
from fixture_repo import git_init

from stack_intel import analysis_runtime, cli, tool_answers
from stack_intel.config import ConfigFile

pytestmark = pytest.mark.usefixtures("module_git")

PROTOCOLS = """\
from typing import ClassVar, Protocol


class Runner(Protocol):
    def run(self, request: int) -> int: ...

    def stop(self) -> None: ...

    def name(self) -> str: ...


class Streaming(Runner, Protocol):
    def stream(self) -> None: ...


class Shapes(Protocol):
    async def fetch(self, key: str, /, *, fresh: bool = False) -> bytes: ...

    @property
    def label(self) -> str: ...

    kind: ClassVar[str]

    @classmethod
    def build(cls, *parts: str, **options: int) -> None: ...
"""

IMPLS = """\
from somewhere import Base

from .protocols import Runner, Streaming


class Explicit(Runner):
    pass


class ViaStreaming(Streaming):
    pass


class Proven:
    def run(self, request: int) -> int:
        return request

    def stop(self) -> None:
        return None

    def name(self) -> str:
        return ""


class Unannotated:
    def run(self, request):
        return request

    def stop(self):
        return None

    def name(self):
        return ""


class OneWrong:
    def run(self, request: int) -> str:
        return ""

    def stop(self) -> None:
        return None

    def name(self) -> str:
        return ""


class Partial:
    def run(self, request: int) -> int:
        return request

    def stop(self) -> None:
        return None


class Decorated:
    def run(self, request: int) -> int:
        return request

    def stop(self) -> None:
        return None

    @some_decorator
    def name(self) -> str:
        return ""


class Library(Base):
    def run(self, request: int) -> str:
        return ""

    def stop(self) -> None:
        return None
"""

FAKE = """\
class FakeRunner:
    def run(self, request: int) -> int:
        return request

    def stop(self) -> None:
        return None

    def name(self) -> str:
        return ""
"""

OTHER_RUNNER = """\
from typing import Protocol


class Runner(Protocol):
    def go(self) -> None: ...
"""

CONFIG = '[docs]\nscope = ["README.md"]\n'

REPO = {
    ".stack-intel/config.toml": CONFIG,
    "README.md": "# Fixture\n",
    "pkg/__init__.py": "",
    "pkg/protocols.py": PROTOCOLS,
    "pkg/impls.py": IMPLS,
    "tests/test_fakes.py": FAKE,
}

ANSWER_KEYS = {
    "status",
    "query",
    "file_hint",
    "protocol",
    "candidates",
    "suggestions",
    "implementers",
    "implementer_count",
    "extending",
    "extending_count",
    "undecided",
    "undecided_count",
    "near_misses",
    "near_miss_count",
    "omitted",
    "rule",
}
LISTING_KEYS = {"file_hint", "protocols", "protocol_count", "omitted"}
ENVELOPE_KEYS = {
    "schema_version",
    "complete",
    "diagnostics",
    "analysis_limitations",
    "analyzer_code_stale",
    "analyzer_code_unconfirmed",
}


def write_repo(root: Path, files: dict[str, str]) -> Path:
    for rel, text in files.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        os.utime(path, ns=(1_000_000_000, 1_000_000_000))
    return git_init(root)


def serve(root: Path, monkeypatch: pytest.MonkeyPatch, version_info: tuple[int, int] | None = None) -> None:
    runtime = analysis_runtime.AnalysisRuntime(root, ConfigFile.locate(root), [], version_info=version_info)
    monkeypatch.setattr(tool_answers, "runtime", runtime)


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    root = write_repo(tmp_path / "repo", REPO)
    serve(root, monkeypatch)
    return root


def j(text: str) -> dict[str, Any]:
    return json.loads(text)


def names(rows: list[dict[str, Any]]) -> list[str]:
    return [row["name"] for row in rows]


def test_the_answer_lists_implementers_extending_protocols_undecided_classes_and_near_misses(repo: Path) -> None:
    text = tool_answers.protocol_implementers("Runner")
    assert text.splitlines()[:5] == [
        "Runner (Protocol)  pkg/protocols.py:4  pkg.protocols:Runner",
        "  def run(self, request: int) -> int",
        "  def stop(self) -> None",
        "  def name(self) -> str",
        "Implementers (5: 2 explicit, 3 structural):",
    ]
    assert "  ViaStreaming  pkg/impls.py:10  explicit via Streaming" in text
    assert "  Unannotated  pkg/impls.py:25  structural, low confidence" in text
    assert "  FakeRunner  tests/test_fakes.py:1  structural  [test]" in text
    assert "Protocols extending it (1):\n  Streaming  pkg/protocols.py:12" in text
    assert "  Decorated  pkg/impls.py:55  name: decorated by @some_decorator, whose result is not read" in text
    assert "  OneWrong  pkg/impls.py:36  mismatch: run: returns str, protocol returns int" in text
    assert "  Partial  pkg/impls.py:47  partial (missing: name)" in text
    assert text.splitlines()[-1] == (
        "Verdicts as ty decides assignability; low confidence: no member's types were compared; "
        "classes defining fewer than 2 of its 3 members are not checked."
    )

    payload = j(tool_answers.protocol_implementers("Runner", output_format="json"))
    assert set(payload) == ANSWER_KEYS | ENVELOPE_KEYS
    assert (payload["status"], payload["complete"]) == ("found", True)
    assert payload["protocol"]["members"][0] == {
        "name": "run",
        "kind": "method",
        "line": 5,
        "file": "pkg/protocols.py",
        "signature": "def run(self, request: int) -> int",
    }
    assert names(payload["implementers"]) == ["Explicit", "ViaStreaming", "Proven", "Unannotated", "FakeRunner"]
    assert [(r["match"], r["confidence"], r["via"]) for r in payload["implementers"]][1:4] == [
        ("explicit", None, "pkg.protocols:Streaming"),
        ("structural", "high", None),
        ("structural", "low", None),
    ]
    assert payload["implementers"][-1]["is_test"] is True
    assert names(payload["extending"]) == ["Streaming"]
    assert names(payload["near_misses"]) == ["OneWrong", "Partial"]
    assert [(r["kind"], r["missing"]) for r in payload["near_misses"]] == [("mismatch", []), ("partial", ["name"])]
    assert payload["near_misses"][0]["mismatches"] == [
        {"member": "run", "file": "pkg/impls.py", "line": 37, "reason": "returns str, protocol returns int"}
    ]
    assert payload["rule"] == text.splitlines()[-1]


def test_a_near_miss_a_library_base_may_rescue_is_undecided_with_the_reason_first(repo: Path) -> None:
    payload = j(tool_answers.protocol_implementers("Runner", output_format="json"))
    library = next(row for row in payload["undecided"] if row["name"] == "Library")
    first, *members = library["reasons"]
    assert first["member"] is None
    assert "somewhere.Base is outside the repository" in first["reason"]
    assert [(r["member"], r["reason"]) for r in members] == [
        ("run", "returns str, protocol returns int"),
        ("name", "may come from base somewhere.Base outside the repository"),
    ]


def test_member_signatures_are_rebuilt_with_their_kinds(repo: Path) -> None:
    payload = j(tool_answers.protocol_implementers("Shapes", output_format="json"))
    members = {m["name"]: (m["kind"], m["signature"]) for m in payload["protocol"]["members"]}
    assert members == {
        "fetch": ("method", "async def fetch(self, key: str, /, *, fresh: bool = …) -> bytes"),
        "label": ("property", "@property label -> str"),
        "kind": ("classvar", "kind: ClassVar[str]"),
        "build": ("method", "@classmethod def build(cls, *parts: str, **options: int) -> None"),
    }
    text = tool_answers.protocol_implementers("Shapes")
    assert "Implementers: none." in text
    assert "Near misses: none." in text
    assert "fewer than 2 of its 4 members" in text


def test_with_no_protocol_every_protocol_is_listed_with_its_members(repo: Path) -> None:
    text = tool_answers.protocol_implementers()
    assert text.splitlines() == [
        "Protocols (3):",
        "  Runner  pkg/protocols.py:4  run, stop, name",
        "  Streaming  pkg/protocols.py:12  stream, run, stop, name",
        "  Shapes  pkg/protocols.py:16  fetch, label, kind, build",
        "Pass protocol=<name> for its implementers and near misses.",
    ]
    payload = j(tool_answers.protocol_implementers(output_format="json"))
    assert set(payload) == LISTING_KEYS | ENVELOPE_KEYS
    assert payload["protocol_count"] == 3
    assert payload["protocols"][0] == {
        "name": "Runner",
        "id": "pkg.protocols:Runner",
        "file": "pkg/protocols.py",
        "line": 4,
        "is_test": False,
        "type_params": [],
        "members": [
            {"name": "run", "kind": "method"},
            {"name": "stop", "kind": "method"},
            {"name": "name", "kind": "method"},
        ],
    }
    limited = j(tool_answers.protocol_implementers(limit=1, output_format="json"))
    assert (len(limited["protocols"]), limited["omitted"]) == (1, 2)
    assert tool_answers.protocol_implementers(file_hint="nowhere/") == "No Protocols in files matching 'nowhere/'."


def test_same_named_protocols_are_ambiguous_until_file_hint_or_the_id_picks_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = write_repo(tmp_path / "repo", {**REPO, "other/__init__.py": "", "other/runner.py": OTHER_RUNNER})
    serve(root, monkeypatch)
    payload = j(tool_answers.protocol_implementers("Runner", output_format="json"))
    assert set(payload) == ANSWER_KEYS | ENVELOPE_KEYS
    assert payload["status"] == "ambiguous"
    assert [c["id"] for c in payload["candidates"]] == ["other.runner:Runner", "pkg.protocols:Runner"]
    assert payload["implementers"] == []
    assert payload["rule"] is None
    assert tool_answers.protocol_implementers("Runner").startswith(
        "2 Protocols named 'Runner'; pass file_hint or the module:qualname id:"
    )
    by_hint = j(tool_answers.protocol_implementers("Runner", file_hint="other/", output_format="json"))
    by_id = j(tool_answers.protocol_implementers("other.runner:Runner", output_format="json"))
    assert by_hint["status"] == by_id["status"] == "found"
    assert by_hint["protocol"]["id"] == by_id["protocol"]["id"] == "other.runner:Runner"


def test_an_unknown_name_is_not_found_with_close_protocol_names(repo: Path) -> None:
    payload = j(tool_answers.protocol_implementers("Runer", output_format="json"))
    assert set(payload) == ANSWER_KEYS | ENVELOPE_KEYS
    assert (payload["status"], payload["suggestions"], payload["protocol"]) == ("not_found", ["Runner"], None)
    assert tool_answers.protocol_implementers("Runer").splitlines() == [
        "No Protocol named 'Runer'.",
        "Did you mean Runner?",
        "With no protocol, the tool lists every Protocol.",
    ]


def test_a_class_that_is_no_protocol_is_named_with_its_location(repo: Path) -> None:
    payload = j(tool_answers.protocol_implementers("Proven", output_format="json"))
    assert set(payload) == ANSWER_KEYS | ENVELOPE_KEYS
    assert payload["status"] == "not_a_protocol"
    assert {k: payload["protocol"][k] for k in ("name", "id", "file", "line")} == {
        "name": "Proven",
        "id": "pkg.impls:Proven",
        "file": "pkg/impls.py",
        "line": 14,
    }
    assert payload["implementer_count"] == payload["near_miss_count"] == 0
    assert tool_answers.protocol_implementers("Proven").splitlines() == [
        "'Proven' is a class, not a Protocol:",
        "  Proven  pkg/impls.py:14  pkg.impls:Proven",
    ]


def many_implementers(count: int) -> str:
    body = "    def run(self, request: int) -> int:\n        return request\n\n"
    return "\n\n".join(f"class Impl{i:03}:\n{body}" for i in range(count))


def test_the_default_limit_and_the_text_budget_end_each_cut_list_with_a_note(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    protocol = "from typing import Protocol\n\n\nclass Single(Protocol):\n    def run(self, request: int) -> int: ...\n"
    files = {
        ".stack-intel/config.toml": CONFIG,
        "pkg/__init__.py": "",
        "pkg/single.py": protocol,
        "pkg/many_implementations_of_the_single_protocol.py": many_implementers(60),
        "pkg/near.py": "\n\n".join(
            f"class Near{i:03}:\n    def run(self, request: str) -> int:\n        return 1\n" for i in range(30)
        ),
    }
    root = write_repo(tmp_path / "repo", files)
    serve(root, monkeypatch)

    text = tool_answers.protocol_implementers("Single")
    assert len(text) <= tool_answers.TEXT_BUDGETS["protocol_implementers"]
    notes = [line for line in text.splitlines() if line.startswith("  … ")]
    shown = sum(1 for line in text.splitlines() if line.startswith("  Impl"))
    near = sum(1 for line in text.splitlines() if line.startswith("  Near"))
    assert notes == [
        f"  … {60 - shown} more implementers; pass limit=60 (or null) to see all",
        f"  … {30 - near} more near misses; pass limit=30 (or null) to see all",
    ]
    assert shown > near >= 1, "the implementers come first, so the budget favours them"
    assert text.splitlines()[-1].startswith("Verdicts as ty decides assignability")
    assert "classes defining fewer" not in text, "a one-member Protocol checks every class defining it"

    payload = j(tool_answers.protocol_implementers("Single", output_format="json"))
    assert (len(payload["implementers"]), payload["implementer_count"]) == (20, 60)
    assert (len(payload["near_misses"]), payload["near_miss_count"], payload["omitted"]) == (20, 30, 50)

    everything = tool_answers.protocol_implementers("Single", limit=None)
    assert sum(1 for line in everything.splitlines() if line.startswith("  Impl")) == 60
    two = tool_answers.protocol_implementers("Single", limit=2)
    assert "  … 58 more implementers; pass limit=60 (or null) to see all" in two


LONG = "Quite" * 14


def crowded() -> dict[str, str]:
    """Thirty classes in each of the four lists, with long names and long reasons."""
    protocol = (
        "from typing import Protocol\n\n\n"
        "class Wide(Protocol):\n    def first(self, request: int) -> int: ...\n\n    def second(self) -> None: ...\n"
    )
    ok_second = "    def second(self) -> None:\n        return None\n"
    implementers = "\n\n".join(f"class Impl{LONG}{i:02}(Wide):\n    pass\n" for i in range(30))
    extending = "\n\n".join(
        f"class Ext{LONG}{i:02}(Wide, Protocol):\n    def more(self) -> None: ...\n" for i in range(30)
    )
    undecided = "\n\n".join(
        f"class Odd{LONG}{i:02}:\n    @decorated_by_a_helper_whose_result_nobody_reads_{LONG}\n"
        f"    def first(self, request: int) -> int:\n        return 1\n\n{ok_second}"
        for i in range(30)
    )
    near = "\n\n".join(
        (
            f"class Near{LONG}{i:02}:\n    def first(self, request: int) -> {LONG}Result:\n        return None\n\n"
            f"{ok_second}"
        )
        for i in range(30)
    )
    header = "from typing import Protocol\n\nfrom .wide import Wide\n\n\n"
    return {
        ".stack-intel/config.toml": CONFIG,
        "pkg/__init__.py": "",
        "pkg/wide.py": protocol,
        "pkg/impls.py": header + implementers,
        "pkg/extending.py": header + extending,
        "pkg/odd.py": undecided,
        "pkg/near.py": f"class {LONG}Result:\n    pass\n\n\n" + near,
    }


def test_four_full_lists_with_long_rows_stay_within_the_budget(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    serve(write_repo(tmp_path / "repo", crowded()), monkeypatch)
    payload = j(tool_answers.protocol_implementers("Wide", output_format="json"))
    counts = [payload[key] for key in ("implementer_count", "extending_count", "undecided_count", "near_miss_count")]
    assert counts == [30, 30, 30, 30]
    text = tool_answers.protocol_implementers("Wide")
    assert len(text) <= tool_answers.TEXT_BUDGETS["protocol_implementers"], len(text)
    lines = text.splitlines()
    headings = [i for i, line in enumerate(lines) if not line.startswith("  ")][1:-1]
    assert [lines[i].partition(" (")[0] for i in headings] == [
        "Implementers",
        "Protocols extending it",
        "Undecided",
        "Near misses",
    ]
    for start, end in zip(headings, [*headings[1:], len(lines) - 1], strict=True):
        assert lines[end - 1].startswith("  … "), lines[start]
    assert all(len(line) <= 300 for line in lines[:-1])
    assert lines[-1].startswith("Verdicts as ty decides assignability")
    assert (
        sum(
            1
            for line in tool_answers.protocol_implementers("Wide", limit=None).splitlines()
            if line.startswith("  Near")
        )
        == 30
    )


def test_a_cut_row_keeps_its_test_marker(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    result = f"{LONG * 3}Result"
    files = {
        ".stack-intel/config.toml": CONFIG,
        "pkg/__init__.py": "",
        "pkg/wide.py": crowded()["pkg/wide.py"],
        "tests/test_near.py": (
            f"class {result}:\n    pass\n\n\n"
            f"class Fake:\n    def first(self, request: int) -> {result}:\n        return {result}()\n\n"
            "    def second(self) -> None:\n        return None\n"
        ),
    }
    serve(write_repo(tmp_path / "repo", files), monkeypatch)
    rows = [line for line in tool_answers.protocol_implementers("Wide").splitlines() if line.startswith("  Fake")]
    assert [len(rows[0]), rows[0].endswith("…  [test]")] == [300, True]


def test_an_extra_parameter_without_a_default_reads_naturally(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    files = {
        ".stack-intel/config.toml": CONFIG,
        "pkg/__init__.py": "",
        "pkg/m.py": (
            "from typing import Protocol\n\n\nclass Go(Protocol):\n    def go(self) -> None: ...\n\n\n"
            "class Verbose:\n    def go(self, verbose) -> None:\n        return None\n"
        ),
    }
    serve(write_repo(tmp_path / "repo", files), monkeypatch)
    assert "  Verbose  pkg/m.py:8  mismatch: go: takes 1 positional parameter (verbose), protocol passes none" in (
        tool_answers.protocol_implementers("Go")
    )


def test_a_protocol_with_many_members_shows_the_first_eight_under_the_budget(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    members = "".join(f"    def m{i}(self) -> None: ...\n\n" for i in range(12))
    root = write_repo(
        tmp_path / "repo", {**REPO, "pkg/wide.py": f"from typing import Protocol\n\n\nclass Wide(Protocol):\n{members}"}
    )
    serve(root, monkeypatch)
    text = tool_answers.protocol_implementers("Wide")
    assert sum(1 for line in text.splitlines() if line.startswith("  def m")) == 8
    assert "  … 4 more members; pass limit=null or output_format=json to see all" in text
    assert (
        sum(1 for line in tool_answers.protocol_implementers("Wide", limit=None).splitlines() if "def m" in line) == 12
    )


@pytest.mark.parametrize(
    ("arguments", "argument"),
    [({"protocol": " "}, "protocol"), ({"file_hint": ""}, "file_hint"), ({"limit": -1}, "limit")],
)
def test_invalid_arguments_are_refused(repo: Path, arguments: dict[str, Any], argument: str) -> None:
    reply = tool_answers.protocol_implementers(**arguments, output_format="json")
    assert isinstance(reply, tool_answers.ErrorText)
    assert (j(reply)["error"], j(reply)["argument"]) == ("invalid_argument", argument)


def test_an_old_interpreter_is_refused(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = write_repo(tmp_path / "repo", {**REPO, ".python-version": "3.14\n"})
    serve(root, monkeypatch, version_info=(3, 12))
    payload = j(tool_answers.protocol_implementers("Runner", output_format="json"))
    assert payload["error"] == "runtime_incompatible"


def test_the_command_prints_the_reply_and_exits_0_or_2_for_an_error_body(
    repo: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(tool_answers, "runtime", None)
    assert cli.main(["protocol-implementers", "--protocol", "Runner", "--repo-root", str(repo)]) == 0
    assert capsys.readouterr().out.startswith("Runner (Protocol)  pkg/protocols.py:4")
    assert cli.main(["protocol-implementers", "--json", "--repo-root", str(repo)]) == 0
    assert j(capsys.readouterr().out)["protocol_count"] == 3
    assert cli.main(["protocol-implementers", "--protocol", "Nope", "--repo-root", str(repo)]) == 0
    assert capsys.readouterr().out.startswith("No Protocol named 'Nope'.")
    assert cli.main(["protocol-implementers", "--protocol", " ", "--repo-root", str(repo)]) == 2
    assert "Invalid protocol" in capsys.readouterr().out
