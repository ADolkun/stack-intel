"""The `registry_lookup` tool and its command: the summary, listing and key modes, the stable keys of every
mode, pattern matches, the unresolved bindings a key may be among, `not_configured`, an unknown registry, the
text budget and its truncation notes, the command's exit codes and the refusal on an old interpreter. Which
binding holds which key is the resolver's (``tests/test_registries.py``).
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

import pytest
from fixture_repo import git_init

from stack_intel import analysis_runtime, cli, presenters, queries, registries, tool_answers
from stack_intel.config import ConfigFile, RegistryConfig

pytestmark = pytest.mark.usefixtures("module_git")

REGISTRIES = """\
[[registries]]
name = "plugin"
constructor = "PluginSpec"
key = "name"

[[registries]]
name = "exporter"
protocol = "Exporter"
key = "format"
"""

CONFIG = f'[docs]\nscope = ["README.md"]\n\n{REGISTRIES}'

SPEC = """\
from dataclasses import dataclass


@dataclass
class PluginSpec:
    name: str
"""

PLUGINS = """\
import os

from .names import SEARCH
from .spec import PluginSpec


def plugin(name):
    return PluginSpec(name=name)


A = PluginSpec(name=SEARCH)
B = plugin("export")
C = PluginSpec(name=f"x-{os.getpid()}")
D = PluginSpec(name=os.environ["N"])
REGISTRY = [A, B]
"""

EXPORT = """\
from typing import Protocol


class Exporter(Protocol):
    format: str

    def export(self, data: str) -> str: ...


class CsvExporter:
    format = "csv"

    def export(self, data: str) -> str:
        return data


class Odd:
    format = "odd"

    @some_decorator
    def export(self, data: str) -> str:
        return data


