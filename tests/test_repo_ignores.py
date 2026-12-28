"""What git ignores is what the repository's own ``.gitignore`` files say: the user's excludes files and
``.git/info/exclude`` differ between machines, so a command answers the same with and without them.
"""

from __future__ import annotations

import re
import subprocess
from collections.abc import Callable
from pathlib import Path
from typing import cast

import pytest
from fixture_repo import git_init, hermetic_git, write

from stack_intel import (
    cli,
    doc_impact_facts,
    git_history,
    hooks,
    launcher,
    pushed_copy,
    repo_files,
    repo_wiring,
    route_check,
    verify,
)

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


def test_the_listing_reads_only_the_repository_s_rules(repo: Path) -> None:
    listed = repo_files.list_repo_files(repo)

    assert listed.files - listed.tracked == UNTRACKED
    assert "forced.log" in listed.tracked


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
    repo: Path, folder: str, path: str, ignored: bool
) -> None:
    listed = repo_files.list_repo_files(repo / folder)

    assert listed.ignored([path]) == ({path} if ignored else set())


def test_the_changes_of_a_work_tree_count_the_files_the_user_s_rules_name(repo: Path) -> None:
    changes = git_history.changed_files(repo, git_history.Scope("base", "HEAD"))

    assert changes is not None
    assert {change.path for change in changes} == UNTRACKED


def test_the_hooks_see_the_files_the_user_s_rules_name(repo: Path) -> None:
    listed = hooks._worktree_changes(repo)

    assert listed is not None
    assert set(listed[1]) == UNTRACKED


def test_verify_lists_the_python_files_the_user_s_rules_name(repo: Path) -> None:
    assert set(verify.git_python_files(repo)) == {"hidden/inside.py", "new_local.py", "tracked.py"}


def test_a_cargo_alias_is_found_in_a_config_the_user_s_rules_name(repo: Path) -> None:
    touched = doc_impact_facts._CargoTouched(repo, cast("doc_impact_facts.BaseBlobs", None))
    touched.add("shop", "src/main.rs")

    touched.aliases()

    assert touched.names == {"shop": "src/main.rs", "ship": ".cargo/config.toml"}


def test_a_folder_the_user_s_rules_name_is_not_only_ignored(repo: Path) -> None:
    assert not route_check._only_ignored(repo, Path("hidden"))
    assert route_check._only_ignored(repo, Path("build"))


@pytest.mark.os_dependent
def test_the_base_copy_links_what_the_repository_ignores(repo: Path, tmp_path: Path) -> None:
    copy = tmp_path / "copy"
    copy.mkdir()

    assert route_check._link_ignored(repo, "svc", copy.resolve()) is None

    linked = {path.relative_to(copy).as_posix() for path in copy.rglob("*") if path.is_symlink()}
    assert linked == {"app.log", "build", "hidden/app.log"}


def test_a_work_tree_with_a_file_only_the_user_ignores_is_not_head(tmp_path: Path, user_rules: UserRules) -> None:
    root = git_init(tmp_path / "clean")
    write(root / ".gitignore", "*.log\n")
    write(root / "svc" / "a.py", "x = 1\n")
    _commit(root)
    cast("Callable[[Path], None]", user_rules)(root)
    write(root / "svc" / "b.log", "x\n")
    assert pushed_copy.work_tree_is_head(root / "svc")

    write(root / "new_local.py", "x = 1\n")

    assert not pushed_copy.work_tree_is_head(root / "svc")


def test_a_submodule_s_file_only_the_user_ignores_is_not_head(
    tmp_path: Path, user_rules: Callable[[Path], None]
) -> None:
    library = git_init(tmp_path / "library")
    write(library / "a.py", "x = 1\n")
    _commit(library)
    root = git_init(tmp_path / "top")
    _git(root, "submodule", "add", "-q", str(library), "vendor")
    _commit(root)
    assert pushed_copy.work_tree_is_head(root)
    # The submodule's own `info/exclude` is the one git reads there.
    user_rules(root)
    modules = root / ".git" / "modules" / "vendor"
    if (root / ".git" / "info" / "exclude").is_file():
        write(modules / "info" / "exclude", USER_RULES)

    write(root / "vendor" / "new_local.py", "x = 1\n")

    assert not pushed_copy.work_tree_is_head(root)
    assert "vendor/new_local.py" in repo_files.list_repo_files(root).files


CONFIG = """\
[docs]
scope = ["docs/**/*.md"]

[[docs.ignore]]
file = "docs/agents.md"
kind = "path"
text = ".claude/settings.local.json"
reason = "Written on each machine."
"""


@pytest.fixture
def documented(tmp_path: Path) -> Path:
    root = git_init(tmp_path / "documented")
    write(root / ".stack-intel" / "config.toml", CONFIG)
    write(root / "app" / "billing.py", "LIMIT = 1\n")
    write(root / ".claude" / "notes.txt", "shared\n")
    write(root / "docs" / "agents.md", "# Agents\n\nSettings are in `.claude/settings.local.json`.\n")
    _commit(root)
    write(root / "docs" / "local.md", "# Local\n\nSee `app/billing.py` and `app/gone.py`.\n")
    write(root / "app" / "billing.py", "LIMIT = 2\n")
    write(root / "app" / "helper.py", "def helper():\n    return 1\n")
    write(root / "README.md", "# Shop\n\nThe helper is `app/helper.py`.\n")
    return root


def _exclude_docs(root: Path, home: Path, monkeypatch: pytest.MonkeyPatch, form: UserRules) -> None:
    """``form`` with rules that name what the documented repository's commands read."""
    rules = "**/.claude/settings.local.json\nlocal.md\nhelper.py\nREADME.md\n.stack-intel/\n"
    monkeypatch.setattr(f"{__name__}.USER_RULES", rules)
    form(root, home, monkeypatch)


@pytest.mark.parametrize("form", list(FORMS.values()), ids=list(FORMS))
@pytest.mark.parametrize(
    "command",
    [("doc-check",), ("doc-check", "--pushed"), ("doc-impact",), ("init", "--dry-run", "--yes")],
    ids=["doc-check", "doc-check-pushed", "doc-impact", "init"],
)
def test_a_command_answers_the_same_with_the_user_s_rules(
    documented: Path,
    home: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    command: tuple[str, ...],
    form: UserRules,
) -> None:
    monkeypatch.setattr(launcher, "prove", lambda value: launcher.Proof())
    monkeypatch.setattr(repo_wiring, "PIECES", (repo_wiring.AgentsPiece(),))

    def run() -> tuple[int, str]:
        code = cli.main([*command, "--repo-root", str(documented)])
        seen = capsys.readouterr()
        # `init` checks against a config in a folder of its own, named afresh each run.
        return code, re.sub(r"stack-intel-init-\w+", "stack-intel-init-*", seen.out + seen.err)

    without = run()
    assert "unused ignore entry" not in without[1], without[1]
    _exclude_docs(documented, home, monkeypatch, form)

    assert run() == without
