"""A command answers as in a clone. What the user's excludes files or ``.git/info/exclude`` hide is left out of
every listing, as a clone lacks it, and whether git ignores a path is judged by the repository's ``.gitignore``
files alone.
"""

from __future__ import annotations

import re
import subprocess
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path
from typing import cast

import pytest
from fixture_repo import git_init, hermetic_git, write

from stack_intel import cli, config, git_history, hooks, launcher, pushed_copy, repo_files, repo_wiring, verify

USER_RULES = "new_local.py\nsettings.local.json\nhidden/\nnowhere/\n.cargo/\n!app.log\n"


def _git(repo: Path, *args: str) -> None:
    command = ["git", "-c", "protocol.file.allow=always", *args]
    subprocess.run(command, cwd=repo, check=True, capture_output=True)


def _commit(repo: Path) -> None:
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "c")


def _xdg(root: Path, home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    write(home / ".config" / "git" / "ignore", USER_RULES)


def _home_default(root: Path, home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("XDG_CONFIG_HOME")
    _xdg(root, home, monkeypatch)


def _global_setting(root: Path, home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # Named `.gitignore`, as many users name theirs.
    write(home / ".gitignore", USER_RULES)
    write(home / "gitconfig", "[core]\n\texcludesFile = ~/.gitignore\n")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(home / "gitconfig"))


def _repo_setting(root: Path, home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    write(home / "excludes", USER_RULES)
    _git(root, "config", "core.excludesFile", str(home / "excludes"))


def _info_exclude(root: Path, home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    write(root / ".git" / "info" / "exclude", USER_RULES)


def _nowhere(root: Path, home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    pass


UserRules = Callable[[Path, Path, pytest.MonkeyPatch], None]
FORMS: dict[str, UserRules] = {
    "xdg-excludes": _xdg,
    "home-excludes": _home_default,
    "global-core-excludes-file": _global_setting,
    "repository-core-excludes-file": _repo_setting,
    "info-exclude": _info_exclude,
}


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    hermetic_git(monkeypatch, tmp_path / "home")
    return tmp_path / "home"


@pytest.fixture(params=[_nowhere, *FORMS.values()], ids=["no-user-rules", *FORMS])
def user_rules(request: pytest.FixtureRequest, home: Path, monkeypatch: pytest.MonkeyPatch) -> Callable[[Path], None]:
    form = cast("UserRules", request.param)
    return lambda root: form(root, home, monkeypatch)


@pytest.fixture
def repo(tmp_path: Path, user_rules: Callable[[Path], None]) -> Path:
    root = git_init(tmp_path / "repo")
    write(root / ".gitignore", "*.log\nbuild/\n!keep.log\n")
    write(root / "sub" / ".gitignore", "cache/\n!ok.log\n")
    write(root / "tracked.py", "x = 1\n")
    write(root / "forced.log", "x\n")
    _git(root, "add", "-A")
    _git(root, "add", "-f", "forced.log")
    _git(root, "commit", "-q", "-m", "c")
    for rel in ("new_local.py", "hidden/inside.py", "hidden/app.log", "app.log", "keep.log", "sub/ok.log"):
        write(root / rel, "x = 1\n")
    write(root / "build" / "out.py", "x = 1\n")
    write(root / ".cargo" / "config.toml", '[alias]\nship = "run -p shop"\n')
    user_rules(root)
    return root


UNTRACKED = {".cargo/config.toml", "hidden/inside.py", "keep.log", "new_local.py", "sub/ok.log"}


@pytest.fixture
def listed(user_rules: Callable[[Path], None], request: pytest.FixtureRequest) -> set[str]:
    """The untracked files a listing holds: none the user hides."""
    hides = "no-user-rules" not in request.node.name
    return {"keep.log", "sub/ok.log"} if hides else UNTRACKED


def test_the_listing_leaves_out_what_the_user_hides(repo: Path, listed: set[str]) -> None:
    files = repo_files.list_repo_files(repo)

    assert files.files - files.tracked == listed
    assert "forced.log" in files.tracked


def test_the_changes_of_a_work_tree_leave_out_what_the_user_hides(repo: Path, listed: set[str]) -> None:
    changes = git_history.changed_files(repo, git_history.Scope("base", "HEAD"))

    assert changes is not None
    assert {change.path for change in changes} == listed


def test_the_hooks_leave_out_what_the_user_hides(repo: Path, listed: set[str]) -> None:
    found = hooks._worktree_changes(repo)

    assert found is not None
    assert set(found[1]) == listed


def test_verify_leaves_out_what_the_user_hides(repo: Path, listed: set[str]) -> None:
    assert set(verify.git_python_files(repo)) == {rel for rel in listed if rel.endswith(".py")} | {"tracked.py"}


@pytest.mark.parametrize("present", [False, True], ids=["absent", "present"])
@pytest.mark.parametrize(
    ("folder", "path", "ignored"),
    [
        ("", "settings.local.json", False),
        ("", "new_local.py", False),
        ("", "nowhere/", False),
        ("", "nowhere/x.txt", False),
        # Under a folder the user's rules exclude, the repository's still apply.
        ("", "nowhere/x.log", True),
        ("", "nowhere/keep.log", False),
        ("", "hidden/app.log", True),
        ("", "hidden/inside.py", False),
        ("sub", "nowhere/cache/x", True),
        ("sub", "nowhere/x.txt", False),
        ("sub", "nowhere/ok.log", False),
        # The user's `!app.log` re-includes nothing the repository ignores.
        ("", "app.log", True),
        ("", "keep.log", False),
        ("", "forced.log", False),
        ("", "build/", True),
        ("", "build/gone.py", True),
        ("", "sub/cache/x", True),
        ("", "sub/ok.log", False),
        ("", "tracked.py", False),
        ("", "docs/missing.md", False),
    ],
)
def test_an_asked_path_is_ignored_by_the_repository_s_rules_alone(
    repo: Path, folder: str, path: str, ignored: bool, present: bool
) -> None:
    if present and not path.endswith("/") and not (repo / folder / path).exists():
        write(repo / folder / path, "x\n")
    files = repo_files.list_repo_files(repo / folder)

    assert files.ignored([path]) == ({path} if ignored else set())


def test_a_hidden_path_is_one_any_of_git_s_rules_leaves_out(repo: Path, listed: set[str]) -> None:
    asked = ["new_local.py", "app.log", "keep.log"]

    found = repo_files.list_repo_files(repo).hidden(asked)

    assert found == {"app.log"} | ({"new_local.py"} if "new_local.py" not in listed else set())


@pytest.mark.parametrize("environment", ["env/", ".venv/"])
def test_an_interpreter_linked_into_a_copy_is_as_ignored_as_in_the_work_tree(tmp_path: Path, environment: str) -> None:
    source = git_init(tmp_path / "source")
    write(source / environment / "bin" / "python", "")
    write(source / ".gitignore", f"{environment}\n")
    copy = git_init(tmp_path / "copy")
    write(copy / ".gitignore", f"{environment}\n")
    captured = config.CaptureConfig(python=f"{environment}bin/python")
    backend = config.BackendConfig(
        root="app",
        package=None,
        app="main:app",
        lock=None,
        python_version_file=None,
        capture=captured,
        source="capture",
    )
    configured = config.parse_config('[docs]\nscope = ["docs/**/*.md"]\n', "c.toml", copy / "c.toml")

    pushed_copy.link_interpreter(source, copy, replace(configured, backend=backend))

    files = repo_files.list_repo_files(copy)
    assert (copy / environment.rstrip("/")).is_symlink()
    assert files.files == {".gitignore"}
    assert files.ignored([f"{environment}bin/python"]) == {f"{environment}bin/python"}


CONFIG = """\
[docs]
scope = ["docs/**/*.md"]

[[docs.ignore]]
file = "docs/agents.md"
kind = "path"
text = ".claude/settings.local.json"
reason = "Written on each machine."

[agents]
"""
CLAUDE = "# Shop\n\nRules of your own:\n\n@notes.local.md\n"
# Each file is one the user hides: a clone has none of them.
HIDDEN = {
    ".claude/settings.local.json": "{}\n",
    "CLAUDE.local.md": "# Mine\n\n@gone_local.md\n",
    "notes.local.md": "# Mine\n",
    "app/scratch_tax.py": "def compute_tax():\n    return 1\n",
    "docs/private.md": "# Private\n\nSee `app/gone_private.py`.\n",
    # A rule's glob and a command name what these would hold.
    "scratch/tool.py": "x = 1\n",
    ".justfile": "deploy:\n    true\n",
}
HIDING = (
    "**/.claude/settings.local.json\nCLAUDE.local.md\nnotes.local.md\nscratch_tax.py\nprivate.md\nscratch/\n.justfile\n"
)


@pytest.fixture
def documented(tmp_path: Path, home: Path) -> Path:
    root = git_init(tmp_path / "documented")
    write(root / ".stack-intel" / "config.toml", CONFIG)
    write(root / "CLAUDE.md", CLAUDE)
    write(root / "app" / "billing.py", "LIMIT = 1\n")
    write(root / "app" / "old_rules.py", "RATE = 1\n" * 20)
    write(root / ".claude" / "notes.txt", "shared\n")
    write(root / ".claude" / "rules" / "scratch.md", "---\npaths: scratch/**/*.py\n---\nKeep it short.\n")
    write(root / "justfile", "build:\n    true\n")
    write(root / "docs" / "agents.md", "# Agents\n\nSettings are in `.claude/settings.local.json`.\n")
    write(
        root / "docs" / "billing.md",
        "# Billing\n\nThe rates are in `app/old_rules.py`, by `compute_tax()`. Ship with `just deploy`.\n",
    )
    _commit(root)
    _git(root, "mv", "app/old_rules.py", "app/new_rules.py")
    return root


@pytest.mark.parametrize("form", list(FORMS.values()), ids=list(FORMS))
@pytest.mark.parametrize(
    "command",
    [
        ("doc-check",),
        ("doc-check", "--pushed"),
        ("doc-impact",),
        ("doc-impact", "--staged", "--fail-on-broken"),
        ("init", "--dry-run", "--yes"),
    ],
    ids=["doc-check", "doc-check-pushed", "doc-impact", "doc-impact-staged", "init"],
)
def test_a_command_answers_as_in_a_clone_with_and_without_the_files_the_user_hides(
    documented: Path,
    home: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    command: tuple[str, ...],
    form: UserRules,
) -> None:
    monkeypatch.setattr(launcher, "prove", lambda value: launcher.Proof())
    monkeypatch.setattr(repo_wiring, "PIECES", (repo_wiring.AgentsPiece(),))
    # `init` also tells what this machine's own CLAUDE.local.md does to a session.
    hidden = {rel: text for rel, text in HIDDEN.items() if command[0] != "init" or rel != "CLAUDE.local.md"}

    def run() -> tuple[int, str]:
        code = cli.main([*command, "--repo-root", str(documented)])
        seen = capsys.readouterr()
        # `init` checks against a config in a folder of its own, named afresh each run.
        return code, re.sub(r"stack-intel-init-\w+", "stack-intel-init-*", seen.out + seen.err)

    clone = run()
    assert "unused ignore entry" not in clone[1], clone[1]
    monkeypatch.setattr(f"{__name__}.USER_RULES", HIDING)
    form(documented, home, monkeypatch)

    assert run() == clone
    for rel, text in hidden.items():
        write(documented / rel, text)
    assert run() == clone