EXPORTERS = [CsvExporter()]
"""

REPO = {
    ".stack-intel/config.toml": CONFIG,
    "README.md": "# Fixture\n",
    "pkg/__init__.py": "",
    "pkg/spec.py": SPEC,
    "pkg/names.py": 'SEARCH = "search"\n',
    "pkg/plugins.py": PLUGINS,
    "pkg/export.py": EXPORT,
    "tests/test_plugins.py": 'from pkg.spec import PluginSpec\n\nFAKE = PluginSpec(name="fake")\n',
}

KEYS = {
    "status",
    "query",
    "registry",
    "registries",
    "not_searched",
    "entries",
    "entry_count",
    "unresolved",
    "unresolved_count",
    "suggestions",
    "omitted",
}
ENVELOPE_KEYS = {
    "schema_version",
    "complete",
    "diagnostics",
    "analysis_limitations",
    "analyzer_code_stale",
    "analyzer_code_unconfirmed",
}
UNRESOLVED_D = '  plugin  pkg/plugins.py:14  os.environ["N"]: not a string  PluginSpec(name=os.environ["N"])'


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


def test_with_no_arguments_each_registry_is_one_line_with_its_counts(repo: Path) -> None:
    assert tool_answers.registry_lookup().splitlines() == [
        "Registries (2):",
        "  plugin (constructor PluginSpec, key name): 4 entries, 1 in tests, 1 unresolved",
        "  exporter (protocol Exporter, key format): 1 entry, 0 in tests, 1 unresolved",
        "Pass registry=<name> for its entries, or key=<key> for the entries holding it.",
    ]
    payload = j(tool_answers.registry_lookup(output_format="json"))
    assert set(payload) == KEYS | ENVELOPE_KEYS
    assert (payload["status"], payload["entries"], payload["entry_count"], payload["unresolved_count"]) == (
        "summary",
        [],
        None,
        None,
    )
    assert payload["registries"][0] == {
        "name": "plugin",
        "kind": "constructor",
        "target": {"name": "PluginSpec", "id": "pkg.spec:PluginSpec", "file": "pkg/spec.py", "line": 5},
        "key": "name",
        "entry_count": 4,
        "test_entry_count": 1,
        "unresolved_count": 1,
        "error": None,
        "note": None,
    }


def test_a_registry_alone_lists_its_entries_then_its_unresolved_bindings_tests_last(repo: Path) -> None:
    assert tool_answers.registry_lookup(registry="plugin").splitlines() == [
        "plugin (constructor PluginSpec, key name): 4 entries, 1 in tests, 1 unresolved",
        "Entries (4):",
        '  "search"  pkg/plugins.py:11  A = PluginSpec(…)',
        "    pkg/plugins.py:11  (constant SEARCH  pkg/names.py:1)  name=SEARCH",
        "    wired at pkg/plugins.py:15",
        '  "export"  pkg/plugins.py:12  B = plugin(…)  via plugin() pkg/plugins.py:8',
        "    wired at pkg/plugins.py:15",
        '  pattern "x-{os.getpid()}"  pkg/plugins.py:13  C = PluginSpec(…)',
        '  "fake"  tests/test_plugins.py:3  [test]  FAKE = PluginSpec(…)',
        "Unresolved (1):",
        UNRESOLVED_D.replace("  plugin", "", 1),
    ]
    payload = j(tool_answers.registry_lookup(registry="plugin", output_format="json"))
    assert set(payload) == KEYS | ENVELOPE_KEYS
    assert (payload["status"], payload["registry"], payload["entry_count"]) == ("listing", "plugin", 4)
    assert [r["name"] for r in payload["registries"]] == ["plugin"]
    assert [(e["key"], e["pattern"], e["match"], e["is_test"]) for e in payload["entries"]] == [
        ("search", None, None, False),
        ("export", None, None, False),
        (None, "x-{os.getpid()}", None, False),
        ("fake", None, None, True),
    ]


def test_a_key_answers_its_provider_value_constant_and_wiring(repo: Path) -> None:
    assert tool_answers.registry_lookup(key="search").splitlines() == [
        "Entries (1):",
        '  plugin "search"  pkg/plugins.py:11  A = PluginSpec(…)',
        "    pkg/plugins.py:11  (constant SEARCH  pkg/names.py:1)  name=SEARCH",
        "    wired at pkg/plugins.py:15",
        'Unresolved (1), "search" may be among them:',
        UNRESOLVED_D,
    ]
    payload = j(tool_answers.registry_lookup(key="export", output_format="json"))
    assert set(payload) == KEYS | ENVELOPE_KEYS
    assert payload["status"] == "found"
    assert payload["entries"] == [
        {
            "registry": "plugin",
            "key": "export",
            "pattern": None,
            "match": "exact",
            "is_test": False,
            "provider": {"kind": "call", "name": "plugin", "bound": "B", "file": "pkg/plugins.py", "line": 12},
            "via": [{"name": "plugin", "file": "pkg/plugins.py", "line": 8}],
            "value": {"file": "pkg/plugins.py", "line": 12, "text": '"export"'},
            "constant": None,
            "wiring": [{"file": "pkg/plugins.py", "line": 15, "text": "REGISTRY = [A, B]"}],
            "wiring_count": 1,
        }
    ]


def test_a_key_only_a_pattern_can_spell_is_pattern_only(repo: Path) -> None:
    payload = j(tool_answers.registry_lookup(key="x-12", output_format="json"))
    assert payload["status"] == "pattern_only"
    assert [(e["pattern"], e["match"]) for e in payload["entries"]] == [("x-{os.getpid()}", "pattern")]
    assert tool_answers.registry_lookup(key="x-12").splitlines()[:3] == [
        'No entry holds the key "x-12" exactly; these patterns can spell it.',
        "Entries (1):",
        '  plugin pattern "x-{os.getpid()}"  pkg/plugins.py:13  C = PluginSpec(…)',
    ]
    assert j(tool_answers.registry_lookup(key="x-", output_format="json"))["status"] == "pattern_only", (
        "a hole may be empty"
    )


def test_an_unresolved_binding_whose_key_is_proven_another_is_not_a_candidate(repo: Path) -> None:
    csv = j(tool_answers.registry_lookup(key="csv", registry="exporter", output_format="json"))
    assert (csv["entry_count"], csv["unresolved"], csv["unresolved_count"]) == (1, [], 0)
    assert "Unresolved" not in tool_answers.registry_lookup(key="csv", registry="exporter")
    odd = j(tool_answers.registry_lookup(key="odd", registry="exporter", output_format="json"))
    assert odd["status"] == "not_found"
    assert [(u["text"], u["key"]) for u in odd["unresolved"]] == [("class Odd", "odd")]


def test_an_unknown_key_gets_close_keys_and_may_be_among_the_unresolved(repo: Path) -> None:
    assert tool_answers.registry_lookup(key="serch").splitlines() == [
        'No entry holds the key "serch".',
        "Did you mean search?",
        'Unresolved (1), "serch" may be among them:',
        UNRESOLVED_D,
    ]
    payload = j(tool_answers.registry_lookup(key="serch", output_format="json"))
    assert set(payload) == KEYS | ENVELOPE_KEYS
    assert (payload["status"], payload["suggestions"], payload["entries"]) == (
        "not_found",
        [{"key": "search", "undecided": False}],
        [],
    )
    assert "Did you mean odd (undecided)?" in tool_answers.registry_lookup(key="odds", registry="exporter")
    odds = j(tool_answers.registry_lookup(key="odds", output_format="json"))
    assert odds["suggestions"] == [{"key": "odd", "undecided": True}]
    assert tool_answers.registry_lookup(key="nothing-like-it", registry="exporter").splitlines() == [
        'No entry holds the key "nothing-like-it" in exporter.'
    ]


def test_a_registry_naming_no_class_says_so_and_the_others_still_answer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    broken = '\n[[registries]]\nname = "lost"\nconstructor = "Missing"\nkey = "name"\n'
    root = write_repo(tmp_path / "repo", {**REPO, ".stack-intel/config.toml": CONFIG + broken})
    serve(root, monkeypatch)
    expected = (
        'lost (constructor Missing, key name): not searched: constructor "Missing" names no class of the repository'
    )
    assert f"  {expected}" in tool_answers.registry_lookup().splitlines()
    assert tool_answers.registry_lookup(registry="lost").splitlines()[0] == expected
    text = tool_answers.registry_lookup(key="search")
    assert text.splitlines()[:2] == [
        'Not searched: lost (constructor "Missing" names no class of the repository)',
        "Entries (1):",
    ]
    assert "incomplete" not in text.lower(), "the first line says what is missing"
    missing = j(tool_answers.registry_lookup(key="nope", output_format="json"))
    assert (missing["status"], missing["complete"]) == ("not_found", False)
    assert missing["not_searched"] == [
        {"name": "lost", "error": 'constructor "Missing" names no class of the repository'}
    ]
    assert j(tool_answers.registry_lookup(key="nope", registry="plugin", output_format="json"))["complete"] is True
    payload = j(tool_answers.registry_lookup(output_format="json"))
    assert payload["registries"][2]["target"] is None
    assert payload["registries"][2]["error"] == 'constructor "Missing" names no class of the repository'


def test_without_registries_the_tool_is_not_configured(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = write_repo(tmp_path / "repo", {**REPO, ".stack-intel/config.toml": '[docs]\nscope = ["README.md"]\n'})
    serve(root, monkeypatch)
    reply = tool_answers.registry_lookup(key="search", registry="plugin", output_format="json")
    assert isinstance(reply, tool_answers.ErrorText)
    payload = j(reply)
    assert (payload["error"], payload["tables"]) == ("not_configured", ["registries"])
    assert payload["message"].startswith("registry_lookup needs the [[registries]] table")


def test_an_unknown_registry_is_refused_with_the_configured_names(repo: Path) -> None:
    reply = tool_answers.registry_lookup(registry="plugins", output_format="json")
    assert isinstance(reply, tool_answers.ErrorText)
    payload = j(reply)
    assert (payload["error"], payload["argument"], payload["allowed"]) == (
        "invalid_argument",
        "registry",
        ["plugin", "exporter"],
    )


LONG = "quite_" * 12


def crowded() -> dict[str, str]:
    """Ninety entries and ninety unresolved bindings, with long names and long reasons."""
    calls = "\n".join(f'{LONG}{i:02} = PluginSpec(name="{LONG}{i:02}")' for i in range(90))
    lost = "\n".join(f"{LONG}lost{i:02} = PluginSpec(name=os.environ['{LONG}{i:02}'])" for i in range(90))
    wiring = f"ALL = [{', '.join(f'{LONG}{i:02}' for i in range(90))}]\nMORE = ALL\n"
    many = f"import os\n\nfrom .spec import PluginSpec\n\n{calls}\n{lost}\n{wiring}"
    return {**REPO, "pkg/many.py": many}


def test_two_full_lists_with_long_rows_stay_within_the_budget(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    serve(write_repo(tmp_path / "repo", crowded()), monkeypatch)
    text = tool_answers.registry_lookup(registry="plugin")
    assert len(text) <= tool_answers.TEXT_BUDGETS["registry_lookup"], len(text)
    lines = text.splitlines()
    assert all(len(line) <= 300 for line in lines)
    unresolved = next(i for i, line in enumerate(lines) if line.startswith("Unresolved ("))
    shown = sum(1 for line in lines[:unresolved] if line.startswith('  "'))
    lost = sum(1 for line in lines[unresolved:] if line.startswith("  pkg/many.py"))
    assert lines[unresolved - 1] == f"  … {94 - shown} more entries; pass limit=94 (or null) to see all"
    assert lines[-1] == f"  … {91 - lost} more unresolved bindings; pass limit=91 (or null) to see all"
    assert shown >= 1
    assert lost >= 1

    payload = j(tool_answers.registry_lookup(registry="plugin", output_format="json"))
    assert (len(payload["entries"]), payload["entry_count"]) == (50, 94)
    assert (len(payload["unresolved"]), payload["unresolved_count"], payload["omitted"]) == (50, 91, 85)
    everything = tool_answers.registry_lookup(registry="plugin", limit=None).splitlines()
    assert sum(1 for line in everything if line.startswith('  "')) == 93
    assert "  … 92 more entries; pass limit=94 (or null) to see all" in (
        tool_answers.registry_lookup(registry="plugin", limit=2)
    )


@pytest.mark.parametrize(
    ("arguments", "argument"),
    [({"key": " "}, "key"), ({"registry": ""}, "registry"), ({"limit": -1}, "limit")],
)
def test_invalid_arguments_are_refused(repo: Path, arguments: dict[str, Any], argument: str) -> None:
    reply = tool_answers.registry_lookup(**arguments, output_format="json")
    assert isinstance(reply, tool_answers.ErrorText)
    assert (j(reply)["error"], j(reply)["argument"]) == ("invalid_argument", argument)


def test_an_old_interpreter_is_refused(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = write_repo(tmp_path / "repo", {**REPO, ".python-version": "3.14\n"})
    serve(root, monkeypatch, version_info=(3, 12))
    assert j(tool_answers.registry_lookup(key="search", output_format="json"))["error"] == "runtime_incompatible"


def test_the_command_prints_the_reply_and_exits_0_or_2_for_an_error_body(
    repo: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(tool_answers, "runtime", None)
    assert cli.main(["registry-lookup", "--key", "search", "--repo-root", str(repo)]) == 0
    assert capsys.readouterr().out.startswith('Entries (1):\n  plugin "search"')
    assert cli.main(["registry-lookup", "--json", "--repo-root", str(repo)]) == 0
    assert j(capsys.readouterr().out)["status"] == "summary"
    assert cli.main(["registry-lookup", "--key", "nope", "--repo-root", str(repo)]) == 0
    assert capsys.readouterr().out.startswith('No entry holds the key "nope".')
    assert cli.main(["registry-lookup", "--registry", "nope", "--repo-root", str(repo)]) == 2
    assert "Invalid registry" in capsys.readouterr().out


def test_a_long_row_keeps_its_places_key_and_reason_and_cuts_the_source_text() -> None:
    registry = RegistryConfig("plugin", "constructor", "PluginSpec", "name")
    long = "x" * 400
    entry = registries.Entry(
        "plugin",
        "search",
        None,
        False,
        registries.Provider("call", f"PluginSpec{long}", "pkg/a.py", 3, f"BOUND{long}"),
        (),
        registries.Place("pkg/a.py", 4, f"name={long}"),
        registries.Constant("SEARCH", "pkg/names.py", 1),
        (),
        0,
    )
    rows = (
        registries.Unresolved("plugin", "pkg/b.py", 9, f"PluginSpec({long})", "a reason", True, "odd"),
        registries.Unresolved("plugin", "pkg/unread.py", 0, "", "PluginSpec may be called there", False),
    )
    resolved = registries.Resolved(registries.Checked(registry, 1, None), (entry,), rows)
    answer = queries.registry_lookup(None, "plugin", registries.Answer((resolved,), ()), limit=50)
    lines = presenters.registry_lookup(answer, budget=4_000).text.splitlines()
    assert all(len(line) <= 300 for line in lines)
    head, value, unread, cut = lines[2], lines[3], lines[5], lines[6]
    assert head.startswith('  "search"  pkg/a.py:3  BOUNDxxx')
    assert head.endswith("…")
    assert value.startswith("    pkg/a.py:4  (constant SEARCH  pkg/names.py:1)  name=xxx")
    assert value.endswith("…")
    assert cut.startswith('  pkg/b.py:9  key "odd"  [test]  a reason  PluginSpec(xxx')
    assert cut.endswith("…")
    assert unread == "  pkg/unread.py  PluginSpec may be called there"
