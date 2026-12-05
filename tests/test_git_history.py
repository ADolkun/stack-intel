"""``git_history``: repository slugs and the repository's own remotes, over real git in a temporary repository."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest
from fixture_repo import git_init, hermetic_git

from stack_intel import git_history


@pytest.mark.parametrize(
    ("url", "slug"),
    [
        ("https://github.com/Owner/Name", "github.com/owner/name"),
        ("https://github.com/Owner/Name.git", "github.com/owner/name"),
        ("https://www.github.com/owner/name/blob/main/README.md", "github.com/owner/name"),
        ("git@github.com:owner/name.git", "github.com/owner/name"),
        ("ssh://git@gitlab.com/group/name.git", "gitlab.com/group/name"),
        ("https://codeberg.org/owner/name", "codeberg.org/owner/name"),
        ("https://bitbucket.org/owner/name/src", "bitbucket.org/owner/name"),
        ("https://github.com/owner", None),
        ("https://github.com/", None),
        ("https://example.com/owner/name", None),
        ("https://github.example.com/owner/name", None),
        ("mailto:owner@github.com", None),
        ("docs/install.md", None),
        ("", None),
    ],
)
def test_repository_slug(url: str, slug: str | None) -> None:
    assert git_history.repository_slug(url) == slug


def test_remote_slugs_lists_every_remote_of_a_real_repository(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    hermetic_git(monkeypatch, tmp_path / "home")
    repo = git_init(tmp_path / "repo")
    for name, url in {
        "origin": "git@github.com:Me/This.git",
        "fork": "https://gitlab.com/me/fork",
        "x": "/srv/git/x",
    }.items():
        subprocess.run(["git", "remote", "add", name, url], cwd=repo, check=True)
    assert git_history.remote_slugs(repo) == {"github.com/me/this", "gitlab.com/me/fork"}


def test_a_repository_without_remotes_or_a_directory_without_git_has_none(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    hermetic_git(monkeypatch, tmp_path / "home")
    assert git_history.remote_slugs(git_init(tmp_path / "repo")) == frozenset()
    plain = tmp_path / "plain"
    plain.mkdir()
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path))
    assert git_history.remote_slugs(plain) == frozenset()


def test_a_missing_git_binary_is_an_empty_answer(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PATH", str(tmp_path))
    assert git_history.run_git(tmp_path, "status") is None
