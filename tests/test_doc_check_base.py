"""``doc-check --base``: the findings a change brought fail it, the base's are one counted line."""

from __future__ import annotations

import json
import subprocess
import sys
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import pytest
from fixture_repo import git_init, hermetic_git

import stack_intel
from stack_intel import cli, ts_bridge

pytestmark = pytest.mark.os_dependent

CONFIG = """\
[backend]
root = "backend"
package = "svc"
app = "svc.main:app"

[docs]
scope = ["docs/**/*.md", "AGENTS.md"]

[docs.reachability]
root = "AGENTS.md"
include = ["docs/**/*.md"]
"""

MAIN = """\
from fastapi import FastAPI

app = FastAPI()


@app.get("/api/lamps")
def list_lamps():
    return []


@app.post("/api/lamps/{id}/blink")
def blink_lamp(id: int):
    return id
"""

MODELS = """\
class Lamp:
    def switch(self):
        return 1

    def dim(self):
        return 2
"""

MAKEFILE = "build:\n\techo build\n\npolish:\n\techo polish\n"
AGENTS = "# Agents\n\nRead [the lamps](docs/lamps.md).\n"


def _page(*sentences: str) -> str:
    return "\n\n".join(("# Lamps", "Lamps and their wiring.", *sentences, "Ask before changing the shade.")) + "\n"


FILES: dict[str, str] = {
    ".stack-intel/config.toml": CONFIG,
    "backend/svc/__init__.py": "",
    "backend/svc/main.py": MAIN,
    "backend/svc/models.py": MODELS,
    "backend/svc/wires.py": "WIRES = 2\n",
    "Makefile": MAKEFILE,
    "AGENTS.md": AGENTS,
    "docs/lamps.md": _page(),
}

# Each name resolves in `FILES` and breaks with the change beside it: the sentence, the file and its new text
# (None deletes it).
NAMES: dict[str, tuple[str, str, str | None]] = {
    "path": ("See `backend/svc/wires.py`.", "backend/svc/wires.py", None),
    "symbol": (
        "`Lamp.dim` lowers the light.",
        "backend/svc/models.py",
        MODELS.replace("\n    def dim(self):\n        return 2\n", ""),
    ),
    "route": (
        "`POST /api/lamps/{id}/blink` blinks one.",
        "backend/svc/main.py",
        MAIN.replace('\n\n@app.post("/api/lamps/{id}/blink")\ndef blink_lamp(id: int):\n    return id\n', ""),
    ),
    "command": ("Run `make polish` after.", "Makefile", "build:\n\techo build\n"),
    "file claim": (
        "`dim` lives in `backend/svc/models.py`.",
        "backend/svc/models.py",
        MODELS.replace("\n    def dim(self):\n        return 2\n", ""),
    ),
}

SERVER = '{"mcpServers": {"lamps": {"command": "${CLAUDE_PROJECT_DIR}/tools/missing.sh"}}}\n'
IGNORE = '\n[[docs.ignore]]\nfile = "docs/lamps.md"\nkind = "path"\ntext = "backend/svc/unused.py"\nreason = "none"\n'
# One fault of each kind, as the files that bring it into `FILES`, and whether a change that brings it fails.
FAULTS: dict[str, tuple[dict[str, str], bool]] = {
    "link": ({"docs/lamps.md": _page("[the plan](plan.md) says more.")}, True),
    "anchor": ({"docs/lamps.md": _page("[above](#no-such-step) says more.")}, True),
    "orphan": ({"docs/alone.md": "# Alone\n"}, True),
    "region": ({"docs/lamps.md": _page("<!-- stack-intel:begin routes -->")}, True),
    "ignore": ({".stack-intel/config.toml": CONFIG + IGNORE}, True),
    "rule glob": ({".claude/rules/lamps.md": '---\npaths: "shades/**"\n---\nRules.\n'}, True),
    "server script": ({".mcp.json": SERVER}, True),
    "allowed command": ({".claude/settings.json": '{"permissions": {"allow": ["Bash(make shine)"]}}\n'}, True),
    "applyTo glob": ({".github/instructions/lamps.instructions.md": '---\napplyTo: "shades/**"\n---\nUse.\n'}, False),
    "path": ({"docs/lamps.md": _page("See `backend/svc/never.py`.")}, False),
    "symbol": ({"docs/lamps.md": _page("`Lamp.glow` is new.")}, False),
    "route": ({"docs/lamps.md": _page("`GET /api/nowhere` is new.")}, False),
    "command": ({"docs/lamps.md": _page("Run `make shine` after.")}, False),
    "file claim": ({"docs/lamps.md": _page("`blink_lamp` is defined in `backend/svc/models.py`.")}, False),
}


