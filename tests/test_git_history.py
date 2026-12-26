"""``git_history``: repository slugs and the repository's own remotes, over real git in a temporary repository."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import threading
from collections.abc import Callable, Mapping
from pathlib import Path
from subprocess import CompletedProcess, Popen
from typing import Any, Unpack, override
from unittest.mock import ANY

import pytest
from fixture_repo import git_init, hermetic_git, partial_clone
from mcp_fixtures import FakeAnalyzers, make_runtime
from spawn_options import PopenOptions, RunOptions
from typing_extensions import TypedDict

from stack_intel import cli, git_history, repo_files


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


class GitOptions(TypedDict, total=False, closed=True):
    budget: git_history.Budget | None
    timeout: float | None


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


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True, text=True).stdout.strip()


def _commit(repo: Path, message: str = "c") -> str:
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", message)
    return _git(repo, "log", "-1", "--format=%h")


def _put(repo: Path, rel: str, text: str) -> None:
    path = repo / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    hermetic_git(monkeypatch, tmp_path / "home")
    return git_init(tmp_path / "repo")


GUIDE = "".join(f"line {n} of the install guide\n" for n in range(1, 11))


def test_a_moved_file_is_found_from_the_commit_that_deleted_it(repo: Path) -> None:
    _put(repo, "docs/install.md", GUIDE)
    _commit(repo)
    (repo / "docs" / "setup").mkdir()
    _git(repo, "mv", "docs/install.md", "docs/setup/install.md")
    sha = _commit(repo, "move")
    found = git_history.renamed_path(repo, "docs/install.md")
    assert found == git_history.Rename("docs/install.md", "docs/setup/install.md", sha, 100)


def test_a_move_that_changed_the_content_is_below_a_hundred_percent(repo: Path) -> None:
    _put(repo, "docs/install.md", GUIDE)
    _commit(repo)
    (repo / "docs" / "setup").mkdir()
    _git(repo, "mv", "docs/install.md", "docs/setup/install.md")
    _put(repo, "docs/setup/install.md", GUIDE.replace("line 9", "changed 9").replace("line 10", "changed 10"))
    _commit(repo, "move and edit")
    found = git_history.renamed_path(repo, "docs/install.md")
    assert found is not None
    assert found.new == "docs/setup/install.md"
    assert 50 <= found.similarity < 100


def test_a_path_is_read_literally_not_as_a_pattern(repo: Path) -> None:
    _put(repo, "app/[id]/page.tsx", GUIDE)
    _put(repo, "app/i/page.tsx", "unrelated\n" * 5)
    _commit(repo)
    _git(repo, "rm", "-q", "app/i/page.tsx")
    _commit(repo, "delete the other")
    (repo / "app" / "[slug]").mkdir()
    _git(repo, "mv", "app/[id]/page.tsx", "app/[slug]/page.tsx")
    sha = _commit(repo, "move")
    assert git_history.renamed_path(repo, "app/[id]/page.tsx") == git_history.Rename(
        "app/[id]/page.tsx", "app/[slug]/page.tsx", sha, 100
    )


def test_a_deleted_file_with_no_pair_and_a_path_never_tracked_have_no_rename(repo: Path) -> None:
    _put(repo, "docs/old.md", GUIDE)
    _put(repo, "docs/keep.md", "unrelated\n" * 5)
    _commit(repo)
    _git(repo, "rm", "-q", "docs/old.md")
    _commit(repo, "delete")
    assert git_history.renamed_path(repo, "docs/old.md") is None
    assert git_history.renamed_path(repo, "docs/never.md") is None


def test_a_rename_chain_finds_only_the_last_hop(repo: Path) -> None:
    _put(repo, "a.md", GUIDE)
    _commit(repo)
    _git(repo, "mv", "a.md", "b.md")
    _commit(repo, "a to b")
    _git(repo, "mv", "b.md", "c.md")
    _commit(repo, "b to c")
    assert git_history.renamed_path(repo, "a.md") == git_history.Rename(
        "a.md", "b.md", _git(repo, "log", "--diff-filter=D", "-n1", "--format=%h", "--", "a.md"), 100
    )
    assert git_history.renamed_path(repo, "b.md") is not None


def _history_pass(argv: list[str]) -> bool:
    """A ``git log`` pass of the removal search: of the names (``-G``) or of every change."""
    return "log" in argv and "-U0" in argv


class RemovedOptions(TypedDict, total=False, closed=True):
    cache_dir: Path | None
    budget: git_history.Budget | None
    capped: bool


def _removed(
    repo: Path, *names: str, pathspecs: tuple[str, ...] = ("*.py", "*.js"), **kw: Unpack[RemovedOptions]
) -> dict[str, Any]:
    return git_history.removed_definitions(repo, names, pathspecs, **kw)


def test_a_removed_function_is_found_with_the_names_its_commit_added(repo: Path) -> None:
    _put(repo, "backend/a.py", "def old_name():\n    return 1\n\n\ndef keep():\n    return 2\n")
    _commit(repo)
    _put(repo, "backend/a.py", "def new_name():\n    return 1\n\n\ndef keep():\n    return 2\n")
    sha = _commit(repo, "rename")
    found = _removed(repo, "old_name", "keep", "never_there")
    assert set(found) == {"old_name"}
    assert (found["old_name"].sha, found["old_name"].added) == (sha, ("new_name",))
    assert found["old_name"].date == _git(repo, "log", "-1", "--format=%cs")


@pytest.mark.os_dependent
def test_several_names_are_found_in_one_git_pass(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _put(repo, "a.py", "def first():\n    pass\n\n\nclass Second:\n    pass\n\n\nTHIRD = 3\n")
    _commit(repo)
    _put(repo, "a.py", "")
    sha = _commit(repo, "empty")
    runs: list[list[str]] = []
    real = subprocess.Popen

    def spy(argv: list[str], *args: *tuple[()], **kwargs: Unpack[PopenOptions]) -> Popen[bytes]:
        if _history_pass(argv):
            runs.append(argv)
        return real(argv, *args, **kwargs)

    monkeypatch.setattr(git_history.subprocess, "Popen", spy)
    found = _removed(repo, "first", "Second", "THIRD")
    assert {name: change.sha for name, change in found.items()} == {"first": sha, "Second": sha, "THIRD": sha}
    assert len(runs) == 1


def _alone_and_together(repo: Path, tmp_path: Path, *names: str) -> tuple[dict[str, object], dict[str, Any]]:
    """Each name searched by itself, and all of them in one search; every search has its own empty cache,
    so it reads every change, and must answer as the pass that git limits to the names (no cache).
    """
    caches = iter(tmp_path / f"cache-{n}" for n in range(len(names) + 1))
    alone = {name: _removed(repo, name, cache_dir=next(caches)).get(name) for name in names}
    together = _removed(repo, *names, cache_dir=next(caches))
    assert _removed(repo, *names) == together
    return alone, {name: together.get(name) for name in names}


def test_a_name_gets_the_same_answer_whatever_is_searched_with_it(repo: Path, tmp_path: Path) -> None:
    _put(repo, "a.py", "def old_helper():\n    return 1\n")
    _put(repo, "b.py", "def other_name():\n    return 2\n")
    _commit(repo)
    _put(repo, "a.py", "def fresh():\n    return 1\n")
    _put(repo, "b.py", "def old_helper2():\n    return 2\n")
    sha = _commit(repo, "replace both")
    alone, together = _alone_and_together(repo, tmp_path, "old_helper", "other_name", "never_there")
    assert together == alone
    assert {name: change and (change.sha, change.added) for name, change in together.items()} == {
        "old_helper": (sha, ("fresh",)),
        "other_name": (sha, ("old_helper2",)),
        "never_there": None,
    }


def test_a_file_that_only_uses_the_name_on_a_changed_line_gives_its_added_definitions(
    repo: Path, tmp_path: Path
) -> None:
    _put(repo, "a.py", "def old_helper():\n    return 1\n")
    _put(repo, "b.py", "def caller():\n    return old_helper()\n")
    _put(repo, "c.py", "def other_name():\n    return 2\n")
    _commit(repo)
    _put(repo, "a.py", "")
    _put(repo, "b.py", "def caller():\n    return replacement()\n\n\ndef replacement():\n    return 1\n")
    _put(repo, "c.py", "def unrelated():\n    return 2\n")
    _commit(repo, "inline")
    alone, together = _alone_and_together(repo, tmp_path, "old_helper", "other_name")
    assert together == alone
    assert together["old_helper"].added == ("replacement",)


@pytest.mark.parametrize(
    ("line", "name", "held"),
    [
        (b"use(old_name)", "old_name", True),
        (b"use(old_name2)", "old_name", False),
        (b"use(an_old_name)", "old_name", False),
        (b"old_name", "old_name", True),
        (b"x.old_name\r", "old_name", True),
        (b"\xe9old_name\xff", "old_name", True),
        (b"\xc3\xa9old_name\xe3\x80\x80", "old_name", True),
        (b"$old_name$", "old_name", True),
        (b"use($old)", "$old", True),
        (b"$old", "$old", True),
        (b"x.$old$", "$old", True),
        (b"use(x$old)", "$old", False),
        (b"use($older)", "$old", False),
    ],
)
def test_a_changed_line_holds_a_name_exactly_when_git_finds_the_name_alone_there(
    repo: Path, tmp_path: Path, line: bytes, name: str, held: bool
) -> None:
    """``b.js`` is printed for ``other_name`` in every search that has it; its added definition is
    ``name``'s only when ``line`` holds ``name``, and then git prints the file for ``name`` alone too.
    """
    _put(repo, "a.js", f"function {name}() {{}}\n")
    _put(repo, "b.js", "use(other_name);\n")
    _put(repo, "c.js", "function other_name() {}\n")
    _commit(repo)
    _put(repo, "a.js", "")
    (repo / "b.js").write_bytes(b"function marker() {}\n" + line + b"\n")
    _put(repo, "c.js", "")
    _commit(repo, "drop")
    alone, together = _alone_and_together(repo, tmp_path, name, "other_name")
    assert together == alone
    assert together[name].added == (("marker",) if held else ())
    assert together["other_name"].added == ("marker",)


def test_the_printed_lines_are_the_lines_git_matched_whatever_diff_algorithm_is_configured(
    repo: Path, tmp_path: Path
) -> None:
    """Histogram reads this edit of ``b.py`` as its ``old_helper`` lines moving, Myers (which ``-G`` always
    uses) as its ``other_name`` line moving: alone, git does not print ``b.py`` for ``old_helper``.
    """
    uses, other = "use(old_helper)\n", "use(other_name)\n"
    _put(repo, "a.py", "def old_helper():\n    return 1\n")
    _put(repo, "b.py", uses + uses + other + uses)
    _put(repo, "c.py", "def other_name():\n    return 2\n")
    _commit(repo)
    _put(repo, "a.py", "")
    _put(repo, "b.py", "def marker():\n" + uses + uses + uses + other)
    _put(repo, "c.py", "")
    _commit(repo, "drop")
    _git(repo, "config", "diff.algorithm", "histogram")
    changed = _git(repo, "diff", "-U0", "HEAD~1", "HEAD", "--", "b.py").splitlines()
    assert "-" + uses.strip() in changed
    alone, together = _alone_and_together(repo, tmp_path, "old_helper", "other_name")
    assert together == alone
    assert (together["old_helper"].added, together["other_name"].added) == ((), ("marker",))


def test_a_name_with_a_dollar_sign_is_found(repo: Path) -> None:
    _put(repo, "web/a.js", "const $scope = 1;\nexport function $apply() {}\n")
    _commit(repo)
    _put(repo, "web/a.js", "")
    sha = _commit(repo, "drop")
    found = _removed(repo, "$scope", "$apply")
    assert {name: change.sha for name, change in found.items()} == {"$scope": sha, "$apply": sha}


def test_a_definition_kept_in_its_commit_or_only_mentioned_is_not_a_removal(repo: Path) -> None:
    _put(repo, "a.py", "def kept(a):\n    x = kept_helper\n    return a\n")
    _put(repo, "docs/notes.md", "```python\ndef documented():\n    pass\n```\n")
    _commit(repo)
    _put(repo, "a.py", "def kept(a, b):\n    return a\n")
    _put(repo, "docs/notes.md", "")
    _commit(repo, "edit")
    assert _removed(repo, "kept", "kept_helper", "documented") == {}
    assert _removed(repo, "documented", pathspecs=("*",)) != {}


def test_the_latest_removal_wins_and_a_name_matches_whole_words_only(repo: Path) -> None:
    _put(repo, "a.py", "def run():\n    pass\n\n\ndef run_all():\n    pass\n")
    _commit(repo)
    _put(repo, "a.py", "def run_all():\n    pass\n")
    sha = _commit(repo, "drop run")
    _put(repo, "a.py", "def run():\n    pass\n")
    _commit(repo, "bring back")
    _put(repo, "a.py", "")
    last = _commit(repo, "drop again")
    found = _removed(repo, "run")
    assert found["run"].sha == last != sha


@pytest.mark.os_dependent
def test_the_answer_is_kept_and_only_new_commits_are_read_again(
    repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cache = tmp_path / "cache"
    _put(repo, "a.py", "def early():\n    pass\n\n\ndef later():\n    pass\n")
    _commit(repo)
    _put(repo, "a.py", "def later():\n    pass\n")
    early = _commit(repo, "drop early")
    runs: list[list[str]] = []
    real = subprocess.Popen

    def spy(argv: list[str], *args: *tuple[()], **kwargs: Unpack[PopenOptions]) -> Popen[bytes]:
        if _history_pass(argv):
            runs.append(argv)
        return real(argv, *args, **kwargs)

    monkeypatch.setattr(git_history.subprocess, "Popen", spy)
    first = _removed(repo, "early", "later", cache_dir=cache)
    assert set(first) == {"early"}
    assert first["early"].sha == early
    assert len(runs) == 1
    assert not any(".." in arg for arg in runs[0])

    _put(repo, "a.py", "")
    later = _commit(repo, "drop later")
    runs.clear()
    second = _removed(repo, "early", "later", cache_dir=cache)
    assert {name: change.sha for name, change in second.items()} == {"early": early, "later": later}
    assert len(runs) == 1
    assert any(arg.startswith(f"{_git(repo, 'rev-parse', early)}..") for arg in runs[0])

    runs.clear()
    assert _removed(repo, "early", "later", cache_dir=cache) == second
    assert runs == []


def _passes(monkeypatch: pytest.MonkeyPatch) -> list[list[str]]:
    runs: list[list[str]] = []
    real = subprocess.Popen

    def spy(argv: list[str], *args: *tuple[()], **kwargs: Unpack[PopenOptions]) -> Popen[bytes]:
        if _history_pass(argv):
            runs.append(argv)
        return real(argv, *args, **kwargs)

    monkeypatch.setattr(git_history.subprocess, "Popen", spy)
    return runs


@pytest.mark.os_dependent
def test_a_name_history_never_removed_a_definition_of_is_answered_without_git(
    repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cache = tmp_path / "cache"
    _put(repo, "a.py", "def gone():\n    pass\n")
    _commit(repo)
    _put(repo, "a.py", "")
    sha = _commit(repo, "drop")
    runs = _passes(monkeypatch)
    assert _removed(repo, "gone", "never_there", cache_dir=cache)["gone"].sha == sha
    assert len(runs) == 1
    assert "-G" not in runs[0]
    runs.clear()
    assert _removed(repo, "first_seen", "second_seen", cache_dir=cache) == {}
    assert runs == []
    assert _removed(repo, "gone", "first_seen", cache_dir=tmp_path / "other") == _removed(repo, "gone", "first_seen")


@pytest.mark.os_dependent
def test_a_name_added_and_removed_after_its_negative_answer_was_kept_is_found(
    repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``searched`` has a negative answer of its own kept; ``unsearched``, never searched, is one of the
    names the first pass kept no removal of. Both are defined and removed again in commits after it.
    """
    cache = tmp_path / "cache"
    _put(repo, "a.py", "def gone():\n    pass\n")
    _commit(repo)
    _put(repo, "a.py", "")
    _commit(repo, "drop")
    kept_at = _git(repo, "rev-parse", "HEAD")
    assert _removed(repo, "gone", "searched", cache_dir=cache).keys() == {"gone"}
    _put(repo, "b.py", "def searched():\n    pass\n\n\ndef unsearched():\n    pass\n")
    _commit(repo, "add")
    _put(repo, "b.py", "def kept():\n    pass\n")
    sha = _commit(repo, "remove")
    runs = _passes(monkeypatch)
    found = _removed(repo, "searched", "unsearched", "still_never", cache_dir=cache)
    assert {name: (change.sha, change.added) for name, change in found.items()} == {
        "searched": (sha, ("kept",)),
        "unsearched": (sha, ("kept",)),
    }
    head = _git(repo, "rev-parse", "HEAD")
    assert [("-G" in run, f"{kept_at}..{head}" in run) for run in runs] == [(False, True), (True, True), (True, False)]
    assert _removed(repo, "searched", "unsearched", "still_never") == found


