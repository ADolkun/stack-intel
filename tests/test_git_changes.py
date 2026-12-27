"""``git_history``'s reading of a change: the files each scope touched, the lines they
wrote and the content a path had before, over real git in a temporary repository.
"""

from __future__ import annotations

import subprocess
from pathlib import Path
from shutil import rmtree

import pytest
from fixture_repo import git_init, hermetic_git

from stack_intel import git_history
from stack_intel.git_history import FileChange, Scope

GUIDE = "".join(f"line {n} of the guide\n" for n in range(1, 11))


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True, text=True).stdout.strip()


def _put(repo: Path, rel: str, text: str) -> None:
    path = repo / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _commit(repo: Path, message: str = "c") -> str:
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", message)
    return _git(repo, "rev-parse", "HEAD")


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    hermetic_git(monkeypatch, tmp_path / "home")
    root = git_init(tmp_path / "repo")
    _put(root, "docs/guide.md", GUIDE)
    _put(root, "docs/old.md", GUIDE.replace("guide", "old"))
    _put(root, "src/app.py", "def a():\n    return 1\n")
    _commit(root, "base")
    return root


def _by_path(changes: list[FileChange] | None) -> dict[str, FileChange]:
    assert changes is not None
    return {change.path: change for change in changes}


def test_the_base_scope_covers_committed_staged_unstaged_and_untracked_changes(repo: Path) -> None:
    base = git_history.head_commit(repo)
    _put(repo, "committed.md", "x\n")
    _commit(repo, "second")
    _put(repo, "docs/guide.md", GUIDE + "more\n")
    _git(repo, "add", "docs/guide.md")
    _put(repo, "src/app.py", "def a():\n    return 2\n")
    _put(repo, "notes.md", "untracked\n")
    found = _by_path(git_history.changed_files(repo, Scope("base", base)))
    assert {path: change.status for path, change in found.items()} == {
        "committed.md": "A",
        "docs/guide.md": "M",
        "src/app.py": "M",
        "notes.md": "A",
    }
    assert found["notes.md"].untracked
    assert not found["committed.md"].untracked


def test_a_default_base_of_head_lists_only_what_is_not_committed(repo: Path) -> None:
    _put(repo, "src/app.py", "def a():\n    return 2\n")
    found = git_history.changed_files(repo, Scope("base", git_history.head_commit(repo)))
    assert found == [FileChange("M", "src/app.py")]


def test_the_staged_scope_lists_the_index_against_the_base_and_nothing_else(repo: Path) -> None:
    _put(repo, "src/app.py", "def a():\n    return 2\n")
    _git(repo, "add", "src/app.py")
    _put(repo, "docs/guide.md", GUIDE + "unstaged\n")
    _put(repo, "scratch.md", "untracked\n")
    found = git_history.changed_files(repo, Scope("staged", git_history.head_commit(repo)))
    assert found == [FileChange("M", "src/app.py")]


def test_the_unstaged_scope_lists_the_work_tree_against_the_index_and_untracked_files(repo: Path) -> None:
    _put(repo, "src/app.py", "def a():\n    return 2\n")
    _git(repo, "add", "src/app.py")
    _put(repo, "docs/guide.md", GUIDE + "unstaged\n")
    _put(repo, "scratch.md", "untracked\n")
    found = _by_path(git_history.changed_files(repo, Scope("unstaged")))
    assert sorted(found) == ["docs/guide.md", "scratch.md"]


def test_a_staged_move_is_a_rename_and_a_deletion_is_a_deletion(repo: Path) -> None:
    _git(repo, "mv", "docs/guide.md", "docs/manual.md")
    _git(repo, "rm", "-q", "docs/old.md")
    found = _by_path(git_history.changed_files(repo, Scope("staged", git_history.head_commit(repo))))
    assert found["docs/manual.md"] == FileChange("R", "docs/manual.md", "docs/guide.md", 100)
    assert found["docs/old.md"] == FileChange("D", "docs/old.md")


def test_an_unstaged_move_is_paired_by_content(repo: Path) -> None:
    (repo / "docs" / "guide.md").rename(repo / "docs" / "manual.md")
    found = _by_path(git_history.changed_files(repo, Scope("base", git_history.head_commit(repo))))
    assert found == {"docs/manual.md": FileChange("R", "docs/manual.md", "docs/guide.md", 100, untracked=True)}


