"""``doc-impact --fail-on-broken``: a broken name on a line the change wrote is listed and does not fail."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest
from fixture_repo import git_init, hermetic_git

from stack_intel import cli

pytestmark = pytest.mark.os_dependent

CONFIG = """\
[backend]
root = "backend"
package = "svc"
app = "svc.main:app"

[docs]
scope = ["docs/**/*.md", "AGENTS.md"]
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


def paint_shade():
    return "shade"
"""

MAKEFILE = "build:\n\techo build\n\npolish:\n\techo polish\n"

# Each name resolves at the base and breaks with the change beside it: the sentence, the file and its new text
# (None deletes it).
NAMES: dict[str, tuple[str, str, str | None]] = {
    "path": ("See `backend/svc/wires.py`.", "backend/svc/wires.py", None),
    "symbol": (
        "`Lamp.dim` lowers the light.",
        "backend/svc/models.py",
        MODELS.replace("    def dim(self):\n        return 2\n\n", ""),
    ),
    "route": (
        "`POST /api/lamps/{id}/blink` blinks one.",
        "backend/svc/main.py",
        MAIN.replace('\n\n@app.post("/api/lamps/{id}/blink")\ndef blink_lamp(id: int):\n    return id\n', ""),
    ),
    "command": ("Run `make polish` after.", "Makefile", "build:\n\techo build\n"),
    "file_claim": (
        "`paint_shade` lives in `backend/svc/models.py`.",
        "backend/svc/models.py",
        MODELS.replace('def paint_shade():\n    return "shade"\n', ""),
    ),
}

FIRST = "Lamps and their wiring."
LAST = "Ask before changing the shade."

# Neither is a name, so each fails on a line the change wrote too.
NOT_NAMES = {
    "link": "[the plan](plan.md) says more.",
    "anchor": "[the steps](guide.md#no-such-step) say more.",
    "own anchor": "[above](#no-such-step) says more.",
}

SPARED = "Does not fail: this change wrote the line"


def _git(repo: Path, *args: str) -> None:
    subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True)


def _put(repo: Path, rel: str, text: str | None) -> None:
    path = repo / rel
    if text is None:
        path.unlink()
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _commit(repo: Path) -> None:
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "c")


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    hermetic_git(monkeypatch, tmp_path / "home")
    root = git_init(tmp_path / "repo")
    _put(root, ".stack-intel/config.toml", CONFIG)
    _put(root, "backend/svc/__init__.py", "")
    _put(root, "backend/svc/main.py", MAIN)
    _put(root, "backend/svc/models.py", MODELS)
    _put(root, "backend/svc/wires.py", 'def paint_shade():\n    return "wire"\n')
    _put(root, "Makefile", MAKEFILE)
    _put(root, "docs/guide.md", "# Guide\n\nNothing here.\n")
    _commit(root)
    return root


def _page(*sentences: str) -> str:
    return "\n\n".join(("# Lamps", FIRST, *sentences, LAST)) + "\n"


def _base(repo: Path, doc: str, *sentences: str) -> None:
    _put(repo, doc, _page(*sentences))
    _commit(repo)


def _impact(repo: Path, capsys: pytest.CaptureFixture[str], *args: str) -> tuple[int, str]:
    capsys.readouterr()
    code = cli.main(["doc-impact", "--repo-root", str(repo), *args])
    return code, capsys.readouterr().out


SCOPES = ("worktree", "staged", "base")


def _scoped(repo: Path, scope: str) -> list[str]:
    """The arguments of ``scope``, after the change is staged or committed for it."""
    if scope == "worktree":
        return []
    if scope == "staged":
        _git(repo, "add", "-A")
        return ["--staged"]
    _commit(repo)
    return ["--base", "HEAD~1"]


@pytest.mark.parametrize("scope", SCOPES)
@pytest.mark.parametrize("doc", ["docs/lamps.md", "AGENTS.md"])
# A file claim is broken only as new text, so no unchanged line holds a broken one.
@pytest.mark.parametrize("kind", [kind for kind in NAMES if kind != "file_claim"])
def test_a_broken_name_fails_on_a_line_the_change_left_alone_only(
    repo: Path, capsys: pytest.CaptureFixture[str], kind: str, doc: str, scope: str
) -> None:
    sentence, file, text = NAMES[kind]
    _base(repo, doc, sentence)
    _put(repo, file, text)
    args = _scoped(repo, scope)
    code, out = _impact(repo, capsys, "--fail-on-broken", *args)
    assert (code, out.count("\n"), SPARED in out) == (1, 1, False), out

    _put(repo, doc, _page(f"{sentence} Also today."))
    if scope == "staged":
        _git(repo, "add", "-A")
    elif scope == "base":
        _commit(repo)
        args = ["--base", "HEAD~2"]
    code, out = _impact(repo, capsys, "--fail-on-broken", *args)
    (line,) = out.splitlines()
    assert line.startswith(f"{doc}:5: broken: ")
    assert line.endswith(f". {SPARED}")
    assert code == 0


@pytest.mark.parametrize("scope", SCOPES)
@pytest.mark.parametrize("kind", NAMES)
def test_a_new_sentence_about_something_the_change_removed_does_not_fail(
    repo: Path, capsys: pytest.CaptureFixture[str], kind: str, scope: str
) -> None:
    sentence, file, text = NAMES[kind]
    _base(repo, "docs/lamps.md")
    _put(repo, file, text)
    _put(repo, "docs/lamps.md", _page(f"Read this: {sentence}"))
    code, out = _impact(repo, capsys, "--fail-on-broken", *_scoped(repo, scope))
    assert SPARED in out, out
    assert code == 0


@pytest.mark.parametrize("scope", SCOPES)
@pytest.mark.parametrize("kind", NOT_NAMES)
def test_a_broken_link_or_anchor_fails_on_a_line_the_change_wrote(
    repo: Path, capsys: pytest.CaptureFixture[str], kind: str, scope: str
) -> None:
    _base(repo, "docs/lamps.md")
    _put(repo, "docs/lamps.md", _page(NOT_NAMES[kind]))
    code, out = _impact(repo, capsys, "--fail-on-broken", *_scoped(repo, scope))
    (line,) = out.splitlines()
    assert SPARED not in line
    assert code == 1


DIM = NAMES["symbol"][0]
# What the change does to a doc whose line 5 holds the broken name and line 7 the sentence after it, and whether
# the name is then on a line git shows as written.
PLACES: dict[str, tuple[str, bool]] = {
    "untouched": (_page(DIM, "Then rest."), False),
    "other lines rewritten": (_page(DIM, "Then sleep.").replace(FIRST, "Lamps."), False),
    "lines added above": (_page(DIM, "Then rest.").replace(FIRST, f"{FIRST}\n\nAlso bulbs."), False),
    "another line moved past it": (_page(DIM, "Then rest.").replace(f"{FIRST}\n\n", "") + f"\n{FIRST}\n", False),
    "moved": (_page(DIM, "Then rest.").replace(f"{DIM}\n\n", "").replace(LAST, f"{LAST}\n\n{DIM}"), True),
    "indented": (_page(f"  {DIM}", "Then rest."), True),
    "made a list item": (_page(f"- {DIM}", "Then rest."), True),
    "trailing space": (_page(f"{DIM} ", "Then rest."), True),
    "windows line ends": (_page(DIM, "Then rest.").replace("\n", "\r\n"), True),
}


@pytest.mark.parametrize("scope", SCOPES)
@pytest.mark.parametrize("place", PLACES)
def test_what_git_shows_as_added_is_what_the_change_wrote(
    repo: Path, capsys: pytest.CaptureFixture[str], place: str, scope: str
) -> None:
    text, written = PLACES[place]
    _base(repo, "docs/lamps.md", DIM, "Then rest.")
    _put(repo, "backend/svc/models.py", NAMES["symbol"][2])
    (repo / "docs/lamps.md").write_bytes(text.encode())
    code, out = _impact(repo, capsys, "--fail-on-broken", *_scoped(repo, scope))
    assert "`Lamp.dim`" in out, out
    assert (code, SPARED in out) == ((0, True) if written else (1, False)), out


@pytest.mark.parametrize("scope", SCOPES)
def test_an_unchanged_line_of_a_renamed_doc_still_fails(
    repo: Path, capsys: pytest.CaptureFixture[str], scope: str
) -> None:
    _base(repo, "docs/lamps.md", DIM)
    _put(repo, "backend/svc/models.py", NAMES["symbol"][2])
    (repo / "docs/lamps.md").rename(repo / "docs/lights.md")
    code, out = _impact(repo, capsys, "--fail-on-broken", *_scoped(repo, scope))
    assert out.startswith("docs/lights.md:5: broken: "), out
    assert SPARED not in out
    assert code == 1


def test_a_name_in_a_new_doc_does_not_fail(repo: Path, capsys: pytest.CaptureFixture[str]) -> None:
    _put(repo, "docs/new.md", _page("`Lamp.glow` is not here."))
    code, out = _impact(repo, capsys, "--fail-on-broken")
    assert SPARED in out, out
    assert code == 0


@pytest.mark.parametrize("scope", SCOPES)
def test_the_hunk_settings_of_the_user_write_no_line(
    repo: Path, capsys: pytest.CaptureFixture[str], scope: str
) -> None:
    _base(repo, "docs/lamps.md", DIM, "Then rest.")
    _git(repo, "config", "diff.interHunkContext", "9")
    _put(repo, "backend/svc/models.py", NAMES["symbol"][2])
    _put(repo, "docs/lamps.md", _page(DIM, "Then sleep.").replace(FIRST, "Lamps."))
    code, out = _impact(repo, capsys, "--fail-on-broken", *_scoped(repo, scope))
    assert SPARED not in out, out
    assert code == 1


def test_one_that_fails_is_listed_before_those_that_do_not(repo: Path, capsys: pytest.CaptureFixture[str]) -> None:
    spared = [f"`Lamp.glow{n}` is new." for n in range(25)]
    _base(repo, "docs/lamps.md", DIM)
    _base(repo, "docs/a.md")
    _put(repo, "backend/svc/models.py", NAMES["symbol"][2])
    _put(repo, "docs/a.md", _page(*spared))
    code, out = _impact(repo, capsys, "--fail-on-broken")
    assert out.startswith("docs/lamps.md:5: broken: "), out
    assert code == 1


def test_the_json_and_markdown_say_which_impacts_fail(repo: Path, capsys: pytest.CaptureFixture[str]) -> None:
    _base(repo, "docs/lamps.md", DIM)
    _put(repo, "backend/svc/models.py", NAMES["symbol"][2])
    _put(repo, "docs/new.md", _page("`Lamp.glow` is not here."))
    document = json.loads(_impact(repo, capsys, "--fail-on-broken", "--json")[1])
    assert [(i["doc"], i["class"], i["fails"]) for i in document["impacts"]] == [
        ("docs/lamps.md", "broken", True),
        ("docs/new.md", "broken", False),
    ]
    table = _impact(repo, capsys, "--fail-on-broken", "--format", "markdown")[1].splitlines()
    assert [SPARED.replace("Does", "does") in row for row in table[-2:]] == [False, True]


def test_without_the_flag_no_line_speaks_of_failing(repo: Path, capsys: pytest.CaptureFixture[str]) -> None:
    _put(repo, "docs/new.md", _page("`Lamp.glow` is not here."))
    for args in (("--format", "text"), ("--format", "markdown")):
        code, out = _impact(repo, capsys, *args)
        assert "Lamp.glow" in out
        assert "not fail" not in out
        assert code == 0


def _hook(command: str) -> str:
    return json.dumps({"hooks": {"Stop": [{"hooks": [{"type": "command", "command": command}]}]}}, indent=2) + "\n"


def _server(script: str) -> str:
    return json.dumps({"mcpServers": {"lamps": {"command": script}}}, indent=2) + "\n"


# A file an agent runs, or reads its permissions from, and what it holds of a script or a target that is not there.
CONFIGS = {
    "a server": (".mcp.json", _server("${CLAUDE_PROJECT_DIR}/tools/missing.sh")),
    "a Copilot server": (".github/mcp.json", _server("${workspaceFolder}/tools/missing.sh")),
    "a VS Code server": (
        ".vscode/mcp.json",
        _server("${workspaceFolder}/tools/missing.sh").replace("mcpServers", "servers"),
    ),
    "a hook": (".claude/settings.json", _hook("$CLAUDE_PROJECT_DIR/tools/missing.sh")),
    "a hooks folder": (".github/hooks/lamps.json", _hook("$CLAUDE_PROJECT_DIR/tools/missing.sh")),
    "an allowed command": (".claude/settings.json", '{"permissions": {"allow": ["Bash(make shine)"]}}\n'),
}


@pytest.mark.parametrize("scope", SCOPES)
@pytest.mark.parametrize("config", CONFIGS)
def test_a_name_in_a_config_an_agent_runs_fails_on_a_line_the_change_wrote(
    repo: Path, capsys: pytest.CaptureFixture[str], config: str, scope: str
) -> None:
    file, text = CONFIGS[config]
    _put(repo, file, text)
    code, out = _impact(repo, capsys, "--fail-on-broken", *_scoped(repo, scope))
    (line,) = out.splitlines()
    assert line.startswith(f"{file}:"), out
    assert ": broken: " in line
    assert SPARED not in line
    assert code == 1


@pytest.mark.parametrize("config", ["a hook", "an allowed command"])
def test_prose_that_held_the_text_does_not_excuse_a_config(
    repo: Path, capsys: pytest.CaptureFixture[str], config: str
) -> None:
    """Both docs fail at the base already: the prose stays as it was, the config is new."""
    file, text = CONFIGS[config]
    _base(repo, "docs/lamps.md", "Run `make shine`, or `$CLAUDE_PROJECT_DIR/tools/missing.sh`.")
    _put(repo, file, text)
    code, out = _impact(repo, capsys, "--fail-on-broken")
    assert [line.split(":")[0] for line in out.splitlines()] == [file], out
    assert code == 1


@pytest.mark.parametrize("config", CONFIGS)
def test_a_config_line_that_failed_at_the_base_is_not_broken_when_rewritten(
    repo: Path, capsys: pytest.CaptureFixture[str], config: str
) -> None:
    file, text = CONFIGS[config]
    _put(repo, file, text)
    _commit(repo)
    _put(repo, file, text.replace("\n", "\n\n", 1).replace('"', ' "', 1))
    assert _impact(repo, capsys, "--fail-on-broken") == (0, "")


@pytest.mark.parametrize("copy", [".vscode/mcp.json", ".github/hooks/lamps.json"])
def test_a_config_that_copies_what_another_held_does_not_fail(
    repo: Path, capsys: pytest.CaptureFixture[str], copy: str
) -> None:
    script = "${workspaceFolder}/tools/missing.sh"
    _put(repo, ".mcp.json", _server(script))
    _commit(repo)
    _put(repo, copy, _server(script).replace("mcpServers", "servers") if "mcp" in copy else _hook(script))
    assert _impact(repo, capsys, "--fail-on-broken") == (0, "")


# The sentence about what our side removed, and who wrote it in a merge: the branches merged, each with a doc, and
# whether our side renamed the doc the last one edits (git's octopus strategy merges no rename).
MERGES = {
    "one branch": (("theirs",), False),
    "the second branch of an octopus": (("first", "theirs"), False),
    "a doc we renamed": (("theirs",), True),
}
GONE = "See `backend/svc/wires.py`."


def _merging(repo: Path, branches: tuple[str, ...], renamed: bool, sentence: str) -> str:
    """Our side removed the file the last of ``branches`` writes ``sentence`` about; a merge of them waits.
    With ``renamed`` that branch edits a doc our side renamed. The doc the sentence ends up in.
    """
    if renamed:
        _base(repo, f"docs/{branches[-1]}.md")
    doc = "docs/ours.md" if renamed else f"docs/{branches[-1]}.md"
    ours = subprocess.run(
        ["git", "branch", "--show-current"], cwd=repo, check=True, capture_output=True, text=True
    ).stdout.strip()
    for branch in branches:
        _git(repo, "checkout", "-q", "-b", branch, ours)
        _put(repo, f"docs/{branch}.md", _page(sentence if branch == branches[-1] else FIRST))
        _commit(repo)
    _git(repo, "checkout", "-q", ours)
    _put(repo, "backend/svc/wires.py", None)
    if renamed:
        _git(repo, "mv", f"docs/{branches[-1]}.md", doc)
    _commit(repo)
    _git(repo, "merge", "-q", "--no-commit", "--no-ff", *branches)
    return doc


@pytest.mark.parametrize("scope", ["worktree", "staged"])
@pytest.mark.parametrize("merge", MERGES)
def test_a_line_the_other_side_of_a_merge_wrote_fails(
    repo: Path, capsys: pytest.CaptureFixture[str], merge: str, scope: str
) -> None:
    doc = _merging(repo, *MERGES[merge], sentence=GONE)
    code, out = _impact(repo, capsys, "--fail-on-broken", *(["--staged"] if scope == "staged" else []))
    (line,) = out.splitlines()
    assert line.startswith(f"{doc}:5: broken: ")
    assert SPARED not in line
    assert code == 1


@pytest.mark.parametrize("scope", ["worktree", "staged"])
@pytest.mark.parametrize("merge", MERGES)
def test_a_line_written_while_merging_does_not_fail(
    repo: Path, capsys: pytest.CaptureFixture[str], merge: str, scope: str
) -> None:
    doc = _merging(repo, *MERGES[merge], sentence="Nothing about it.")
    _put(repo, doc, _page(f"Read this: {GONE}"))
    if scope == "staged":
        _git(repo, "add", "-A")
    code, out = _impact(repo, capsys, "--fail-on-broken", *(["--staged"] if scope == "staged" else []))
    assert SPARED in out, out
    assert code == 0


@pytest.mark.parametrize("scope", SCOPES)
def test_a_doc_linked_to_a_written_doc_does_not_fail_either(
    repo: Path, capsys: pytest.CaptureFixture[str], scope: str
) -> None:
    _put(repo, "AGENTS.md", _page())
    (repo / "CLAUDE.md").symlink_to("AGENTS.md")
    _commit(repo)
    _put(repo, "backend/svc/wires.py", None)
    _put(repo, "AGENTS.md", _page(GONE))
    code, out = _impact(repo, capsys, "--fail-on-broken", *_scoped(repo, scope))
    assert [(line.split(":")[0], SPARED in line) for line in out.splitlines()] == [
        ("AGENTS.md", True),
        ("CLAUDE.md", True),
    ], out
    assert code == 0


SKILLS_CHECKED = """
[agents]
skill_dirs = ["tools/skills"]