def _git(repo: Path, *args: str) -> str:
    command = ["git", "-c", "protocol.file.allow=always", *args]
    return subprocess.run(command, cwd=repo, check=True, capture_output=True, text=True).stdout.strip()


def _put(repo: Path, files: Mapping[str, str | None]) -> None:
    for rel, text in files.items():
        path = repo / rel
        if text is None:
            path.unlink()
            continue
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")


def _commit(repo: Path, files: Mapping[str, str | None] | None = None) -> str:
    _put(repo, files or {})
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "--allow-empty", "-m", "c")
    return _git(repo, "rev-parse", "HEAD")


@pytest.fixture
def cache(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    hermetic_git(monkeypatch, tmp_path / "home")
    monkeypatch.setenv(ts_bridge.CACHE_ENV, str(tmp_path / "cache"))
    return tmp_path / "cache"


@pytest.fixture
def repo(tmp_path: Path, cache: Path) -> Path:
    root = git_init(tmp_path / "repo")
    _commit(root, FILES)
    return root


def _check(repo: Path, capsys: pytest.CaptureFixture[str], *args: str) -> tuple[int, str, str]:
    capsys.readouterr()
    code = cli.main(["doc-check", "--repo-root", str(repo), *args])
    seen = capsys.readouterr()
    return code, seen.out, seen.err


def _document(repo: Path, capsys: pytest.CaptureFixture[str], *args: str) -> tuple[int, dict[str, Any]]:
    code, out, _ = _check(repo, capsys, "--json", *args)
    return code, json.loads(out)


def test_a_repository_the_change_left_as_broken_as_it_was_passes(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    base = _commit(repo, {"docs/lamps.md": _page("See `backend/svc/never.py`.")})
    moved_down = _page("A line above it.", "See `backend/svc/never.py`.")
    _commit(repo, {"backend/svc/wires.py": "WIRES = 3\n", "docs/lamps.md": moved_down})
    code, out, err = _check(repo, capsys, "--base", "HEAD~1")
    assert (code, out) == (0, "")
    assert f"doc-check: 1 finding was already at {base[:12]}; run doc-check without --base to list it\n" in err
    assert _check(repo, capsys)[0] == 1


@pytest.mark.parametrize("committed", [True, False], ids=["committed", "uncommitted"])
@pytest.mark.parametrize("fault", FAULTS)
def test_what_a_change_brings_fails_by_its_kind(
    repo: Path, capsys: pytest.CaptureFixture[str], fault: str, committed: bool
) -> None:
    files, fails = FAULTS[fault]
    if committed:
        _commit(repo, files)
        args = ["--base", "HEAD~1"]
    else:
        _put(repo, files)
        args = ["--base", "HEAD"]
    plain_code, plain = _document(repo, capsys)
    (only,) = plain["findings"]
    assert (plain_code, plain["base"], plain["older_count"], only["fails"]) == (1, None, None, True)

    code, document = _document(repo, capsys, *args)
    (found,) = document["findings"]
    assert (document["older_count"], found["fails"], code) == (0, fails, int(fails))


RULE = ".claude/rules/lamps.md"


def _rule(frontmatter: str) -> str:
    return f"---\n{frontmatter}\n---\nRules.\n"


def _server(args: str) -> str:
    return f'{{"mcpServers": {{"lamps": {{{args}}}}}}}\n'


def _runs(*commands: str) -> str:
    return _page(*(f"Run `{command}` first." for command in commands))


SCRIPTS = {
    "api/package.json": '{"scripts": {"test": "true"}}',
    "web/package.json": '{"scripts": {"lint": "true"}}',
}
UNLINTED = {"web/package.json": '{"scripts": {"test": "true"}}'}
NOT_CLOSED = "<!-- stack-intel:begin routes -->"
# Two faults under one label of one file: the base, what the change does to it, and whether the new one fails.
SAME_LABEL: dict[str, tuple[dict[str, str], dict[str, str], bool]] = {
    "server name": (
        {".mcp.json": _server('"command": "lamps", "args": "--on"')},
        {".mcp.json": _server('"args": "--on"')},
        True,
    ),
    "frontmatter": ({RULE: _rule('paths: "docs')}, {RULE: _rule("}")}, True),
    "paths": ({RULE: _rule("paths: 5")}, {RULE: _rule('paths: "{a---b,docs}/**"')}, True),
    "marker": (
        {"docs/lamps.md": _page(NOT_CLOSED)},
        {"docs/lamps.md": _page("<!-- stack-intel:end env -->", NOT_CLOSED)},
        True,
    ),
    "command": (
        {
            **SCRIPTS,
            "package.json": SCRIPTS["web/package.json"],
            "docs/lamps.md": _runs("cd api && npm run lint", "npm run lint"),
        },
        {**UNLINTED, "package.json": UNLINTED["web/package.json"]},
        True,
    ),
    # `doc-impact` does not list a script named after `cd` on one line (docs/docs-check.md), so it passes.
    "command after cd": (
        {**SCRIPTS, "docs/lamps.md": _runs("cd api && npm run lint", "cd web && npm run lint")},
        UNLINTED,
        False,
    ),
}


@pytest.mark.parametrize("label", SAME_LABEL)
def test_an_old_fault_does_not_hide_a_new_one_under_the_same_label(
    repo: Path, capsys: pytest.CaptureFixture[str], label: str
) -> None:
    before, change, fails = SAME_LABEL[label]
    _commit(repo, before)
    _, old = _document(repo, capsys)
    (kept,) = old["findings"]
    _commit(repo, change)
    code, document = _document(repo, capsys, "--base", "HEAD~1")
    (found,) = document["findings"]
    assert (found["text"], found["fails"], code) == (kept["text"], fails, int(fails))
    assert document["older_count"] == len(_document(repo, capsys)[1]["findings"]) - 1


STRICT = CONFIG + "\n[agents]\nstrict = true\n"


STRICT = f"{CONFIG}\n[agents]\nstrict = true\n"


def _skill(description: str) -> str:
    return f"---\nname: lamps\ndescription: {description}\n---\n"


@pytest.mark.parametrize(
    ("before", "change"),
    [
        (
            {".stack-intel/config.toml": STRICT, RULE: _rule("x: 1\nx: 2")},
            {RULE: _rule("y: 0\nx: 1\nx: 2")},
        ),
        (
            {"docs/lamps.md": _page(NOT_CLOSED, "<!-- stack-intel:begin env -->")},
            {"docs/lamps.md": _page("A line above them.", NOT_CLOSED, "<!-- stack-intel:begin env -->")},
        ),
        (
            {".stack-intel/config.toml": STRICT, ".agents/skills/lamps/SKILL.md": _skill("a" * 1100)},
            {".agents/skills/lamps/SKILL.md": _skill("a" * 1200)},
        ),
    ],
    ids=["a repeated key", "nested regions", "a description length"],
)
def test_a_fault_whose_message_names_a_line_stays_old_when_it_moves(
    repo: Path, capsys: pytest.CaptureFixture[str], before: dict[str, str], change: dict[str, str]
) -> None:
    _commit(repo, before)
    _commit(repo, change)
    code, document = _document(repo, capsys, "--base", "HEAD~1")
    assert (code, document["findings"]) == (0, [])
    assert document["older_count"] >= 1


def _entry(text: str) -> str:
    return f'\n[[docs.ignore]]\nfile = "docs/lamps.md"\nkind = "path"\ntext = "{text}"\nreason = "none"\n'


@pytest.mark.parametrize("mark", ["", "\ufeff"], ids=["plain", "with a byte-order mark"])
def test_an_unused_ignore_entry_is_old_however_the_config_writes_it(
    repo: Path, capsys: pytest.CaptureFixture[str], mark: str
) -> None:
    _commit(repo, {".stack-intel/config.toml": mark + CONFIG + _entry("src\\\\gone.py") + _entry("src\\u002Flamp.py")})
    _commit(repo)
    code, document = _document(repo, capsys, "--base", "HEAD~1")
    assert (code, document["findings"], document["older_count"]) == (0, [], 2)


def test_a_new_ignore_entry_whose_text_is_part_of_an_old_ones_fails(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    old = CONFIG + _entry("src/old_module.py")
    _commit(repo, {".stack-intel/config.toml": old})
    _commit(repo, {".stack-intel/config.toml": old + _entry("old_module.py")})
    code, document = _document(repo, capsys, "--base", "HEAD~1")
    (found,) = document["findings"]
    assert (found["text"], found["fails"], document["older_count"], code) == ("old_module.py", True, 1, 1)


@pytest.mark.parametrize("added", [True, False], ids=["added by the change", "there before"])
def test_an_ignore_entry_of_a_config_outside_the_project_folder(
    repo: Path, capsys: pytest.CaptureFixture[str], added: bool
) -> None:
    project = repo / "tools/shade"
    shared = '[docs]\nscope = ["*.md"]\n'
    entry = _entry("lost.py").replace("docs/lamps.md", "README.md")
    _commit(repo, {"tools/shade/README.md": "Lamps.\n", "shared.toml": shared + ("" if added else entry)})
    _commit(repo, {"shared.toml": shared + entry})
    code, _, _ = _check(project, capsys, "--config", str(repo / "shared.toml"), "--base", "HEAD~1")
    assert code == int(added)


def test_nothing_that_fails_is_printed_after_what_does_not(repo: Path, capsys: pytest.CaptureFixture[str]) -> None:
    route = '\n\n@app.get("/shade/list")\ndef list_shades():\n    return []\n'
    dim, file, without = NAMES["symbol"]
    _commit(repo, {"backend/svc/main.py": MAIN + route, "docs/lamps.md": _page(dim, "`GET /shade/list` lists them.")})
    rewritten = _page(f"{dim} Still.", "`GET /shade/list` lists them.")
    _commit(repo, {"backend/svc/main.py": MAIN, file: without, "docs/lamps.md": rewritten})
    code, out, _ = _check(repo, capsys, "--base", "HEAD~1")
    lines = out.splitlines()
    assert [(line.split(": ")[1], line.endswith(". Does not fail")) for line in lines] == [
        ("route not found", False),
        ("symbol not found", True),
    ], out
    assert code == 1


@pytest.mark.parametrize("side", ["ours", "theirs"])
def test_what_any_merge_base_had_is_old(repo: Path, capsys: pytest.CaptureFixture[str], side: str) -> None:
    """Two sides that merged each other have two merge bases, each with one of the two faults."""
    first, second = {
        "ours": ("docs/lamps.md", "AGENTS.md"),
        "theirs": ("AGENTS.md", "docs/lamps.md"),
    }[side]
    main_branch = _git(repo, "branch", "--show-current")
    faults = {}
    for branch, doc in (("one", first), ("two", second)):
        _git(repo, "checkout", "-q", "-b", branch, main_branch)
        faults[branch] = _commit(repo, {doc: f"{FILES[doc]}\n[the plan](plan-{branch}.md)\n"})
    _git(repo, "merge", "-q", "--no-ff", "-m", "m", faults["one"])
    _git(repo, "checkout", "-q", "one")
    _git(repo, "merge", "-q", "--no-ff", "-m", "m", faults["two"])
    assert len(_git(repo, "merge-base", "--all", "one", "two").split()) == 2
    code, document = _document(repo, capsys, "--base", "two")
    assert (code, document["findings"], document["older_count"]) == (0, [], 2)


@pytest.mark.parametrize("sides", [("one", "two"), ("two", "one")], ids=["the first", "the second"])
def test_a_break_of_a_line_from_any_merge_base_fails(
    repo: Path, capsys: pytest.CaptureFixture[str], sides: tuple[str, str]
) -> None:
    """Against the merge base that lacks the line, it looks like one the change wrote."""
    writes, idles = sides
    main_branch = _git(repo, "branch", "--show-current")
    tips = {}
    _git(repo, "checkout", "-q", "-b", writes, main_branch)
    tips[writes] = _commit(repo, {"docs/lamps.md": _page("See `backend/svc/wires.py`.")})
    _git(repo, "checkout", "-q", "-b", idles, main_branch)
    tips[idles] = _commit(repo, {"backend/svc/models.py": f"{MODELS}\n"})
    _git(repo, "merge", "-q", "--no-ff", "-m", "m", tips[writes])
    _git(repo, "checkout", "-q", writes)
    _git(repo, "merge", "-q", "--no-ff", "-m", "m", tips[idles])
    _commit(repo, {"backend/svc/wires.py": None})
    code, document = _document(repo, capsys, "--base", idles)
    (found,) = document["findings"]
    assert (found["kind"], found["fails"], code) == ("path", True, 1)


def test_every_finding_the_base_had_is_older(repo: Path, capsys: pytest.CaptureFixture[str]) -> None:
    files: dict[str, str] = {}
    sentences = []
    for changed, _ in FAULTS.values():
        for rel, text in changed.items():
            if rel == "docs/lamps.md":
                sentences.append(text.split("\n\n")[2])
            else:
                files[rel] = text
    # The unclosed region marker goes last, so that it swallows no other sentence.
    sentences.sort(key=lambda sentence: sentence.startswith("<!--"))
    base = _commit(repo, {**files, "docs/lamps.md": _page(*sentences)})
    _commit(repo)
    _, plain = _document(repo, capsys)
    assert plain["finding_count"] == len(FAULTS)

    code, document = _document(repo, capsys, "--base", "HEAD~1")
    assert (code, document["base"], document["older_count"], document["findings"]) == (0, base, len(FAULTS), [])


@pytest.mark.parametrize("rewritten", [False, True], ids=["left alone", "rewritten"])
@pytest.mark.parametrize("name", NAMES)
def test_the_commit_hook_and_the_check_agree_on_a_name(
    repo: Path, capsys: pytest.CaptureFixture[str], name: str, rewritten: bool
) -> None:
    sentence, file, text = NAMES[name]
    _commit(repo, {"docs/lamps.md": _page(sentence)})
    _put(repo, {file: text})
    if rewritten:
        _put(repo, {"docs/lamps.md": _page(f"{sentence} Also today.")})
    _git(repo, "add", "-A")
    hook = cli.main(["doc-impact", "--repo-root", str(repo), "--staged", "--fail-on-broken"])
    code, _, _ = _check(repo, capsys, "--base", "HEAD")
    assert (hook, code) == ((0, 0) if rewritten else (1, 1))


def test_a_claim_about_a_name_the_change_moved_to_another_file_fails(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    sentence, file, without = NAMES["file claim"]
    _commit(repo, {"docs/lamps.md": _page(sentence)})
    _commit(repo, {file: without, "backend/svc/wires.py": "def dim():\n    return 2\n"})
    code, document = _document(repo, capsys, "--base", "HEAD~1")
    (found,) = document["findings"]
    assert (found["kind"], found["fails"], code) == ("file_claim", True, 1)
    assert cli.main(["doc-impact", "--repo-root", str(repo), "--base", "HEAD~1", "--fail-on-broken"]) == 1


@pytest.mark.parametrize(
    "fault", ["link", "anchor", "path", "symbol", "route", "command", "server script", "allowed command"]
)
def test_the_commit_hook_and_the_check_agree_on_new_text(
    repo: Path, capsys: pytest.CaptureFixture[str], fault: str
) -> None:
    files, fails = FAULTS[fault]
    _put(repo, files)
    _git(repo, "add", "-A")
    hook = cli.main(["doc-impact", "--repo-root", str(repo), "--staged", "--fail-on-broken"])
    code, _, _ = _check(repo, capsys, "--base", "HEAD")
    assert (hook, code) == (int(fails), int(fails))


def test_what_fails_is_printed_first_then_what_does_not_and_the_rest_is_counted(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    dim = NAMES["symbol"]
    base = _commit(repo, {"docs/lamps.md": _page(dim[0], "See `backend/svc/never.py`.")})
    _commit(
        repo,
        {
            dim[1]: dim[2],
            "backend/svc/wires.py": None,
            "docs/lamps.md": _page(
                dim[0],
                "See `backend/svc/never.py`.",
                "`backend/svc/wires.py` held the wires.",
                "See `backend/svc/absent.py`.",
                "[the plan](plan.md) says more.",
            ),
        },
    )
    code, out, err = _check(repo, capsys, "--base", "HEAD~1")
    lines = out.splitlines()
    assert [line.split(": ")[0] for line in lines] == ["docs/lamps.md:5", "docs/lamps.md:13", "docs/lamps.md:9"]
    assert [line.endswith(". Does not fail") for line in lines] == [False, False, True]
    assert code == 1
    assert (
        "doc-check: 1 other new finding, with no rename, removal or similar name, does not fail; "
        "run doc-check without --base to list it\n"
    ) in err
    assert f"doc-check: 1 finding was already at {base[:12]}; run doc-check without --base to list it\n" in err


def test_a_clean_repository_looks_up_no_base(
    repo: Path, cache: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    plain = _check(repo, capsys)
    monkeypatch.delattr(stack_intel, "doc_compare", raising=False)
    monkeypatch.setitem(sys.modules, "stack_intel.doc_compare", None)
    assert _check(repo, capsys, "--base", "no-such-branch") == plain
    assert plain[0] == 0
    assert not (cache / "pushed").exists()


def _shallow(repo: Path, tmp_path: Path) -> tuple[Path, str]:
    """A clone that holds the tip of ``repo`` and no commit it shares with its ``side`` branch."""
    _git(repo, "branch", "side")
    _commit(repo)
    clone = tmp_path / "shallow"
    subprocess.run(["git", "clone", "-q", "--depth=1", f"file://{repo}", str(clone)], check=True)
    _git(clone, "fetch", "-q", "--depth=1", "origin", "side")
    return clone, "FETCH_HEAD"


@pytest.mark.parametrize(
    ("rev", "why"),
    [
        ("no-such-branch", "no common commit of 'no-such-branch' and HEAD was found"),
        ("", "no common commit of '' and HEAD was found"),
        ("0" * 40, f"no common commit of '{'0' * 40}' and HEAD was found"),
        ("shallow", "is not in this shallow clone"),
    ],
    ids=["unknown", "empty", "all zeros", "shallow clone"],
)
def test_without_a_base_every_finding_counts_and_the_reason_is_said(
    repo: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str], rev: str, why: str
) -> None:
    _commit(repo, {"docs/lamps.md": _page("See `backend/svc/never.py`.")})
    if rev == "shallow":
        repo, rev = _shallow(repo, tmp_path)
    plain = _check(repo, capsys)
    code, out, err = _check(repo, capsys, "--base", rev)
    assert (code, out) == (1, plain[1])
    assert "already at" not in err
    _, out, json_err = _check(repo, capsys, "--json", "--base", rev)
    document = json.loads(out)
    assert (document["base"], document["older_count"]) == (None, None)
    for said in (err, json_err):
        assert "doc-check: every finding counts: " in said
        assert why in said


def test_a_project_folder_the_base_lacks_counts_every_finding(repo: Path, capsys: pytest.CaptureFixture[str]) -> None:
    project = repo / "tools/shade"
    _commit(repo, {"tools/shade/.stack-intel/config.toml": '[docs]\nscope = ["*.md"]\n'})
    _put(project, {"README.md": "[more](lost.md)\n"})
    code, out, err = _check(project, capsys, "--base", "HEAD~1")
    assert code == 1
    assert "broken link: lost.md" in out
    assert "doc-check: every finding counts: " in err
    assert "tools/shade" in err


def test_a_project_folder_is_compared_with_itself_at_the_base(repo: Path, capsys: pytest.CaptureFixture[str]) -> None:
    project = repo / "tools/shade"
    _commit(
        repo,
        {
            "tools/shade/.stack-intel/config.toml": '[docs]\nscope = ["*.md"]\n',
            "tools/shade/README.md": "[more](lost.md)\n",
        },
    )
    _commit(repo)
    code, out, err = _check(project, capsys, "--base", "HEAD~1")
    assert (code, out) == (0, "")
    assert "1 finding was already at " in err


def test_a_base_without_the_config_is_read_with_the_config_of_the_change(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _commit(repo, {".stack-intel/config.toml": None, "docs/lamps.md": _page("[the plan](plan.md) says more.")})
    _commit(repo, {".stack-intel/config.toml": CONFIG})
    code, out, _ = _check(repo, capsys, "--base", "HEAD~1")
    assert (code, out) == (0, "")


def test_a_config_outside_the_repository_is_read_on_both_sides(
    repo: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config = tmp_path / "outside.toml"
    config.write_text(CONFIG, encoding="utf-8")
    _commit(repo, {".stack-intel/config.toml": None, "docs/lamps.md": _page("[the plan](plan.md) says more.")})
    _commit(repo)
    assert _check(repo, capsys, "--config", str(config), "--base", "HEAD~1")[:2] == (0, "")


@pytest.mark.parametrize("added", [True, False], ids=["added by the change", "there before"])
def test_an_ignore_entry_that_matches_nothing(repo: Path, capsys: pytest.CaptureFixture[str], added: bool) -> None:
    if not added:
        _commit(repo, {".stack-intel/config.toml": CONFIG + IGNORE})
    _commit(repo, {".stack-intel/config.toml": CONFIG + IGNORE})
    code, out, _ = _check(repo, capsys, "--base", "HEAD~1")
    assert (code, "unused ignore entry" in out) == (int(added), added)


def test_a_base_read_incomplete_is_said_and_what_it_did_not_report_counts(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _commit(repo, {".stack-intel/config.toml": '[docs]\nscope = ["guides/**/*.md"]\n'})
    _commit(repo, {"guides/a.md": "[the plan](plan.md)\n"})
    code, out, err = _check(repo, capsys, "--base", "HEAD~1")
    assert code == 1
    assert "guides/a.md:1: broken link" in out
    assert "was read incomplete" in err
    assert "was read incomplete" in _check(repo, capsys, "--json", "--base", "HEAD~1")[2]


def test_the_first_agent_file_is_not_held_to_more_than_a_change_is(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """The base has nothing to check, which is no reason to count every finding."""
    agents_only = CONFIG.partition("[docs]")[0]
    _commit(repo, {".stack-intel/config.toml": agents_only, "AGENTS.md": None})
    _put(repo, {"AGENTS.md": "`Lamp.glow` is new.\n"})
    code, document = _document(repo, capsys, "--base", "HEAD")
    (found,) = document["findings"]
    assert (found["kind"], found["fails"], document["older_count"], code) == ("symbol", False, 0, 0)


def test_the_variables_of_a_git_hook_do_not_reach_the_copy_of_the_base(
    repo: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    _commit(repo, {"docs/lamps.md": _page("See `backend/svc/never.py`.")})
    _commit(repo, {"docs/lamps.md": _page("See `backend/svc/never.py`.", "[the plan](plan.md) says more.")})
    monkeypatch.setenv("GIT_DIR", str(repo / ".git"))
    monkeypatch.setenv("GIT_INDEX_FILE", str(repo / ".git" / "index"))
    code, out, err = _check(repo, capsys, "--base", "HEAD~1")
    assert code == 1
    assert [line.split(": ")[1] for line in out.splitlines()] == ["broken link"]
    assert "1 finding was already at " in err


@pytest.mark.parametrize(
    "args", [["--base", "HEAD", "--pushed"], ["--base", "HEAD", "--files", "AGENTS.md"], ["--base=-x"]]
)
def test_what_base_cannot_be_combined_with_is_a_usage_error(
    repo: Path, capsys: pytest.CaptureFixture[str], args: list[str]
) -> None:
    try:
        code = cli.main(["doc-check", "--repo-root", str(repo), *args])
    except SystemExit as exc:
        code = exc.code
    assert code == 2
    assert "--base" in capsys.readouterr().err