def test_an_unstaged_move_that_also_edits_is_paired_by_similar_content(repo: Path) -> None:
    (repo / "docs" / "guide.md").unlink()
    _put(repo, "docs/manual.md", GUIDE + "edited\n")
    base = git_history.head_commit(repo)
    scope = Scope("base", base)
    changes = git_history.changed_files(repo, scope) or []
    assert changes == [FileChange("R", "docs/manual.md", "docs/guide.md", 90, untracked=True)]
    assert git_history.changed_lines(repo, scope, changes) == {"docs/manual.md": (range(11, 12),)}


def test_a_file_that_shares_little_with_a_deleted_one_is_a_new_file(repo: Path) -> None:
    (repo / "docs" / "guide.md").unlink()
    _put(repo, "docs/manual.md", "".join(f"another {n}\n" for n in range(10)))
    found = _by_path(git_history.changed_files(repo, Scope("base", git_history.head_commit(repo))))
    assert found["docs/guide.md"].status == "D"
    assert found["docs/manual.md"] == FileChange("A", "docs/manual.md", untracked=True)


def test_a_nested_repository_does_not_stop_a_move_from_being_paired(repo: Path) -> None:
    nested = repo / "scratchrepo"
    nested.mkdir()
    _git(nested, "init", "-q")
    _put(repo, "scratchrepo/x.txt", "x\n")
    (repo / "docs" / "guide.md").rename(repo / "docs" / "manual.md")
    found = git_history.changed_files(repo, Scope("base", git_history.head_commit(repo)))
    assert found == [FileChange("R", "docs/manual.md", "docs/guide.md", 100, untracked=True)]


def test_a_move_is_paired_among_many_untracked_files(repo: Path) -> None:
    for number in range(250):
        _put(repo, f"scratch/note{number}.md", f"note {number}\n")
    (repo / "docs" / "guide.md").rename(repo / "docs" / "manual.md")
    changes = git_history.changed_files(repo, Scope("base", git_history.head_commit(repo))) or []
    moved = [change for change in changes if change.status == "R"]
    assert moved == [FileChange("R", "docs/manual.md", "docs/guide.md", 100, untracked=True)]
    assert len(changes) == 251


def test_several_copies_of_one_content_are_not_paired(repo: Path) -> None:
    for name in ("a", "b"):
        _put(repo, f"pkg/{name}/__init__.py", "")
    base = _commit(repo, "empties")
    for name in ("a", "b"):
        (repo / "pkg" / name / "__init__.py").unlink()
    _put(repo, "pkg2/a/__init__.py", "")
    _put(repo, "pkg2/c/__init__.py", "")
    found = _by_path(git_history.changed_files(repo, Scope("base", base)))
    assert {path: change.status for path, change in found.items()} == {
        "pkg/a/__init__.py": "D",
        "pkg/b/__init__.py": "D",
        "pkg2/a/__init__.py": "A",
        "pkg2/c/__init__.py": "A",
    }


def test_a_path_with_unusual_characters_is_listed_exactly(repo: Path) -> None:
    name = 'docs/odd "name" é.md'
    _put(repo, name, "x\n")
    found = git_history.changed_files(repo, Scope("base", git_history.head_commit(repo)))
    assert found == [FileChange("A", name, untracked=True)]


def test_a_base_branch_is_resolved_to_the_commit_the_work_forked_at(repo: Path) -> None:
    fork = _git(repo, "rev-parse", "HEAD")
    _git(repo, "branch", "main-line")
    _put(repo, "feature.md", "x\n")
    _commit(repo, "feature")
    _git(repo, "checkout", "-q", "main-line")
    _put(repo, "other.md", "y\n")
    _commit(repo, "other")
    _git(repo, "checkout", "-q", "-")
    assert git_history.resolve_base(repo, "main-line") == fork
    found = git_history.changed_files(repo, Scope("base", fork))
    assert found == [FileChange("A", "feature.md")]