def test_the_kept_names_serve_a_head_that_does_not_descend_from_where_they_were_kept(
    repo: Path, tmp_path: Path
) -> None:
    cache = tmp_path / "cache"
    _put(repo, "a.py", "def first():\n    pass\n")
    _commit(repo)
    _put(repo, "a.py", "def first():\n    pass\n# next\n")
    _commit(repo, "next")
    assert _removed(repo, "first", cache_dir=cache) == {}
    _git(repo, "reset", "-q", "--hard", "HEAD~1")
    _put(repo, "a.py", "def other():\n    pass\n")
    sha = _commit(repo, "replace on another line of history")
    assert {name: change.sha for name, change in _removed(repo, "first", "new_name", cache_dir=cache).items()} == {
        "first": sha
    }
    (file,) = cache.glob("defined-*.json")
    file.write_text(file.read_text().replace(_git(repo, "rev-parse", "HEAD"), "0" * 40), encoding="utf-8")
    _put(repo, "a.py", "")
    last = _commit(repo, "drop other")
    assert _removed(repo, "other", cache_dir=cache)["other"].sha == last


def test_a_removal_on_a_side_branch_a_merge_took_nothing_from_stays_in_the_kept_names(
    repo: Path, tmp_path: Path
) -> None:
    """``side`` removes ``gone`` in X; ``main`` merges it with ``-s ours`` (K), where the names are kept,
    then merges a later ``side`` commit with ``-X theirs``, which drops ``gone``. Git's simplified walk
    from K skips X, and ``K..HEAD`` holds no commit that removed ``gone``.
    """
    cache = tmp_path / "cache"
    _put(repo, "a.py", "def gone():\n    pass\n\n\ndef keep():\n    pass\n")
    _commit(repo)
    main = _git(repo, "rev-parse", "--abbrev-ref", "HEAD")
    _git(repo, "switch", "-q", "-c", "side")
    _put(repo, "a.py", "def keep():\n    pass\n")
    removal = _commit(repo, "X: drop gone")
    _git(repo, "switch", "-q", main)
    _put(repo, "b.py", "def other():\n    pass\n")
    _commit(repo, "elsewhere")
    _git(repo, "merge", "-q", "-s", "ours", "--no-edit", "side")
    assert _removed(repo, "unrelated", cache_dir=cache) == {}
    _git(repo, "switch", "-q", "side")
    _put(repo, "a.py", "def kept():\n    return 1\n")
    _commit(repo, "Y")
    _git(repo, "switch", "-q", main)
    _git(repo, "merge", "-q", "-X", "theirs", "--no-edit", "side")
    assert "gone" not in (repo / "a.py").read_text()
    alone = _removed(repo, "gone")
    assert alone["gone"].sha == removal
    assert _removed(repo, "gone", cache_dir=cache) == alone