[[docs.rules]]
paths = [".claude/skills/**", "tools/skills/**"]
checks = ["commands"]
reason = "these skills describe this project"
"""


@pytest.mark.parametrize(
    ("file", "sentence", "fails"),
    [
        (".claude/commands/lamps.md", "- State: !`make polish`", True),
        (".claude/skills/lamps/SKILL.md", "!`make polish`", True),
        ("tools/skills/lamps/SKILL.md", "!`make polish`", True),
        (".claude/commands/lamps.md", "Run `make polish` first.", False),
        (".claude/commands/lamps.md", "Not!`make polish`", False),
        ("docs/lamps.md", "- State: !`make polish`", False),
    ],
    ids=[
        "a command",
        "a checked skill",
        "a checked skill of a configured root",
        "a span that is read",
        "no run without a space",
        "no command file",
    ],
)
def test_a_span_a_slash_command_runs_fails_on_a_written_line(
    repo: Path, capsys: pytest.CaptureFixture[str], file: str, sentence: str, fails: bool
) -> None:
    _put(repo, ".stack-intel/config.toml", CONFIG + SKILLS_CHECKED)
    _put(repo, "Makefile", "build:\n\techo build\n")
    _put(repo, file, _page(sentence))
    code, out = _impact(repo, capsys, "--fail-on-broken")
    assert (code, SPARED in out) == (int(fails), not fails), out


def test_the_context_a_user_asks_of_git_writes_no_line(
    repo: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    _base(repo, "docs/lamps.md", GONE)
    _put(repo, "backend/svc/wires.py", None)
    _put(repo, "docs/lamps.md", _page(GONE).replace(LAST, "Ask again."))
    monkeypatch.setenv("GIT_DIFF_OPTS", "--unified=10")
    code, out = _impact(repo, capsys, "--fail-on-broken")
    assert (code, SPARED in out) == (1, False), out


def test_a_low_rename_limit_makes_no_renamed_doc_new(repo: Path, capsys: pytest.CaptureFixture[str]) -> None:
    docs = ("docs/lamps.md", "docs/shades.md")
    for doc in docs:
        _put(repo, doc, _page(GONE, f"This one is {doc}."))
    _commit(repo)
    _git(repo, "config", "diff.renameLimit", "1")
    _put(repo, "backend/svc/wires.py", None)
    for doc in docs:
        _git(repo, "mv", doc, doc.replace(".md", "-new.md"))
        _put(repo, doc.replace(".md", "-new.md"), _page(GONE, f"This one is {doc}.", "And more."))
    _git(repo, "add", "-A")
    code, out = _impact(repo, capsys, "--fail-on-broken", "--staged")
    assert (code, out.count("\n"), SPARED in out) == (1, 2, False), out