def test_an_unknown_revision_and_an_unborn_head_have_no_base(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    hermetic_git(monkeypatch, tmp_path / "home")
    empty = git_init(tmp_path / "empty")
    assert git_history.head_commit(empty) is None
    assert git_history.resolve_base(empty, "HEAD") is None
    _put(empty, "a.md", "x\n")
    _commit(empty)
    assert git_history.resolve_base(empty, "no-such-branch") is None


def test_a_shallow_clone_that_lacks_the_base_has_none(repo: Path, tmp_path: Path) -> None:
    _put(repo, "later.md", "x\n")
    _commit(repo, "later")
    clone = tmp_path / "clone"
    subprocess.run(["git", "clone", "-q", "--depth", "1", f"file://{repo}", str(clone)], check=True)
    first = _git(repo, "rev-list", "--max-parents=0", "HEAD")
    assert git_history.resolve_base(clone, first) is None


def test_changed_lines_are_the_lines_written_at_head(repo: Path) -> None:
    base = git_history.head_commit(repo)
    lines = GUIDE.splitlines()
    lines[1] = "changed two"
    lines[5:5] = ["inserted a", "inserted b"]
    del lines[-1]
    _put(repo, "docs/guide.md", "\n".join(lines) + "\n")
    changes = git_history.changed_files(repo, Scope("base", base)) or []
    found = git_history.changed_lines(repo, Scope("base", base), changes)
    assert found["docs/guide.md"] == (range(2, 3), range(6, 8))


def test_a_deletion_writes_no_line_and_an_added_line_counts_once(repo: Path) -> None:
    base = git_history.head_commit(repo)
    _put(repo, "src/app.py", "def a():\n    return 1\n\n\ndef b():\n    return 2\n")
    _put(repo, "docs/guide.md", "".join(GUIDE.splitlines(keepends=True)[:8]))
    changes = git_history.changed_files(repo, Scope("base", base)) or []
    found = git_history.changed_lines(repo, Scope("base", base), changes)
    assert found["src/app.py"] == (range(3, 7),)
    assert found["docs/guide.md"] == ()


def test_changed_lines_of_a_staged_scope_ignore_unstaged_edits(repo: Path) -> None:
    base = git_history.head_commit(repo)
    _put(repo, "docs/guide.md", GUIDE.replace("line 3", "staged 3"))
    _git(repo, "add", "docs/guide.md")
    _put(repo, "docs/guide.md", GUIDE.replace("line 3", "staged 3").replace("line 8", "unstaged 8"))
    scope = Scope("staged", base)
    found = git_history.changed_lines(repo, scope, git_history.changed_files(repo, scope) or [])
    assert found["docs/guide.md"] == (range(3, 4),)


def test_the_rename_search_stops_where_gits_does(repo: Path) -> None:
    """Uncapped it compares every deleted file with every added one, and a large change outlasts git's time."""
    many = 1001
    for n in range(many):
        _put(repo, f"a/old{n}.txt", GUIDE + f"{n}\n")
    base = _commit(repo)
    _git(repo, "config", "diff.renameLimit", "0")
    rmtree(repo / "a")
    for n in range(many):
        _put(repo, f"b/new{n}.txt", GUIDE + f"{n}\nmore\n")
    _git(repo, "add", "-A")
    scope = Scope("staged", base)
    changes = git_history.changed_files(repo, scope) or []
    assert {change.status for change in changes} == {"A", "D"}
    paired = [FileChange("R", f"b/new{n}.txt", f"a/old{n}.txt") for n in range(many)]
    assert git_history.changed_lines(repo, scope, paired)["b/new0.txt"] == (range(1, 13),)


def test_an_untracked_file_is_written_whole_and_a_pure_rename_writes_nothing(repo: Path) -> None:
    base = git_history.head_commit(repo)
    _put(repo, "notes.md", "a\nb\nc")
    (repo / "docs" / "old.md").rename(repo / "docs" / "older.md")
    scope = Scope("base", base)
    found = git_history.changed_lines(repo, scope, git_history.changed_files(repo, scope) or [])
    assert found["notes.md"] == (range(1, 4),)
    assert found["docs/older.md"] == ()


def test_a_staged_rename_with_edits_reports_the_edited_lines_at_the_new_path(repo: Path) -> None:
    base = git_history.head_commit(repo)
    _git(repo, "mv", "docs/guide.md", "docs/manual.md")
    _put(repo, "docs/manual.md", GUIDE.replace("line 4", "edited 4"))
    _git(repo, "add", "-A")
    scope = Scope("staged", base)
    changes = git_history.changed_files(repo, scope) or []
    assert changes == [FileChange("R", "docs/manual.md", "docs/guide.md", changes[0].similarity)]
    assert git_history.changed_lines(repo, scope, changes) == {"docs/manual.md": (range(4, 5),)}


def test_a_path_with_pattern_characters_is_diffed_literally(repo: Path) -> None:
    _put(repo, "app/[id]/page.tsx", "one\ntwo\n")
    _put(repo, "app/i/page.tsx", "one\ntwo\n")
    base = _commit(repo, "pages")
    _put(repo, "app/[id]/page.tsx", "one\nchanged\n")
    scope = Scope("base", base)
    changes = git_history.changed_files(repo, scope) or []
    assert git_history.changed_lines(repo, scope, changes) == {"app/[id]/page.tsx": (range(2, 3),)}


def test_show_returns_the_bytes_a_path_had_and_none_when_it_had_none(repo: Path) -> None:
    base = git_history.head_commit(repo)
    assert base is not None
    _put(repo, "src/app.py", "changed\n")
    assert git_history.show(repo, base, "src/app.py") == b"def a():\n    return 1\n"
    assert git_history.show(repo, base, "src/new.py") is None
    assert git_history.show(repo, "0" * 40, "src/app.py") is None


def test_a_missing_git_binary_has_no_answer_for_any_of_them(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PATH", str(repo))
    assert git_history.head_commit(repo) is None
    assert git_history.changed_files(repo, Scope("unstaged")) is None
    assert git_history.show(repo, "HEAD", "src/app.py") is None


def test_a_move_whose_pairing_was_skipped_is_flagged_unpaired(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(git_history, "_MAX_PAIRED_CANDIDATES", 0)
    (repo / "docs" / "guide.md").rename(repo / "docs" / "manual.md")
    _put(repo, "notes.txt", "x\n")
    found = _by_path(git_history.changed_files(repo, Scope("base", git_history.head_commit(repo))))
    assert found["docs/guide.md"].status == "D"
    assert found["docs/manual.md"] == FileChange("A", "docs/manual.md", untracked=True, unpaired=True)
    assert not found["notes.txt"].unpaired


def test_what_a_commit_held_is_read_without_the_work_tree(repo: Path) -> None:
    base = git_history.head_commit(repo)
    assert base is not None
    (repo / "docs/old.md").unlink()
    _put(repo, "docs/new.md", "line 3 of the old\n")
    assert git_history.tree_files(repo, base) == ["docs/guide.md", "docs/old.md", "src/app.py"]
    assert git_history.tree_files(repo, base, ["docs"]) == ["docs/guide.md", "docs/old.md"]
    assert git_history.files_holding(repo, base, ["line 3 of the old", "-e"]) == {"docs/old.md"}
    assert git_history.files_holding(repo, base, ["nowhere"]) == set()
    assert git_history.files_holding(repo, "no-such-rev", ["line"]) is None
    assert git_history.blob_contents(repo, base, ["src/app.py", "docs/new.md"]) == {
        "src/app.py": b"def a():\n    return 1\n"
    }
    assert [git_history.object_type(repo, base, path) for path in ("", "docs", "docs/old.md", "docs/new.md")] == [
        "tree",
        "tree",
        "blob",
        None,
    ]


@pytest.mark.os_dependent
def test_tree_paths_that_leave_a_directory_are_rejected_and_symlinks_are_not_files(repo: Path) -> None:
    assert [git_history.safe_path(p) for p in ("a/b.py", "a/../b", "..", "/a", "a//b", "./a", "a\\b", "a\0b", "")] == [
        True,
        False,
        False,
        False,
        False,
        False,
        False,
        False,
        False,
    ]
    (repo / "docs/link.md").symlink_to("guide.md")
    base = _commit(repo, "link")
    assert git_history.tree_files(repo, base, ["docs"]) == ["docs/guide.md", "docs/old.md"]