@pytest.mark.os_dependent
def test_a_kept_answer_extended_past_a_merge_finds_the_removal_on_the_side_branch(
    repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """As above, but ``gone`` has an answer of its own kept at K, which the commits since then extend."""
    cache = tmp_path / "cache"
    _put(repo, "a.py", "def gone():\n    pass\n\n\ndef keep():\n    pass\n")
    _commit(repo)
    main = _git(repo, "rev-parse", "--abbrev-ref", "HEAD")
    _git(repo, "switch", "-q", "-c", "side")
    _put(repo, "a.py", "def keep():\n    pass\n")
    removal = _commit(repo, "X: drop gone")
    _git(repo, "switch", "-q", main)
    _put(repo, "b.py", "def other():\n    pass\n")
    _commit(repo, "elsewhere")
    _git(repo, "merge", "-q", "-s", "ours", "--no-edit", "side")
    kept_at = _git(repo, "rev-parse", "HEAD")
    _removed(repo, "gone", cache_dir=cache)
    _git(repo, "switch", "-q", "side")
    _put(repo, "a.py", "def kept():\n    return 1\n")
    _commit(repo, "Y")
    _git(repo, "switch", "-q", main)
    _git(repo, "merge", "-q", "-X", "theirs", "--no-edit", "side")
    assert "gone" not in (repo / "a.py").read_text()
    runs = _passes(monkeypatch)
    found = _removed(repo, "gone", cache_dir=cache)
    assert found["gone"].sha == removal
    assert [run for run in runs if any(arg.startswith(f"{kept_at}..") for arg in run)] == runs != []
    assert _removed(repo, "gone") == found


def test_a_removal_on_gits_walk_wins_over_a_newer_one_on_a_side_branch_a_merge_took_nothing_from(
    repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``main`` removes ``name`` in M; ``side`` removes it a day later in S, and ``main`` merges ``side``
    with ``-s ours``, so HEAD took nothing from S. The answer is M, whatever pass finds it.
    """

    def at(day: int) -> None:
        for variable in ("GIT_AUTHOR_DATE", "GIT_COMMITTER_DATE"):
            monkeypatch.setenv(variable, f"2026-01-{day:02d}T12:00:00")

    at(1)
    _put(repo, "a.py", "def name():\n    pass\n\n\ndef keep():\n    pass\n")
    _commit(repo)
    main = _git(repo, "rev-parse", "--abbrev-ref", "HEAD")
    _git(repo, "switch", "-q", "-c", "side")
    at(3)
    _put(repo, "a.py", "def keep():\n    return 2\n")
    newer = _commit(repo, "S: drop name on the side")
    _git(repo, "switch", "-q", main)
    at(2)
    _put(repo, "a.py", "def keep():\n    pass\n")
    walked = _commit(repo, "M: drop name")
    at(4)
    _git(repo, "merge", "-q", "-s", "ours", "--no-edit", "side")
    assert newer != walked
    assert _removed(repo, "name")["name"].sha == walked
    assert _removed(repo, "name", cache_dir=tmp_path / "cache")["name"].sha == walked
    assert _removed(repo, "name", "never_there", cache_dir=tmp_path / "cache")["name"].sha == walked


@pytest.mark.os_dependent
def test_a_history_that_removed_more_names_than_the_list_keeps_greps_for_each_name(
    repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(git_history, "MAX_DEFINED_NAMES", 2)
    cache = tmp_path / "cache"
    _put(repo, "a.py", "def one():\n    pass\n\n\ndef two():\n    pass\n\n\ndef three():\n    pass\n")
    _commit(repo)
    _put(repo, "a.py", "")
    sha = _commit(repo, "drop all")
    runs = _passes(monkeypatch)
    assert _removed(repo, "one", cache_dir=cache)["one"].sha == sha
    (kept,) = cache.glob("defined-*.json")
    assert '"too_many"' in kept.read_text()
    alone = _removed(repo, "two")
    runs.clear()
    assert _removed(repo, "two", "never_there", cache_dir=cache) == alone
    assert len(runs) == 1
    assert "-G" in runs[0]
    _put(repo, "a.py", "# next\n")
    _commit(repo, "next")
    runs.clear()
    assert _removed(repo, "three", cache_dir=cache)["three"].sha == sha
    assert len(runs) == 1
    assert "-G" in runs[0]


def test_a_cache_from_another_history_is_searched_again(repo: Path, tmp_path: Path) -> None:
    cache = tmp_path / "cache"
    _put(repo, "a.py", "def gone():\n    pass\n")
    _commit(repo)
    _put(repo, "a.py", "")
    sha = _commit(repo, "drop")
    assert _removed(repo, "gone", cache_dir=cache)["gone"].sha == sha
    (file,) = cache.glob("removed-*.json")
    file.write_text(file.read_text().replace(_git(repo, "rev-parse", "HEAD"), "0" * 40), encoding="utf-8")
    assert _removed(repo, "gone", cache_dir=cache)["gone"].sha == sha
    file.write_text("not json", encoding="utf-8")
    assert _removed(repo, "gone", cache_dir=cache)["gone"].sha == sha


def test_an_answer_kept_by_an_earlier_cache_version_is_searched_again(repo: Path, tmp_path: Path) -> None:
    cache = tmp_path / "cache"
    _put(repo, "a.py", "def gone():\n    pass\n")
    _commit(repo)
    _put(repo, "a.py", "def came():\n    pass\n")
    _commit(repo, "replace")
    assert _removed(repo, "gone", cache_dir=cache)["gone"].added == ("came",)
    (file,) = cache.glob("removed-*.json")
    kept = file.read_text(encoding="utf-8")
    assert '"version": 4' in kept
    file.write_text(kept.replace('"came"', '"from_another_name"'), encoding="utf-8")
    assert _removed(repo, "gone", cache_dir=cache)["gone"].added == ("from_another_name",)
    file.write_text(
        kept.replace('"came"', '"from_another_name"').replace('"version": 4', '"version": 3'), encoding="utf-8"
    )
    assert _removed(repo, "gone", cache_dir=cache)["gone"].added == ("came",)


def test_a_shallow_clone_gives_no_history(repo: Path, tmp_path: Path) -> None:
    _put(repo, "a.py", "def gone():\n    pass\n")
    _commit(repo)
    _put(repo, "a.py", "")
    _commit(repo, "drop")
    clone = tmp_path / "clone"
    _git(tmp_path, "clone", "-q", "--depth", "1", f"file://{repo}", str(clone))
    assert git_history.history_state(repo) == "full"
    assert git_history.history_state(clone) == "shallow"
    reader = git_history.HistoryReader(clone)
    assert reader.renamed_path("a.py") is None
    reader.find_removed(["gone"], [["*.py"]])
    assert reader.removed("gone") is None


def test_a_partial_clone_is_its_own_history_state(repo: Path, tmp_path: Path) -> None:
    _put(repo, "a.py", "def gone():\n    pass\n")
    _commit(repo)
    _put(repo, "a.py", "")
    _commit(repo, "drop")
    partial = partial_clone(repo, tmp_path / "partial")
    assert git_history.partial_clone(partial)
    assert not git_history.partial_clone(repo)
    assert git_history.history_state(partial) == "partial"
    reader = git_history.HistoryReader(partial)
    assert reader.renamed_path("a.py") is None
    reader.find_removed(["gone"], [["*.py"]])
    assert reader.removed("gone") is None
    _git(partial, "config", "extensions.partialClone", "origin")
    _git(partial, "config", "remote.origin.promisor", "false")
    assert git_history.history_state(partial) == "partial"
    _git(partial, "config", "--unset", "extensions.partialClone")
    assert git_history.history_state(partial) == "full"
    both = tmp_path / "both"
    _git(tmp_path, "clone", "-q", "--filter=blob:none", "--depth", "1", "--no-local", f"file://{repo}", str(both))
    assert git_history.history_state(both) == "shallow"
    assert git_history.partial_clone(both)


@pytest.mark.parametrize(
    ("value", "partial"), [("yes", True), ("on", True), ("1", True), ("true", True), ("no", False)]
)
def test_any_boolean_spelling_of_promisor_makes_a_partial_clone(repo: Path, value: str, partial: bool) -> None:
    assert git_history.history_state(repo) == "full"
    _git(repo, "config", "remote.origin.promisor", value)
    assert git_history.partial_clone(repo) is partial
    assert git_history.history_state(repo) == ("partial" if partial else "full")


@pytest.mark.parametrize(
    ("chosen", "trees"),
    [
        ("blob:none", True),
        ("blob:limit=1m", True),
        ("tree:0", False),
        ("combine:blob:none+tree:1", False),
        (None, False),
    ],
)
def test_only_a_blob_filter_keeps_the_trees_a_path_history_needs(
    repo: Path, tmp_path: Path, chosen: str | None, trees: bool
) -> None:
    _put(repo, "a.py", "x\n")
    _commit(repo)
    partial = partial_clone(repo, tmp_path / "partial")
    _git(partial, "config", "--unset", "remote.origin.partialclonefilter")
    if chosen is not None:
        _git(partial, "config", "remote.origin.partialclonefilter", chosen)
    assert git_history.keeps_trees(partial) is trees
    assert git_history.path_history_readable(partial) is trees
    assert git_history.path_history_readable(repo)
    assert git_history.keeps_trees(repo)


def test_a_shallow_clone_cannot_read_a_path_history_even_when_it_keeps_trees(repo: Path, tmp_path: Path) -> None:
    _put(repo, "a.py", "x\n")
    _commit(repo)
    both = tmp_path / "both"
    _git(tmp_path, "clone", "-q", "--filter=blob:none", "--depth", "1", "--no-local", f"file://{repo}", str(both))
    assert git_history.keeps_trees(both)
    assert not git_history.path_history_readable(both)


def test_removed_paths_lists_every_deleted_and_renamed_away_path_in_one_scan(repo: Path, tmp_path: Path) -> None:
    for rel in ("a.py", "old/b.py", "keep.py", "side.py"):
        _put(repo, rel, f"{rel}\n")
    _commit(repo)
    (repo / "a.py").unlink()
    (repo / "new").mkdir()
    _git(repo, "mv", "old/b.py", "new/b.py")
    _commit(repo)
    base = _git(repo, "rev-parse", "--abbrev-ref", "HEAD")
    _git(repo, "switch", "-q", "-c", "side")
    (repo / "side.py").unlink()
    _commit(repo)
    _git(repo, "switch", "-q", base)
    _git(repo, "merge", "-q", "--no-ff", "-m", "merge", "side")
    assert git_history.removed_paths(repo) == ({"a.py", "old/b.py", "side.py"}, None)
    assert git_history.removed_paths(repo, timeout=0) == (None, "history_timeout")
    assert git_history.removed_paths(repo, max_commits=1) == (None, "history_too_long")
    head = (repo / ".git/HEAD").read_text(encoding="utf-8")
    (repo / ".git/HEAD").write_text("ref: refs/heads/no-such-branch\n", encoding="utf-8")
    assert git_history.removed_paths(repo) == (None, "history_unreadable")
    (repo / ".git/HEAD").write_text(head, encoding="utf-8")
    shallow = tmp_path / "shallow"
    _git(tmp_path, "clone", "-q", "--depth", "1", "--no-local", f"file://{repo}", str(shallow))
    assert git_history.removed_paths(shallow) == (None, None)


def _count_path_scans(monkeypatch: pytest.MonkeyPatch) -> list[Path]:
    scanned: list[Path] = []
    real = git_history._scan_removed_paths

    def counted(repo_root: Path, limit: int, timeout: float) -> git_history.RemovedPaths:
        scanned.append(repo_root)
        return real(repo_root, limit, timeout)

    monkeypatch.setattr(git_history, "_scan_removed_paths", counted)
    return scanned


def _deleted_repo(repo: Path) -> None:
    _put(repo, "a.py", "a\n")
    _put(repo, "keep.py", "k\n")
    _commit(repo)
    (repo / "a.py").unlink()
    _commit(repo)


def test_the_deleted_paths_are_kept_until_head_moves(
    repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _deleted_repo(repo)
    cache = tmp_path / "cache"
    scanned = _count_path_scans(monkeypatch)
    assert git_history.removed_paths(repo, cache_dir=cache) == ({"a.py"}, None)
    assert git_history.removed_paths(repo, cache_dir=cache) == ({"a.py"}, None)
    assert len(scanned) == 1
    (repo / "keep.py").unlink()
    _commit(repo)
    assert git_history.removed_paths(repo, cache_dir=cache) == ({"a.py", "keep.py"}, None)
    assert len(scanned) == 2
    assert git_history.removed_paths(repo, cache_dir=cache, max_commits=1) == (None, "history_too_long")
    assert git_history.removed_paths(repo, cache_dir=cache, max_commits=1) == (None, "history_too_long")
    assert len(scanned) == 3


def test_kept_deleted_paths_miss_under_other_code_or_a_replaced_history(
    repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _deleted_repo(repo)
    cache = tmp_path / "cache"
    git_history.removed_paths(repo, cache_dir=cache)
    scanned = _count_path_scans(monkeypatch)
    monkeypatch.setattr(git_history, "_analysis_code", lambda: "other code")
    assert git_history.removed_paths(repo, cache_dir=cache) == ({"a.py"}, None)
    assert len(scanned) == 1
    # HEAD stays, but git now reads the deleting commit as the one before it.
    _git(repo, "replace", "HEAD", "HEAD~1")
    assert git_history.removed_paths(repo, cache_dir=cache) == (frozenset(), None)
    assert len(scanned) == 2


def _replaced(repo: Path) -> None:
    """HEAD's deletion read away: git sees HEAD as the commit before it, which deletes nothing."""
    _deleted_repo(repo)
    _git(repo, "replace", "HEAD", "HEAD~1")


def _cached_then_uncached(repo: Path, cache: Path) -> tuple[git_history.RemovedPaths, git_history.RemovedPaths]:
    return git_history.removed_paths(repo, cache_dir=cache), git_history.removed_paths(repo)


def _first_then(repo: Path, tmp_path: Path, change: Callable[[], object]) -> git_history.RemovedPaths:
    """Keep the answer, make ``change``, and check the cached answer is what git now gives."""
    cache = tmp_path / "cache"
    before = git_history.removed_paths(repo, cache_dir=cache)
    change()
    cached, uncached = _cached_then_uncached(repo, cache)
    assert uncached != before
    assert cached == uncached
    return cached


def test_kept_deleted_paths_follow_the_grafts_file(repo: Path, tmp_path: Path) -> None:
    _deleted_repo(repo)
    head = _git(repo, "rev-parse", "HEAD")
    grafts = repo / ".git" / "info" / "grafts"
    assert _first_then(repo, tmp_path, lambda: grafts.write_text(f"{head}\n", encoding="utf-8")).paths == set()


def test_kept_deleted_paths_follow_a_relative_graft_file_setting(
    repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _deleted_repo(repo)
    head = _git(repo, "rev-parse", "HEAD")
    (repo / ".git" / "other-grafts").write_text(f"{head}\n", encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    assert _first_then(repo, tmp_path, lambda: monkeypatch.setenv("GIT_GRAFT_FILE", ".git/other-grafts")).paths == set()


def test_kept_deleted_paths_follow_git_no_replace_objects(
    repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _replaced(repo)
    assert _first_then(repo, tmp_path, lambda: monkeypatch.setenv("GIT_NO_REPLACE_OBJECTS", "1")).paths == {"a.py"}


def test_kept_deleted_paths_follow_the_replace_ref_base(
    repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _replaced(repo)
    assert _first_then(repo, tmp_path, lambda: monkeypatch.setenv("GIT_REPLACE_REF_BASE", "refs/other/")).paths == {
        "a.py"
    }


@pytest.mark.parametrize("where", ["repository", "environment"])
def test_kept_deleted_paths_follow_core_use_replace_refs(
    repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, where: str
) -> None:
    _replaced(repo)

    def turn_off() -> None:
        if where == "repository":
            _git(repo, "config", "core.useReplaceRefs", "false")
        else:
            monkeypatch.setenv("GIT_CONFIG_COUNT", "1")
            monkeypatch.setenv("GIT_CONFIG_KEY_0", "core.useReplaceRefs")
            monkeypatch.setenv("GIT_CONFIG_VALUE_0", "false")

    assert _first_then(repo, tmp_path, turn_off).paths == {"a.py"}


def test_kept_deleted_paths_follow_the_git_binary(repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _replaced(repo)
    real = shutil.which("git")
    assert real is not None
    wrapper = tmp_path / "bin" / "git"
    wrapper.parent.mkdir()
    wrapper.write_text(f'#!/bin/sh\nGIT_NO_REPLACE_OBJECTS=1 exec "{real}" "$@"\n', encoding="utf-8")
    wrapper.chmod(0o755)
    path = f"{wrapper.parent}{os.pathsep}{os.environ['PATH']}"
    assert _first_then(repo, tmp_path, lambda: monkeypatch.setenv("PATH", path)).paths == {"a.py"}


def test_kept_deleted_paths_belong_to_their_repository(
    repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _deleted_repo(repo)
    cache = tmp_path / "cache"
    git_history.removed_paths(repo, cache_dir=cache)
    copy = tmp_path / "copy"
    shutil.copytree(repo, copy)
    git_history._cache_path(cache, repo, (), "deleted").replace(git_history._cache_path(cache, copy, (), "deleted"))
    scanned = _count_path_scans(monkeypatch)
    assert git_history.removed_paths(copy, cache_dir=cache) == ({"a.py"}, None)
    assert len(scanned) == 1


def test_kept_deleted_paths_are_not_used_by_code_the_digest_does_not_describe(
    repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _deleted_repo(repo)
    monkeypatch.setattr(git_history, "_analysis_code", lambda: None)
    assert git_history.removed_paths(repo, cache_dir=tmp_path / "cache") == ({"a.py"}, None)
    assert not (tmp_path / "cache").exists()


def test_a_damaged_or_unwritable_deleted_paths_cache_is_a_miss(
    repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _deleted_repo(repo)
    cache = tmp_path / "cache"
    git_history.removed_paths(repo, cache_dir=cache)
    (kept,) = cache.glob("deleted-*.json")
    kept.write_text('{"version": 1, "key": ', encoding="utf-8")
    scanned = _count_path_scans(monkeypatch)
    assert git_history.removed_paths(repo, cache_dir=cache) == ({"a.py"}, None)
    blocked = tmp_path / "file"
    blocked.write_text("", encoding="utf-8")
    assert git_history.removed_paths(repo, cache_dir=blocked) == ({"a.py"}, None)
    assert git_history.removed_paths(repo, cache_dir=blocked) == ({"a.py"}, None)
    assert len(scanned) == 3


def test_a_deleted_submodule_is_listed_whatever_the_user_ignores(repo: Path, tmp_path: Path) -> None:
    sub = git_init(tmp_path / "sub")
    _git(sub, "commit", "-q", "--allow-empty", "-m", "s")
    _put(repo, "a.py", "a\n")
    _commit(repo)
    _git(repo, "-c", "protocol.file.allow=always", "submodule", "add", "-q", str(sub), "vendor/sub")
    _commit(repo)
    _git(repo, "rm", "-q", "vendor/sub")
    _commit(repo)
    _git(repo, "config", "diff.ignoreSubmodules", "all")
    assert git_history.removed_paths(repo) == ({"vendor/sub"}, None)


def test_a_snapshot_lacks_the_blobs_of_the_paths_that_changed_since_it(repo: Path, tmp_path: Path) -> None:
    _put(repo, "a.py", "one\n")
    _put(repo, "b.py", "same\n")
    first = _commit(repo)
    _put(repo, "a.py", "two\n")
    _put(repo, "c.py", "new\n")
    _commit(repo, "edit")
    _git(repo, "rm", "-q", "b.py")
    _commit(repo, "delete")
    partial = partial_clone(repo, tmp_path / "partial")
    assert git_history.lacks_objects(partial, first) is True
    assert git_history.lacks_objects(partial, "HEAD") is False
    assert git_history.lacks_objects(repo, first) is False
    assert git_history.lacks_objects(partial, "no-such-revision") is None
    assert git_history.show(partial, first, "a.py") is None


def test_a_blob_a_sparse_partial_clone_lacks_is_still_a_blob_and_never_an_absent_path(
    repo: Path, tmp_path: Path
) -> None:
    _put(repo, "sub/GNUmakefile", "lint:\n")
    _put(repo, "sub/Makefile", "build:\n")
    _put(repo, "docs/a.md", "x\n")
    _commit(repo)
    subprocess.run(["git", "config", "uploadpack.allowFilter", "true"], cwd=repo, check=True)
    clone = tmp_path / "clone"
    _git(tmp_path, "clone", "-q", "--filter=blob:none", "--no-checkout", "--no-local", f"file://{repo}", str(clone))
    _git(clone, "sparse-checkout", "set", "--no-cone", "/docs/", "/sub/Makefile")
    _git(clone, "checkout", "-q", "HEAD")
    repo.rename(tmp_path / "gone")
    assert not (clone / "sub" / "GNUmakefile").exists()
    assert git_history.show(clone, "HEAD", "sub/GNUmakefile") is None
    assert git_history.object_type(clone, "HEAD", "sub/GNUmakefile") == "blob"
    assert git_history.exists_at(clone, "HEAD", "sub/GNUmakefile")
    assert git_history.object_type(clone, "HEAD", "sub/") == "tree"
    assert git_history.object_type(clone, "HEAD", "sub/nope") is None
    assert git_history.object_type(clone, "HEAD", "") == "tree"


@pytest.mark.os_dependent
def test_every_git_stack_intel_starts_refuses_a_lazy_fetch(
    repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _put(repo, "a.py", "def gone():\n    pass\n")
    _commit(repo)
    _put(repo, "a.py", "")
    _commit(repo, "drop")
    monkeypatch.delenv("GIT_NO_LAZY_FETCH", raising=False)
    environments: list[Mapping[str, str]] = []
    run, popen = subprocess.run, subprocess.Popen

    def spy_run(argv: list[str], *args: *tuple[()], **kwargs: Unpack[RunOptions]) -> CompletedProcess[bytes]:
        environments.append(kwargs.get("env") or dict(os.environ))
        return run(argv, *args, **kwargs)

    def spy_popen(argv: list[str], *args: *tuple[()], **kwargs: Unpack[PopenOptions]) -> Popen[bytes]:
        environments.append(kwargs.get("env") or dict(os.environ))
        return popen(argv, *args, **kwargs)

    monkeypatch.setattr(subprocess, "run", spy_run)
    monkeypatch.setattr(subprocess, "Popen", spy_popen)
    monkeypatch.chdir(repo)
    git_history.git(repo, "status")
    git_history.removed_definitions(repo, ["gone"], ["*.py"])
    repo_files.list_repo_files(repo)
    cli.resolve_repo_root(None)
    make_runtime(repo, FakeAnalyzers(), code_files=[]).git_sha()
    assert len(environments) >= 5
    assert [env.get("GIT_NO_LAZY_FETCH") for env in environments] == ["1"] * len(environments)


def test_a_spent_budget_runs_no_git(repo: Path) -> None:
    _put(repo, "a.py", "def gone():\n    pass\n")
    _commit(repo)
    _git(repo, "rm", "-q", "a.py")
    _commit(repo, "drop")
    spent = git_history.Budget(0)
    assert spent.expired
    assert git_history.renamed_path(repo, "a.py", budget=spent) is None
    assert _removed(repo, "gone", budget=spent) == {}
    assert git_history.git(repo, "status", budget=spent) == (None, "")
    assert git_history.renamed_path(repo, "a.py", budget=git_history.Budget(None)) is None
    assert _removed(repo, "gone", budget=git_history.Budget(None)) != {}


def test_a_budget_follows_its_clock() -> None:
    now = [100.0]
    budget = git_history.Budget(5, clock=lambda: now[0])
    assert (budget.remaining(), budget.expired) == (5, False)
    now[0] = 103.0
    assert budget.remaining() == 2.0
    now[0] = 110.0
    assert (budget.remaining(), budget.expired) == (0.0, True)
    assert git_history.Budget(None).remaining() is None


def test_a_name_that_is_not_an_identifier_is_not_searched(repo: Path) -> None:
    _put(repo, "a.py", "def gone():\n    pass\n")
    _commit(repo)
    assert _removed(repo, "a.b", "x y", "", "(", ".*") == {}


@pytest.mark.os_dependent
def test_a_git_pass_that_outlives_the_budget_is_killed_and_leaves_only_a_partial_marker(
    repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _put(repo, "a.py", "def gone():\n    pass\n")
    _commit(repo)
    _put(repo, "a.py", "")
    _commit(repo, "drop")
    real = subprocess.Popen
    printed, fired = _kill_once_printed(monkeypatch, tmp_path)
    stall = "import sys, time; open(sys.argv[1], 'w').close(); time.sleep(60)"

    def stalled(argv: list[str], *args: *tuple[()], **kwargs: Unpack[PopenOptions]) -> Popen[bytes]:
        if _history_pass(argv):
            argv = [sys.executable, "-c", stall, str(printed)]
        return real(argv, *args, **kwargs)

    monkeypatch.setattr(git_history.subprocess, "Popen", stalled)
    assert _removed(repo, "gone", cache_dir=tmp_path / "cache", budget=git_history.Budget(600)) == {}
    assert fired == [600]
    [cached] = (tmp_path / "cache").glob("removed-*.json")
    assert '"partial": true' in cached.read_text().replace('":true', '": true')


@pytest.mark.os_dependent
def test_each_language_group_is_searched_in_turn_for_the_names_still_unfound(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _put(repo, "a.py", "def in_python():\n    pass\n")
    _put(repo, "b.js", "function inScript() {}\n")
    _commit(repo)
    _put(repo, "a.py", "")
    _put(repo, "b.js", "")
    _commit(repo, "drop both")
    runs: list[list[str]] = []
    real = subprocess.Popen

    def spy(argv: list[str], *args: *tuple[()], **kwargs: Unpack[PopenOptions]) -> Popen[bytes]:
        if _history_pass(argv):
            runs.append(argv)
        return real(argv, *args, **kwargs)

    monkeypatch.setattr(git_history.subprocess, "Popen", spy)
    groups = [["*.py"], ["*.js"], ["*.ts"]]
    reader = git_history.HistoryReader(repo)
    reader.find_removed(["in_python", "inScript"], groups)
    assert (reader.removed("in_python") is not None, reader.removed("inScript") is not None) == (True, True)
    assert len(runs) == 2
    assert not any("*.ts" in argv for argv in runs)


# One whole commit, then a second one git is still printing when the budget ends. The first is the commit
# the pass ends at (its first argument), so it is on git's walk; the second is on no walk.
STALLS_IN_THE_SECOND_COMMIT = (
    "import sys, time\n"
    "head = sys.argv[1]\n"
    "sys.stdout.write(f'\\x01abc1234\\t2026-01-01\\t{head}\\ndiff --git a/a.py b/a.py\\n@@ -1 +0,0 @@\\n-def "
    "early():\\n')\n"
    "sys.stdout.write('\\x01def5678\\t2025-12-31\\t' + '0' * 40 + '\\ndiff --git a/a.py b/a.py\\n@@ -3 +0,0 "
    "@@\\n-def other():\\n')\n"
    "sys.stdout.flush()\n"
    "open(sys.argv[2], 'w').close()\n"
    "time.sleep(60)\n"
)


def _kill_once_printed(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> tuple[Path, list[float]]:
    """Every ``Budget`` reads a clock that stands still until a stalled pass creates the returned file. Its
    watchdog then fires and the clock moves by the time it was given, so what a pass prints before it is
    cut does not depend on the speed of the machine. Also returns the times the fired watchdogs were given.
    """
    printed, now, fired = tmp_path / "printed", [0.0], list[float]()
    monkeypatch.setattr(git_history.Budget.__init__, "__defaults__", (lambda: now[0],))

    class Watchdog(threading.Thread):
        def __init__(self, interval: float, function: Callable[[], None]) -> None:
            super().__init__(daemon=True)
            self.interval, self.function, self.off = interval, function, threading.Event()

        @override
        def run(self) -> None:
            while not self.off.wait(0.01):
                if printed.exists():
                    printed.unlink()
                    now[0] += self.interval
                    fired.append(self.interval)
                    self.function()
                    return

        def cancel(self) -> None:
            self.off.set()

    monkeypatch.setattr(git_history.threading, "Timer", Watchdog)
    real_git = git_history.git

    def listed_without_a_budget(repo_root: Path, *args: str, **kwargs: Unpack[GitOptions]) -> tuple[int | None, str]:
        # A pass lists its commits while git prints: the clock must not move under a listing that has not started.
        if args[:1] == ("rev-list",):
            kwargs.pop("budget", None)
        return real_git(repo_root, *args, **kwargs)

    monkeypatch.setattr(git_history, "git", listed_without_a_budget)
    return printed, fired


def _stall(monkeypatch: pytest.MonkeyPatch, runs: list[list[str]], printed: Path) -> None:
    real = subprocess.Popen

    def stalled(argv: list[str], *args: *tuple[()], **kwargs: Unpack[PopenOptions]) -> Popen[bytes]:
        if _history_pass(argv):
            runs.append(argv)
            head = argv[argv.index("--") - 1].rpartition("..")[2]
            argv = [sys.executable, "-c", STALLS_IN_THE_SECOND_COMMIT, head, str(printed)]
        return real(argv, *args, **kwargs)

    monkeypatch.setattr(git_history.subprocess, "Popen", stalled)


def _seed_defined(
    repo: Path, cache: Path, *names: str, groups: tuple[tuple[str, ...], ...] = (("*.py", "*.js"),)
) -> None:
    """Keep ``names`` as the removed names at HEAD, so a pass over the whole history greps for them."""
    head = _git(repo, "rev-parse", "HEAD")
    for pathspecs in groups:
        git_history._save_defined(git_history._cache_path(cache, repo, pathspecs, "defined"), head, names)


@pytest.mark.os_dependent
def test_a_cut_short_pass_keeps_what_it_found_and_is_not_paid_for_again_at_the_same_head(
    repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _put(repo, "a.py", "def early():\n    pass\n")
    _commit(repo)
    runs: list[list[str]] = []
    printed, _ = _kill_once_printed(monkeypatch, tmp_path)
    _stall(monkeypatch, runs, printed)
    cache = tmp_path / "cache"
    _seed_defined(repo, cache, "early", "other")
    first = _removed(repo, "early", "other", cache_dir=cache, budget=git_history.Budget(600))
    assert {name: change.sha for name, change in first.items()} == {"early": "abc1234"}
    assert len(runs) == 1

    second = _removed(repo, "early", "other", cache_dir=cache, budget=git_history.Budget(600))
    assert second == first
    assert len(runs) == 1

    _put(repo, "a.py", "def early():\n    pass\n# more\n")
    _commit(repo, "next head")
    _seed_defined(repo, cache, "early", "other")
    _removed(repo, "other", cache_dir=cache, budget=git_history.Budget(600))
    assert len(runs) == 2


@pytest.mark.os_dependent
def test_a_changed_line_outside_any_files_diff_is_not_read(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _put(repo, "a.py", "def early():\n    pass\n")
    _commit(repo)
    real = subprocess.Popen
    no_file = "import sys; sys.stdout.write('\\x01abc1234\\t2026-01-01\\n@@ -1 +0,0 @@\\n-def early():\\n')"

    def without_a_file_line(argv: list[str], *args: *tuple[()], **kwargs: Unpack[PopenOptions]) -> Popen[bytes]:
        return real([sys.executable, "-c", no_file] if _history_pass(argv) else argv, *args, **kwargs)

    monkeypatch.setattr(git_history.subprocess, "Popen", without_a_file_line)
    assert _removed(repo, "early") == {}


PRINTS_A_FILE_AND_STALLS = (
    "import sys, time\nsys.stdout.buffer.write(open(sys.argv[1], 'rb').read())\nsys.stdout.flush()\n"
    "open(sys.argv[2], 'w').close()\ntime.sleep(60)\n"
)


@pytest.mark.os_dependent
def test_a_commit_the_budget_cut_short_is_no_removal(
    repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The commit moves ``moved`` from a.py to z.py, and git is killed between the two files: what it
    printed by then is a removal, which must be neither answered nor kept as the name's answer.
    """
    _put(repo, "a.py", "def moved():\n    pass\n")
    _commit(repo)
    _put(repo, "a.py", "")
    _put(repo, "z.py", "def moved():\n    pass\n")
    _commit(repo, "move")
    real = subprocess.Popen
    printed_by_then = tmp_path / "cut.patch"
    printed, _ = _kill_once_printed(monkeypatch, tmp_path)

    def killed_between_the_files(argv: list[str], *args: *tuple[()], **kwargs: Unpack[PopenOptions]) -> Popen[bytes]:
        if _history_pass(argv):
            whole, _ = real(argv, stdout=subprocess.PIPE, env=kwargs.get("env")).communicate()
            before, removal, after = whole.partition(b"-def moved():\n")
            assert removal
            assert b"+def moved():" in after
            assert b"+def moved():" not in before
            printed_by_then.write_bytes(before + removal)
            argv = [sys.executable, "-c", PRINTS_A_FILE_AND_STALLS, str(printed_by_then), str(printed)]
        return real(argv, *args, **kwargs)

    monkeypatch.setattr(git_history.subprocess, "Popen", killed_between_the_files)
    cache = tmp_path / "cache"
    assert _removed(repo, "moved", cache_dir=cache, budget=git_history.Budget(600)) == {}
    assert printed_by_then.exists()
    [cached] = cache.glob("removed-*.json")
    assert '"partial": true' in cached.read_text().replace('":true', '": true')
    monkeypatch.setattr(git_history.subprocess, "Popen", real)
    assert _removed(repo, "moved", cache_dir=cache) == {}
    _put(repo, "z.py", "def moved():\n    pass\n# more\n")
    _commit(repo, "next head")
    assert _removed(repo, "moved", cache_dir=cache) == {}


@pytest.mark.os_dependent
def test_a_capped_search_stops_at_its_cap_and_is_tried_once_per_head(
    repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _put(repo, "a.py", "def early():\n    pass\n")
    _commit(repo)
    runs: list[list[str]] = []
    printed, fired = _kill_once_printed(monkeypatch, tmp_path)
    _stall(monkeypatch, runs, printed)
    cache = tmp_path / "cache"
    groups = [["*.py"], ["*.js"]]
    _seed_defined(repo, cache, "early", "other", groups=(("*.py",), ("*.js",)))
    reader = git_history.HistoryReader(repo, cache_dir=cache, budget=git_history.Budget(3600))
    reader.find_removed(["early", "other"], groups, seconds=600)
    assert fired == [600]
    assert (reader.removed("early") is not None, len(runs)) == (True, 1)
    assert not reader.budget.expired
    again = git_history.HistoryReader(repo, cache_dir=cache, budget=git_history.Budget(3600))
    again.find_removed(["early", "other"], groups, seconds=600)
    assert (again.removed("early") is not None, len(runs)) == (True, 1)
    _put(repo, "a.py", "def early():\n    pass\n# more\n")
    _commit(repo, "next head")
    _seed_defined(repo, cache, "early", "other", groups=(("*.py",), ("*.js",)))
    git_history.HistoryReader(repo, cache_dir=cache).find_removed(["other"], groups, seconds=600)
    assert len(runs) == 2


@pytest.mark.os_dependent
def test_the_scan_never_runs_a_text_conversion_or_an_external_diff(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _put(repo, "a.py", "def x():\n    pass\n")
    _commit(repo)
    runs: list[list[str]] = []
    real = subprocess.Popen

    def spy(argv: list[str], *args: *tuple[()], **kwargs: Unpack[PopenOptions]) -> Popen[bytes]:
        if _history_pass(argv):
            runs.append(argv)
        return real(argv, *args, **kwargs)

    monkeypatch.setattr(git_history.subprocess, "Popen", spy)
    _removed(repo, "x")
    assert {"--no-textconv", "--no-ext-diff"} <= set(runs[0])


def test_a_rename_is_found_when_the_repository_root_is_a_subdirectory(repo: Path) -> None:
    _put(repo, "sub/docs/install.md", GUIDE)
    _put(repo, "other.txt", "x\n")
    _commit(repo)
    _git(repo, "mv", "sub/docs/install.md", "sub/docs/setup.md")
    sha = _commit(repo, "move")
    found = git_history.renamed_path(repo / "sub", "docs/install.md")
    assert found == git_history.Rename("docs/install.md", "docs/setup.md", sha, 100)
    assert git_history.HistoryReader(repo / "sub").renamed_path("docs/install.md") == found


def test_concurrent_cache_writers_use_different_temporary_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    written: list[str] = []
    real = Path.replace

    def spy(self: Path, target: Path) -> Path:
        written.append(self.name)
        return real(self, target)

    monkeypatch.setattr(Path, "replace", spy)
    entry = {"n": git_history._Cached("abc", None)}
    for ident in (1, 2):
        monkeypatch.setattr(git_history.threading, "get_ident", lambda ident=ident: ident)
        git_history._save_cache(tmp_path / "removed-x.json", entry)
    assert len(set(written)) == 2


def test_one_ancestry_check_serves_every_name_cached_at_the_same_commit(
    repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cache = tmp_path / "cache"
    _put(repo, "a.py", "def a():\n    pass\n\n\ndef b():\n    pass\n")
    _commit(repo)
    _removed(repo, "a", "b", cache_dir=cache)
    _put(repo, "a.py", "def a():\n    pass\n\n\ndef b():\n    pass\n# next\n")
    _commit(repo, "next")
    calls: list[tuple[str, ...]] = []
    real = git_history.git

    def spy(root: Path, *args: str, **kwargs: Unpack[GitOptions]) -> tuple[int | None, str]:
        calls.append(args)
        return real(root, *args, **kwargs)

    monkeypatch.setattr(git_history, "git", spy)
    _removed(repo, "a", "b", cache_dir=cache)
    assert [c for c in calls if c[0] == "merge-base"] != []
    assert len([c for c in calls if c[0] == "merge-base"]) == 1


def _rename_history(repo: Path) -> list[str]:
    """A rename, a deletion, a rename then a deletion, a path deleted then added again and renamed, one
    renamed then added again and deleted, and a deletion inside a merge; the paths to ask, one of them
    never present.
    """
    _put(repo, "a.md", GUIDE)
    _put(repo, "old.md", "old\n" * 5)
    _put(repo, "c.md", GUIDE.replace("line", "row"))
    _put(repo, "e.md", "merged away\n" * 5)
    _put(repo, "back.md", GUIDE.replace("line", "item"))
    _put(repo, "again.md", GUIDE.replace("line", "entry"))
    _commit(repo, "start")
    _git(repo, "mv", "a.md", "b.md")
    _commit(repo, "a to b")
    _git(repo, "rm", "-q", "old.md", "back.md")
    _git(repo, "mv", "again.md", "moved.md")
    _commit(repo, "drop old and back, move again")
    _put(repo, "back.md", GUIDE.replace("line", "item"))
    _put(repo, "again.md", "added again\n" * 5)
    _commit(repo, "add back and again")
    _git(repo, "mv", "back.md", "returned.md")
    _git(repo, "rm", "-q", "again.md")
    _commit(repo, "back to returned, drop again")
    _git(repo, "mv", "c.md", "d.md")
    _commit(repo, "c to d")
    _git(repo, "rm", "-q", "d.md")
    _commit(repo, "drop d")
    _git(repo, "checkout", "-q", "-b", "side")
    _put(repo, "side.md", "side\n")
    _commit(repo, "side")
    _git(repo, "checkout", "-q", "-")
    _git(repo, "merge", "-q", "--no-commit", "--no-ff", "side")
    _git(repo, "rm", "-q", "e.md")
    _git(repo, "commit", "-q", "-m", "merge, dropping e")
    return ["a.md", "b.md", "old.md", "c.md", "d.md", "e.md", "back.md", "again.md", "never.md"]


def _log_passes(
    monkeypatch: pytest.MonkeyPatch, stall: Callable[[list[str]], list[str]] | None = None
) -> list[list[str]]:
    """Record each ``git log`` pass of the rename map; ``stall`` may replace the command it runs."""
    runs: list[list[str]] = []
    real = subprocess.Popen

    def spy(argv: list[str], *args: *tuple[()], **kwargs: Unpack[PopenOptions]) -> Popen[bytes]:
        if "--diff-filter=ADR" in argv:
            runs.append(argv)
            if stall is not None:
                argv = stall(argv)
        return real(argv, *args, **kwargs)

    monkeypatch.setattr(git_history.subprocess, "Popen", spy)
    return runs


def _answers(repo: Path, paths: list[str], cache: Path | None = None) -> dict[str, git_history.Rename | None]:
    reader = git_history.HistoryReader(repo, cache_dir=cache)
    return {path: reader.renamed_path(path) for path in paths}


def _alone(repo: Path, paths: list[str]) -> dict[str, git_history.Rename | None]:
    return {path: git_history.renamed_path(repo, path) for path in paths}


def _asked_alone(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Record each path ``HistoryReader.renamed_path`` asks git on its own."""
    asked: list[str] = []
    real = git_history._renamed_alone

    def spy(root: Path, path: str, budget: git_history.Budget | None) -> tuple[bool, git_history.Rename | None, str]:
        asked.append(path)
        return real(root, path, budget)

    monkeypatch.setattr(git_history, "_renamed_alone", spy)
    return asked


def _on(monkeypatch: pytest.MonkeyPatch, day: int) -> None:
    for name in ("GIT_AUTHOR_DATE", "GIT_COMMITTER_DATE"):
        monkeypatch.setenv(name, f"2020-01-{day:02d}T12:00:00Z")


def test_the_rename_map_gives_what_the_log_of_each_path_gives(repo: Path, tmp_path: Path) -> None:
    paths = _rename_history(repo)
    found = git_history.renames(repo)
    assert found.complete
    assert _answers(repo, paths) == _alone(repo, paths)
    assert _answers(repo, paths)["a.md"] == git_history.Rename(
        "a.md", "b.md", _git(repo, "log", "-1", "--format=%h", ":/a to b"), 100
    )
    assert _answers(repo, paths)["back.md"] is not None
    assert _answers(repo, paths, tmp_path / "cache") == _alone(repo, paths)
    assert _answers(repo, paths, tmp_path / "cache") == _alone(repo, paths)


def test_a_side_branch_deletion_newer_than_the_mainline_rename_keeps_the_rename(
    repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _on(monkeypatch, 1)
    _put(repo, "X.md", GUIDE)
    _commit(repo, "start")
    _git(repo, "checkout", "-q", "-b", "side")
    _on(monkeypatch, 3)
    _git(repo, "rm", "-q", "X.md")
    _commit(repo, "side drops X")
    _git(repo, "checkout", "-q", "-")
    _on(monkeypatch, 2)
    _git(repo, "mv", "X.md", "Y.md")
    _commit(repo, "X to Y")
    _on(monkeypatch, 4)
    _git(repo, "merge", "-q", "--no-edit", "-s", "ours", "side")
    assert _alone(repo, ["X.md"])["X.md"] is not None
    assert _answers(repo, ["X.md"]) == _alone(repo, ["X.md"])
    cache = tmp_path / "cache"
    assert _answers(repo, ["X.md"], cache) == _alone(repo, ["X.md"])
    monkeypatch.setattr(git_history, "_renamed_alone", lambda *args, **kwargs: pytest.fail("asked again"))
    assert _answers(repo, ["X.md"], cache) == {"X.md": git_history.Rename("X.md", "Y.md", ANY, 100)}


@pytest.mark.os_dependent
def test_a_map_extended_past_a_merge_of_an_older_side_branch_gives_what_a_whole_pass_gives(
    repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _on(monkeypatch, 1)
    _put(repo, "X.md", GUIDE)
    _commit(repo, "start")
    _git(repo, "checkout", "-q", "-b", "side")
    _on(monkeypatch, 3)
    _git(repo, "rm", "-q", "X.md")
    _commit(repo, "side drops X")
    _git(repo, "checkout", "-q", "-")
    _on(monkeypatch, 5)
    _git(repo, "mv", "X.md", "Y.md")
    _commit(repo, "X to Y")
    cache = tmp_path / "cache"
    assert _answers(repo, ["X.md"], cache)["X.md"] is not None
    _on(monkeypatch, 6)
    _git(repo, "merge", "-q", "--no-edit", "-s", "ours", "side")
    runs = _log_passes(monkeypatch)
    extended = _answers(repo, ["X.md"], cache)
    assert ".." in runs[0][-2]
    assert extended == _answers(repo, ["X.md"]) == _alone(repo, ["X.md"])
    assert extended["X.md"] is not None


@pytest.mark.os_dependent
def test_the_rename_map_is_read_once_per_head_and_then_only_for_the_new_commits(
    repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    paths = _rename_history(repo)
    cache = tmp_path / "cache"
    runs = _log_passes(monkeypatch)
    first = _answers(repo, paths, cache)
    assert _answers(repo, paths, cache) == first
    assert len(runs) == 1
    before = _git(repo, "rev-parse", "HEAD")
    _git(repo, "mv", "b.md", "f.md")
    _commit(repo, "b to f")
    later = _answers(repo, [*paths, "f.md"], cache)
    assert runs[-1][-2] == f"{before}..{_git(repo, 'rev-parse', 'HEAD')}"
    assert later == _alone(repo, [*paths, "f.md"])
    assert later["b.md"] is not None

    _git(repo, "commit", "-q", "--amend", "-m", "rewritten")
    rewritten = _answers(repo, paths, cache)
    assert runs[-1][-2] == _git(repo, "rev-parse", "HEAD")
    assert rewritten == _alone(repo, paths)
    assert len(runs) == 3


def test_a_kept_rename_is_abbreviated_as_a_fresh_lookup_would(repo: Path, tmp_path: Path) -> None:
    paths = _rename_history(repo)
    cache = tmp_path / "cache"
    _answers(repo, paths, cache)
    _git(repo, "config", "core.abbrev", "12")
    answers = _answers(repo, paths, cache)
    assert answers == _alone(repo, paths)
    renamed = answers["a.md"]
    assert renamed is not None
    assert len(renamed.sha) == 12


@pytest.mark.parametrize("damage", ["garbage", "truncated", "wrong shape"])
def test_a_damaged_rename_map_is_read_again(repo: Path, tmp_path: Path, damage: str) -> None:
    paths = _rename_history(repo)
    cache = tmp_path / "cache"
    _answers(repo, paths, cache)
    [kept] = cache.glob("renames-*.json")
    text = kept.read_text()
    kept.write_text(
        {
            "garbage": "not json",
            "truncated": text[: len(text) // 2],
            "wrong shape": text.replace('"todo": []', '"todo": 3'),
        }[damage]
    )
    assert _answers(repo, paths, cache) == _alone(repo, paths)
    assert git_history.renames(repo, cache_dir=cache).complete


def _cut_after_the_newest(repo: Path, tmp_path: Path) -> tuple[Path, str]:
    """A file of what the rename pass prints up to the start of its second commit, and the first's name."""
    listing = [
        "log",
        "--no-merges",
        "-M",
        "--diff-filter=ADR",
        "--raw",
        "--no-abbrev",
        "-z",
        "--format=\x01%H %ct",
        "HEAD",
    ]
    whole = subprocess.run(["git", "-C", str(repo), *listing], capture_output=True, check=True).stdout
    first, _, rest = whole[1:].partition(b"\x01")
    printed_by_then = tmp_path / "cut.log"
    printed_by_then.write_bytes(b"\x01" + first + b"\x01" + rest[:20])
    return printed_by_then, first.partition(b" ")[0].decode()


@pytest.mark.os_dependent
def test_a_rename_map_cut_short_leaves_budget_for_the_lookups_and_searches_after_it(
    repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    paths = _rename_history(repo)
    _put(repo, "a.py", "def gone():\n    pass\n")
    _commit(repo, "add gone")
    _put(repo, "a.py", "")
    _commit(repo, "drop gone")
    real_popen = subprocess.Popen
    printed_by_then, newest = _cut_after_the_newest(repo, tmp_path)
    printed, _ = _kill_once_printed(monkeypatch, tmp_path)
    stall = [sys.executable, "-c", PRINTS_A_FILE_AND_STALLS, str(printed_by_then), str(printed)]
    runs = _log_passes(monkeypatch, lambda argv: stall)
    cache = tmp_path / "cache"
    expected = git_history.renamed_path(repo, "a.md")
    asked = _asked_alone(monkeypatch)
    reader = git_history.HistoryReader(repo, cache_dir=cache, budget=git_history.Budget(600))
    assert reader.renamed_path("a.md") == expected is not None
    assert asked == ["a.md"]
    reader.find_removed(["gone"], [("*.py",)])
    assert reader.removed("gone") is not None
    assert len(runs) == 1
    [kept] = (json.loads(path.read_text()) for path in cache.glob("renames-*.json"))
    assert (kept["base"], kept["todo"][0][1]) == (None, newest)

    monkeypatch.setattr(git_history.subprocess, "Popen", real_popen)
    runs = _log_passes(monkeypatch)
    resumed = git_history.renames(repo, cache_dir=cache)
    assert resumed.complete
    skip = _git(repo, "rev-list", "--no-merges", "HEAD").split().index(newest) + 1
    assert f"--skip={skip}" in runs[0]
    assert _answers(repo, paths, cache) == _alone(repo, paths)


@pytest.mark.os_dependent
def test_a_rename_map_cut_short_carries_over_to_a_head_that_descends_from_it(
    repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    paths = _rename_history(repo)
    real_popen = subprocess.Popen
    printed_by_then, newest = _cut_after_the_newest(repo, tmp_path)
    printed, _ = _kill_once_printed(monkeypatch, tmp_path)
    stall = [sys.executable, "-c", PRINTS_A_FILE_AND_STALLS, str(printed_by_then), str(printed)]
    _log_passes(monkeypatch, lambda argv: stall)
    cache = tmp_path / "cache"
    assert not git_history.renames(repo, cache_dir=cache, budget=git_history.Budget(600)).complete
    cut_at = _git(repo, "rev-parse", "HEAD")
    _git(repo, "mv", "b.md", "f.md")
    _commit(repo, "b to f")
    monkeypatch.setattr(git_history.subprocess, "Popen", real_popen)
    runs = _log_passes(monkeypatch)
    assert git_history.renames(repo, cache_dir=cache).complete
    assert runs[0][-2] == f"{cut_at}..{_git(repo, 'rev-parse', 'HEAD')}"
    skip = _git(repo, "rev-list", "--no-merges", cut_at).split().index(newest) + 1
    assert (runs[1][-2], f"--skip={skip}" in runs[1]) == (cut_at, True)
    assert _answers(repo, [*paths, "f.md"], cache) == _alone(repo, [*paths, "f.md"])


@pytest.mark.os_dependent
def test_the_git_calls_of_the_rename_hints_do_not_grow_with_the_stale_paths(
    repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _rename_history(repo)
    calls: list[list[str]] = []
    real_run, real_popen = subprocess.run, subprocess.Popen

    def spy_run(argv: list[str], *args: *tuple[()], **kwargs: Unpack[RunOptions]) -> CompletedProcess[bytes]:
        calls.append(argv)
        return real_run(argv, *args, **kwargs)

    def spy_popen(argv: list[str], *args: *tuple[()], **kwargs: Unpack[PopenOptions]) -> Popen[bytes]:
        calls.append(argv)
        return real_popen(argv, *args, **kwargs)

    monkeypatch.setattr(git_history.subprocess, "run", spy_run)
    monkeypatch.setattr(git_history.subprocess, "Popen", spy_popen)
    counts = []
    for stale in (10, 300):
        calls.clear()
        reader = git_history.HistoryReader(repo, cache_dir=tmp_path / f"cache-{stale}")
        for n in range(stale):
            reader.renamed_path(f"docs/gone-{n}.md")
        counts.append(len(calls))
    assert counts[0] == counts[1]


def _renamed_on_both_sides(repo: Path, monkeypatch: pytest.MonkeyPatch, *, side_renames: bool) -> None:
    """X.md renamed to Y.md on the mainline (day 2); on a side branch deleted (day 3), or first renamed to
    Z.md (day 3) and Z.md deleted (day 4); the side branch merged, keeping the mainline's tree.
    """
    _on(monkeypatch, 1)
    _put(repo, "X.md", GUIDE)
    _put(repo, "keep.md", "keep\n")
    _commit(repo, "start")
    _git(repo, "checkout", "-q", "-b", "side")
    _on(monkeypatch, 3)
    if side_renames:
        _git(repo, "mv", "X.md", "Z.md")
        _commit(repo, "side moves X to Z")
        _on(monkeypatch, 4)
        _git(repo, "rm", "-q", "Z.md")
        _commit(repo, "side drops Z")
    else:
        _git(repo, "rm", "-q", "X.md")
        _commit(repo, "side drops X")
    _git(repo, "checkout", "-q", "-")
    _on(monkeypatch, 2)
    _git(repo, "mv", "X.md", "Y.md")
    _commit(repo, "X to Y")
    _on(monkeypatch, 5)
    _git(repo, "merge", "-q", "--no-edit", "-s", "ours", "side")


def test_a_rename_chain_through_a_side_branch_keeps_the_mainline_rename(
    repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _renamed_on_both_sides(repo, monkeypatch, side_renames=True)
    expected = _alone(repo, ["X.md", "Z.md"])
    assert expected["X.md"] is not None
    assert expected["X.md"].new == "Y.md"
    assert git_history.renames(repo).complete
    assert _answers(repo, ["X.md", "Z.md"], tmp_path / "cache") == expected


@pytest.mark.os_dependent
def test_a_rename_map_cut_short_asks_a_path_a_side_branch_deleted_on_its_own(
    repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _renamed_on_both_sides(repo, monkeypatch, side_renames=False)
    expected = git_history.renamed_path(repo, "X.md")
    assert expected is not None
    printed_by_then, _ = _cut_after_the_newest(repo, tmp_path)
    printed, _ = _kill_once_printed(monkeypatch, tmp_path)
    stall = [sys.executable, "-c", PRINTS_A_FILE_AND_STALLS, str(printed_by_then), str(printed)]
    _log_passes(monkeypatch, lambda argv: stall)
    asked = _asked_alone(monkeypatch)
    reader = git_history.HistoryReader(repo, cache_dir=tmp_path / "cache", budget=git_history.Budget(600))
    assert reader.renamed_path("X.md") == expected
    assert asked == ["X.md"]


def test_a_path_deleted_once_in_a_history_with_merges_is_answered_from_the_map(
    repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    paths = _rename_history(repo)
    expected = _alone(repo, ["a.md", "old.md", "never.md"])
    asked = _asked_alone(monkeypatch)
    assert _answers(repo, ["a.md", "old.md", "never.md"], tmp_path / "cache") == expected
    assert asked == []
    assert _answers(repo, paths, tmp_path / "cache") == _alone(repo, paths)


def test_a_rename_map_git_cannot_extend_keeps_its_cache(
    repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    paths = _rename_history(repo)
    cache = tmp_path / "cache"
    _answers(repo, paths, cache)
    [kept] = cache.glob("renames-*.json")
    before = kept.read_bytes()
    _git(repo, "mv", "b.md", "f.md")
    _commit(repo, "b to f")
    real_is_ancestor = git_history._is_ancestor
    monkeypatch.setattr(git_history, "_is_ancestor", lambda *args: None)
    assert not git_history.renames(repo, cache_dir=cache).complete
    assert kept.read_bytes() == before
    monkeypatch.setattr(git_history, "_is_ancestor", real_is_ancestor)
    real_git = git_history.git

    def no_config(root: Path, *args: str, **kwargs: Unpack[GitOptions]) -> tuple[int | None, str]:
        return (None, "") if args[:1] == ("config",) and "diff.renameLimit" in args else real_git(root, *args, **kwargs)

    monkeypatch.setattr(git_history, "git", no_config)
    assert git_history.renames(repo, cache_dir=cache).complete
    assert kept.read_bytes() == before


def test_a_lookup_git_failed_is_not_kept(repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _renamed_on_both_sides(repo, monkeypatch, side_renames=True)
    expected = git_history.renamed_path(repo, "X.md")
    cache = tmp_path / "cache"
    real_git = git_history.git

    def failing_show(root: Path, *args: str, **kwargs: Unpack[GitOptions]) -> tuple[int | None, str]:
        return (128, "") if args[:1] == ("show",) else real_git(root, *args, **kwargs)

    monkeypatch.setattr(git_history, "git", failing_show)
    assert _answers(repo, ["X.md"], cache) == {"X.md": None}
    monkeypatch.setattr(git_history, "git", real_git)
    assert _answers(repo, ["X.md"], cache) == {"X.md": expected}


def test_a_rename_map_kept_at_a_head_git_pruned_is_read_again(repo: Path, tmp_path: Path) -> None:
    paths = _rename_history(repo)
    cache = tmp_path / "cache"
    assert git_history.renames(repo, cache_dir=cache).complete
    _git(repo, "commit", "-q", "--amend", "-m", "rewritten")
    _git(repo, "reflog", "expire", "--expire=now", "--all")
    _git(repo, "gc", "-q", "--prune=now")
    for _ in range(2):
        assert git_history.renames(repo, cache_dir=cache).complete
    assert _answers(repo, paths, cache) == _alone(repo, paths)


def test_the_answered_renames_are_abbreviated_in_one_call(
    repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    paths = _rename_history(repo)
    expected = _alone(repo, paths)
    reader = git_history.HistoryReader(repo, cache_dir=tmp_path / "cache")
    calls: list[tuple[str, ...]] = []
    real = git_history.git_bytes

    def spy(root: Path, *args: str, **kwargs: Unpack[GitOptions]) -> tuple[int | None, bytes]:
        calls.append(args)
        return real(root, *args, **kwargs)

    monkeypatch.setattr(git_history, "git_bytes", spy)
    reader.renamed_paths(paths)
    abbreviations = [args for args in calls if "--no-walk=unsorted" in args]
    assert len(abbreviations) == 1
    calls.clear()
    assert {path: reader.renamed_path(path) for path in paths} == expected
    assert calls == []


def test_a_hint_from_the_map_is_abbreviated_after_the_lookups_spent_their_share(
    repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _put(repo, "a.md", GUIDE)
    _put(repo, "y.md", "y\n" * 5)
    _commit(repo, "start")
    _git(repo, "checkout", "-q", "-b", "side")
    _git(repo, "rm", "-q", "y.md")
    _commit(repo, "side drops y")
    _git(repo, "checkout", "-q", "-")
    _git(repo, "rm", "-q", "y.md")
    _git(repo, "mv", "a.md", "b.md")
    _commit(repo, "main drops y, a to b")
    _git(repo, "merge", "-q", "--no-edit", "side")
    expected = git_history.renamed_path(repo, "a.md")

    now = [0.0]
    monkeypatch.setattr(git_history.Budget.__init__, "__defaults__", (lambda: now[0],))

    def slow(root: Path, path: str, budget: git_history.Budget | None) -> tuple[bool, None, str]:
        now[0] += (budget.remaining() or 0.0) if budget is not None else 0.0
        return False, None, ""

    monkeypatch.setattr(git_history, "_renamed_alone", slow)
    reader = git_history.HistoryReader(repo, cache_dir=tmp_path / "cache", budget=git_history.Budget(600))
    reader.renamed_paths(["y.md", "a.md"])
    assert not reader.budget.expired
    assert reader.renamed_path("a.md") == expected is not None


def test_a_commit_git_does_not_have_leaves_the_others_abbreviated(repo: Path) -> None:
    paths = _rename_history(repo)
    reader = git_history.HistoryReader(repo)
    reader.renamed_paths(paths)
    sha = _git(repo, "rev-parse", "HEAD")
    reader._short.clear()
    reader._abbreviate({"1" * 40, sha})
    assert reader._short == {sha: _git(repo, "log", "-1", "--format=%h", "HEAD")}


_LATIN1 = "caf\udce9.py"
_HELD = {
    "first.py": b"one\n",
    "empty.py": b"",
    "with space.py": b"two\n",
    _LATIN1: b"three\n",
    "link": b"first.py",
    "dir": None,
    "sub": None,
    "unfetched-sub": None,
    "gone.py": None,
    "gone with space.py": None,
    "gone blob 5": None,
    "last.py": b"no newline at the end",
}


def _index(repo: Path, mode: str, object_id: str, path: str) -> None:
    entry = os.fsencode(f"{mode} {object_id}\t{path}\0")
    subprocess.run(["git", "update-index", "-z", "--index-info"], cwd=repo, input=entry, check=True)


@pytest.mark.parametrize("rev", ["HEAD", ""], ids=["commit", "index"])
@pytest.mark.parametrize("order", [list(_HELD), list(reversed(_HELD))], ids=["forward", "backward"])
def test_a_batch_read_answers_each_path_as_a_read_of_its_own(repo: Path, rev: str, order: list[str]) -> None:
    _put(repo, "dir/inner.py", "x\n")
    _commit(repo)
    head = _git(repo, "rev-parse", "HEAD").strip()
    for path, data in _HELD.items():
        if data is not None:
            object_id = subprocess.run(
                ["git", "hash-object", "-w", "--stdin"], cwd=repo, input=data, check=True, capture_output=True
            ).stdout.decode()
            _index(repo, "120000" if path == "link" else "100644", object_id.strip(), path)
    # A commit this repository has, whose answer carries its content, and one it lacks.
    _index(repo, "160000", head, "sub")
    _index(repo, "160000", "1" * 40, "unfetched-sub")
    _git(repo, "commit", "-q", "-m", "held")

    held = git_history.batch_blobs(repo, rev, order)

    assert held == {path: _HELD[path] for path in order}
    assert held == {path: git_history.show(repo, rev, path) for path in order}


_TYPED = {
    "file": "dir/inner.py",
    "directory": "other",
    "directory-and-a-path-in-it": "dir",
    "submodule": "sub",
    "symlink": "link",
    "missing": "gone.py",
    "missing-under-a-file": "a b.py/x",
    "space": "a b.py",
    "pattern-characters": "[x]*.py",
    "not-utf-8": os.fsdecode(b"caf\xe9.py"),
}


@pytest.mark.parametrize("order", [list(_TYPED), list(reversed(_TYPED))], ids=["forward", "backward"])
def test_many_types_are_each_answered_as_one_asked_on_its_own(repo: Path, order: list[str]) -> None:
    _put(repo, "dir/inner.py", "x\n")
    _put(repo, "other/inner.py", "x\n")
    _put(repo, "[x]*.py", "x\n")
    _put(repo, "x.py", "x\n")
    _put(repo, "a b.py", "x\n")
    _commit(repo)
    blob = _git(repo, "rev-parse", "HEAD:x.py").strip()
    _index(repo, "120000", blob, "link")
    _index(repo, "100644", blob, _TYPED["not-utf-8"])
    _index(repo, "160000", _git(repo, "rev-parse", "HEAD").strip(), "sub")
    _git(repo, "commit", "-q", "-m", "typed")
    paths = [_TYPED[name] for name in order]

    held = git_history.object_types(repo, "HEAD", paths)

    # git does not list a directory asked beside a path in it, so both such are left to reads of their own.
    assert held == {
        path: git_history.object_type(repo, "HEAD", path) for path in paths if path not in ("dir", "a b.py")
    }


@pytest.mark.parametrize(("code", "paths"), [(0, []), (128, ["a.py"])], ids=["nothing-asked", "git-failed"])
def test_types_git_cannot_say_are_left_out(
    repo: Path, monkeypatch: pytest.MonkeyPatch, code: int, paths: list[str]
) -> None:
    monkeypatch.setattr(git_history, "git_bytes", lambda *_, **__: (code, b""))

    assert git_history.object_types(repo, "HEAD", paths) == {}


def test_a_path_with_a_newline_is_left_to_a_read_of_its_own(repo: Path) -> None:
    _put(repo, "a.py", "x\n")
    _commit(repo)

    assert git_history.batch_blobs(repo, "HEAD", ["a.py", "b\nc.py", "a.py"]) == {"a.py": b"x\n"}


@pytest.mark.parametrize(
    ("code", "out", "held"),
    [
        (0, b"", {}),
        (128, b"0123 blob 1\nx\n0123 blob 1\ny\n", {}),
        (0, b"0123 tag 2\nxx\n0123 blob 1\ny\n", {"a": None, "b": b"y"}),
        (0, b"HEAD:a ambiguous\n0123 blob 1\ny\n", {"a": None, "b": b"y"}),
        (0, b"HEAD:a blob 5 missing\n0123 blob 1\ny\n", {"a": None, "b": b"y"}),
        (0, b"0123 blob 1\nx\n0123 blob 9\nshort", {"a": b"x"}),
        (0, b"0123 blob 1\nx\n0123 bl", {"a": b"x"}),
    ],
    ids=["nothing", "git-failed", "tag", "ambiguous", "missing-many-words", "cut-in-content", "cut-in-header"],
)
def test_each_form_of_a_batch_answer(
    repo: Path, monkeypatch: pytest.MonkeyPatch, code: int, out: bytes, held: dict[str, bytes | None]
) -> None:
    monkeypatch.setattr(git_history, "git_bytes", lambda *_, **__: (code, out))

    assert git_history.batch_blobs(repo, "HEAD", ["a", "b"]) == held
