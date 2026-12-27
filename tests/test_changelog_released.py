"""The check group refuses a CHANGELOG entry that a branch puts in a section main has released, as a merge does without
a conflict when the release renamed `## Unreleased` while the branch was open."""

import subprocess
import sys
from pathlib import Path

import pytest
from fixture_repo import git_init, hermetic_git

SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "changelog_released.py"
HEAD = "# Changelog\n\n"
OLD = "- A route with a trailing slash is matched again, as it was before the rewrite (#1).\n"
FIRST = f"## 1.0.0 - 2026-01-01\n\nThe first release.\n\n### Fixed\n\n{OLD}"
OPEN = f"{HEAD}## Unreleased\n\n### Added\n\n- A flag (#2).\n\n{FIRST}"
RELEASED = f"{HEAD}## 1.1.0 - 2026-02-02\n\n### Added\n\n- A flag (#2).\n\n{FIRST}"
MINE = "- The branch's own fix (#3).\n"


def git(repo: Path, *args: str) -> None:
    subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True)


def commit(repo: Path, changelog: str, message: str) -> None:
    (repo / "CHANGELOG.md").write_text(changelog, encoding="utf-8")
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", message, "--allow-empty")


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A branch off main with a release still to come."""
    hermetic_git(monkeypatch, tmp_path / "home")
    monkeypatch.delenv("GITHUB_HEAD_REF", raising=False)
    repo = git_init(tmp_path / "repo")
    git(repo, "checkout", "-qb", "main")
    commit(repo, OPEN, "start")
    git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")
    git(repo, "checkout", "-qb", "branch")
    return repo


def release_on_main(repo: Path, changelog: str = RELEASED) -> None:
    git(repo, "checkout", "-q", "main")
    commit(repo, changelog, "release")
    git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")
    git(repo, "checkout", "-q", "branch")


def check(repo: Path) -> tuple[int, str]:
    done = subprocess.run([sys.executable, str(SCRIPT)], cwd=repo, capture_output=True, encoding="utf-8", check=False)
    return done.returncode, done.stdout + done.stderr


def test_a_merge_that_moves_the_entry_into_the_release_is_refused(repo: Path) -> None:
    commit(repo, OPEN.replace("- A flag (#2).\n", f"- A flag (#2).\n{MINE}"), "fix")
    release_on_main(repo)
    git(repo, "merge", "-q", "--no-edit", "main")

    code, said = check(repo)

    assert code == 1, said
    assert f"CHANGELOG.md:8: in `## 1.1.0 - 2026-02-02`, which origin/main has released: {MINE.strip()}" in said
    assert "It belongs under `## Unreleased` > `### Added`, above `## 1.1.0 - 2026-02-02`" in said


@pytest.mark.parametrize(
    "changelog",
    [
        pytest.param(RELEASED.replace(FIRST, FIRST + MINE), id="added-to-an-older-release"),
        pytest.param(RELEASED.replace(OLD, OLD + MINE), id="beside-the-old-one"),
        pytest.param(
            RELEASED.replace("(#1).", "(#1). It also reads a route under a router that has a prefix of its own."),
            id="an-old-entry-that-says-more",
        ),
        pytest.param(
            RELEASED.replace("(#1).\n", "(#1).\n  And a mounted app is read with the path it is mounted at (#3).\n"),
            id="a-line-under-an-old-entry",
        ),
        pytest.param(RELEASED.replace("- A flag (#2).\n", MINE), id="in-place-of-another"),
        pytest.param(RELEASED.replace("as it was before", "as it was long before"), id="one-word-more"),
        pytest.param(RELEASED.replace("(#1).", "(#1, #9)."), id="another-issue"),
        pytest.param(RELEASED.replace("(#1).\n", "(#1).\n  - Mounted apps too.\n"), id="a-bullet-under-an-old-one"),
        pytest.param(RELEASED.replace("(#1).\n", "(#1).\n\n  Mounted apps too.\n"), id="a-paragraph-under-one"),
        pytest.param(RELEASED.replace(OLD, OLD + "+ Mounted apps are read.\n"), id="a-plus-bullet"),
        pytest.param(RELEASED.replace(OLD, OLD + "1. Run `init` again.\n"), id="a-numbered-item"),
        pytest.param(RELEASED.replace(FIRST, FIRST + "\nAfter upgrading, run `init` again.\n"), id="a-paragraph"),
        pytest.param(RELEASED.replace(FIRST, FIRST + "\n#9 is read too.\n"), id="a-paragraph-that-opens-with-an-issue"),
    ],
)
def test_an_entry_in_a_released_section_is_refused(repo: Path, changelog: str) -> None:
    release_on_main(repo)
    git(repo, "merge", "-q", "--no-edit", "main")
    commit(repo, changelog, "fix")

    assert check(repo)[0] == 1


@pytest.mark.parametrize(
    "changelog",
    [
        pytest.param(RELEASED, id="nothing-added"),
        pytest.param(RELEASED.replace("matched again", "found again"), id="a-corrected-word"),
        pytest.param(RELEASED.replace("The first release.", "The initial release."), id="a-word-of-its-summary"),
        pytest.param(RELEASED.replace(OLD, ""), id="an-entry-taken-out"),
        pytest.param(
            RELEASED.replace("## 1.1.0", f"## Unreleased\n\n### Fixed\n\n{MINE}\n## 1.1.0"), id="under-unreleased"
        ),
    ],
)
def test_what_leaves_the_releases_as_they_were_passes(repo: Path, changelog: str) -> None:
    release_on_main(repo)
    git(repo, "merge", "-q", "--no-edit", "main")
    commit(repo, changelog, "docs")

    assert check(repo) == (0, "")


def test_the_release_branch_passes(repo: Path) -> None:
    commit(repo, RELEASED, "release")

    assert check(repo) == (0, "")


@pytest.mark.parametrize("main_moved", [False, True], ids=["main-as-it-was", "main-released-since"])
def test_a_branch_that_has_not_merged_the_release_passes(repo: Path, main_moved: bool) -> None:
    commit(repo, OPEN.replace("- A flag (#2).\n", f"- A flag (#2).\n{MINE}"), "fix")
    if main_moved:
        release_on_main(repo)

    assert check(repo) == (0, "")


def test_an_entry_main_rewrote_since_the_branch_left_is_no_entry_of_the_branch(repo: Path) -> None:
    release_on_main(repo)
    git(repo, "merge", "-q", "--no-edit", "main")
    release_on_main(repo, RELEASED.replace(OLD, "- Rewritten from the first word to the last one.\n"))

    assert check(repo) == (0, "")


@pytest.mark.parametrize(
    "head_ref",
    [None, "chore/release-1.1.0-fix", "chore/release-1.1.0"],
    ids=["by-its-name", "as-actions-says-it", "the-release-branch-itself"],
)
def test_a_release_branch_may_add_to_its_release(
    repo: Path, monkeypatch: pytest.MonkeyPatch, head_ref: str | None
) -> None:
    release_on_main(repo)
    git(repo, "merge", "-q", "--no-edit", "main")
    if head_ref:
        git(repo, "checkout", "-q", "--detach")
        monkeypatch.setenv("GITHUB_HEAD_REF", head_ref)
    else:
        git(repo, "checkout", "-qb", "chore/release-1.1.0-fix")
    commit(repo, RELEASED.replace("- A flag (#2).\n", f"- A flag (#2).\n{MINE}"), "fix")

    assert check(repo) == (0, "")


@pytest.mark.parametrize(
    ("branch", "section"),
    [
        ("chore/release-1.2.0", "## 1.1.0"),
        ("chore/release-skill-check", "## 1.1.0"),
        ("chore/release-1.1.0", "## 1.0.0"),
        ("chore/release-1.1.0rc12", "## 1.1.0rc1"),
    ],
)
def test_a_release_branch_of_another_version_is_asked(repo: Path, branch: str, section: str) -> None:
    release_on_main(repo, RELEASED.replace("## 1.0.0", "## 1.1.0rc1") if "rc" in section else RELEASED)
    git(repo, "merge", "-q", "--no-edit", "main")
    git(repo, "checkout", "-qb", branch)
    changelog = (repo / "CHANGELOG.md").read_text(encoding="utf-8")
    at = changelog.index(f"{section} - ")
    end = changelog.find("\n## ", at + 1)
    end = len(changelog) if end < 0 else end
    commit(repo, f"{changelog[:end].rstrip()}\n{MINE}{changelog[end:]}", "fix")

    assert check(repo)[0] == 1


def test_without_origin_main_it_fails_and_says_why(repo: Path) -> None:
    git(repo, "update-ref", "-d", "refs/remotes/origin/main")

    code, said = check(repo)

    assert code == 1
    assert "`git merge-base --all origin/main HEAD` failed" in said
