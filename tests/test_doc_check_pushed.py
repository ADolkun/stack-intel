"""``doc-check --pushed``: what ``HEAD`` holds is checked, not the uncommitted work beside it."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest
from fixture_repo import git_init, hermetic_git

from stack_intel import cli, ts_bridge

CONFIG = '[docs]\nscope = ["docs/**/*.md"]\n'


def _git(repo: Path, *args: str) -> str:
    command = ["git", "-c", "protocol.file.allow=always", *args]
    return subprocess.run(command, cwd=repo, check=True, capture_output=True, text=True).stdout.strip()


def _put(repo: Path, rel: str, text: str) -> None:
    path = repo / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _commit(repo: Path) -> None:
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "c")


@pytest.fixture
def cache(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    hermetic_git(monkeypatch, tmp_path / "home")
    monkeypatch.setenv(ts_bridge.CACHE_ENV, str(tmp_path / "cache"))
    return tmp_path / "cache"


@pytest.fixture
def repo(tmp_path: Path, cache: Path) -> Path:
    root = git_init(tmp_path / "repo")
    _put(root, ".stack-intel/config.toml", CONFIG)
    _put(root, "app/billing_rules.py", "LIMIT = 1\n")
    _put(root, "app/money.py", "UNIT = 1\n")
    _put(root, "docs/billing.md", "# Billing\n\nThe limits are in `app/billing_rules.py`.\n")
    _commit(root)
    return root


def _check(repo: Path, capsys: pytest.CaptureFixture[str], *args: str) -> tuple[int, str]:
    code = cli.main(["doc-check", "--repo-root", str(repo), *args])
    seen = capsys.readouterr()
    return code, seen.out + seen.err


def test_an_uncommitted_rename_does_not_refuse_a_clean_commit(repo: Path, capsys: pytest.CaptureFixture[str]) -> None:
    _git(repo, "mv", "app/billing_rules.py", "app/billing_limits.py")
    assert _check(repo, capsys)[0] == 1
    assert _check(repo, capsys, "--pushed")[0] == 0
    assert _git(repo, "status", "--porcelain") == "R  app/billing_rules.py -> app/billing_limits.py"


def test_a_broken_commit_fails_though_the_work_tree_holds_the_fix(
    repo: Path, cache: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _git(repo, "mv", "app/billing_rules.py", "app/billing_limits.py")
    _commit(repo)
    _put(repo, "docs/billing.md", "# Billing\n\nThe limits are in `app/billing_limits.py`.\n")
    assert _check(repo, capsys)[0] == 0
    code, out = _check(repo, capsys, "--pushed")
    assert code == 1
    assert "docs/billing.md:3: stale path: app/billing_rules.py" in out
    assert "renamed to app/billing_limits.py" in out
    assert f"checked commit {_git(repo, 'rev-parse', 'HEAD')[:12]}" in out
    assert str(cache) not in out


def test_the_kept_copy_moves_to_the_next_commit(repo: Path, cache: Path, capsys: pytest.CaptureFixture[str]) -> None:
    _put(repo, "scratch.txt", "x\n")
    _put(repo, "docs/billing.md", "# Billing\n\nThe taxes are in `app/tax_rules.py`.\n")
    _git(repo, "commit", "-q", "-m", "c", "docs")
    assert _check(repo, capsys, "--pushed")[0] == 1
    (copy,) = cache.glob("pushed/*/tree/*")
    _put(copy, "app/tax_rules.py", "left behind\n")
    _put(copy, "docs/billing.md", "changed by hand\n")
    assert _check(repo, capsys, "--pushed")[0] == 1
    _put(repo, "app/tax_rules.py", "RATE = 1\n")
    _git(repo, "add", "app/tax_rules.py")
    _git(repo, "commit", "-q", "-m", "c")
    assert _check(repo, capsys, "--pushed")[0] == 0
    (copy / ".git" / "HEAD").unlink()
    assert _check(repo, capsys, "--pushed")[0] == 0


def test_an_untracked_file_does_not_satisfy_a_pushed_reference(repo: Path, capsys: pytest.CaptureFixture[str]) -> None:
    _put(repo, "docs/billing.md", "# Billing\n\nThe taxes are in `app/tax_rules.py`.\n")
    _commit(repo)
    _put(repo, "app/tax_rules.py", "RATE = 1\n")
    assert _check(repo, capsys, "--pushed")[0] == 1


def test_a_clean_work_tree_is_checked_in_place(repo: Path, cache: Path, capsys: pytest.CaptureFixture[str]) -> None:
    code, out = _check(repo, capsys, "--pushed")
    assert code == 0
    assert "checked commit" not in out
    assert not (cache / "pushed").exists()


def test_a_config_the_commit_does_not_hold_leaves_the_work_tree_to_check(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _git(repo, "rm", "-q", "--cached", ".stack-intel/config.toml")
    _git(repo, "commit", "-q", "-m", "c")
    code, out = _check(repo, capsys, "--pushed")
    assert code == 0
    assert "checked the work tree" in out


def test_inside_a_git_hook_the_pushed_commit_is_still_read(
    repo: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    _git(repo, "mv", "app/billing_rules.py", "app/billing_limits.py")
    index = (repo / ".git" / "index").read_bytes()
    monkeypatch.setenv("GIT_DIR", str(repo / ".git"))
    monkeypatch.setenv("GIT_INDEX_FILE", str(repo / ".git" / "index"))
    assert _check(repo, capsys, "--pushed")[0] == 0
    assert (repo / ".git" / "index").read_bytes() == index


def test_a_head_no_folder_leads_to_is_said_to_leave_the_work_tree_checked(
    repo: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    # A dotfiles repository: the hook gets the git directory, which nothing in the work tree names.
    (repo / ".git").rename(tmp_path / "store.git")
    monkeypatch.setenv("GIT_DIR", str(tmp_path / "store.git"))
    monkeypatch.setenv("GIT_WORK_TREE", str(repo))

    code, out = _check(repo, capsys, "--pushed")

    assert code == 0, out
    assert "checked the work tree, uncommitted changes included: git reads no HEAD commit" in out


def test_another_repository_s_head_is_not_checked_in_place_of_the_pushed_one(
    repo: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    # A private overlay inside a public checkout, which excludes the overlay's files.
    outer = git_init(tmp_path / "outer")
    _put(outer, "readme.txt", "public\n")
    _commit(outer)
    _put(outer, ".git/info/exclude", "/.overlay/\n/.stack-intel/\n/docs/\n/app/\n")
    (repo / ".git").rename(outer / ".overlay")
    for name in (".stack-intel", "app", "docs"):
        (repo / name).rename(outer / name)
    monkeypatch.setenv("GIT_DIR", str(outer / ".overlay"))
    monkeypatch.setenv("GIT_WORK_TREE", str(outer))

    code, out = _check(outer, capsys, "--pushed")

    assert code == 0, out
    assert "checked the work tree, uncommitted changes included: git reads another repository's HEAD" in out


def test_a_submodule_s_commit_is_checked_though_the_hook_names_the_superproject(
    repo: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    top = git_init(tmp_path / "top")
    _git(top, "submodule", "add", "-q", str(repo), "vendor")
    _commit(top)
    _git(top / "vendor", "mv", "app/billing_rules.py", "app/billing_limits.py")
    _commit(top / "vendor")
    _put(top / "vendor", "docs/billing.md", "# Billing\n\nThe limits are in `app/billing_limits.py`.\n")
    # The superproject pushed with ``git --git-dir=.git --work-tree=.``.
    monkeypatch.setenv("GIT_DIR", str(top / ".git"))
    monkeypatch.setenv("GIT_WORK_TREE", str(top))

    code, out = _check(top / "vendor", capsys, "--pushed")

    assert code == 1, out
    assert "checked commit " in out


def test_a_linked_worktree_checks_its_own_commit(
    repo: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    linked = tmp_path / "linked"
    _git(repo, "worktree", "add", "-q", "-b", "other", str(linked))
    (linked / "app" / "billing_rules.py").unlink()
    _commit(linked)
    _put(linked, "scratch.txt", "x\n")
    assert _check(repo, capsys, "--pushed")[0] == 0
    assert _check(linked, capsys, "--pushed")[0] == 1


def test_a_reference_into_a_submodule_is_checked_in_the_copy(
    repo: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    library = git_init(tmp_path / "library")
    _put(library, "util.py", "X = 1\n")
    _commit(library)
    _git(repo, "submodule", "add", "-q", str(library), "vendor/lib")
    _put(repo, "docs/lib.md", "# Library\n\nSee `vendor/lib/gone.py`.\n")
    _commit(repo)
    _put(repo, "scratch.txt", "x\n")
    code, out = _check(repo, capsys, "--pushed")
    assert code == 1
    assert "stale path: vendor/lib/gone.py" in out
    assert "submodule_missing" not in out


def _clean_commit_with_work_beside_it(repo: Path, rel: str, text: str) -> None:
    _put(repo, rel, text)
    _commit(repo)
    _put(repo, "scratch.txt", "x\n")


def test_the_copy_reads_the_repositorys_own_remotes(repo: Path, capsys: pytest.CaptureFixture[str]) -> None:
    _git(repo, "remote", "add", "origin", "https://github.com/acme/shop.git")
    link = "[`GoneWidget`](https://github.com/acme/shop/blob/main/app/money.py)"
    _clean_commit_with_work_beside_it(repo, "docs/widgets.md", f"# Widgets\n\nSee {link}.\n")
    code, out = _check(repo, capsys, "--pushed")
    # No code ever held the name, so it is listed and passes.
    assert code == 0
    assert "symbol not found: GoneWidget" in out


@pytest.mark.parametrize("edit", ["[docs\n", None], ids=["half-edited", "deleted"])
def test_uncommitted_work_on_the_config_does_not_refuse_the_push(
    repo: Path, capsys: pytest.CaptureFixture[str], edit: str | None
) -> None:
    config = repo / ".stack-intel" / "config.toml"
    if edit is None:
        config.unlink()
    else:
        config.write_text(edit, encoding="utf-8")
    code, out = _check(repo, capsys, "--pushed")
    assert code == 0, out


def test_untracked_files_git_is_told_to_hide_still_count(repo: Path, capsys: pytest.CaptureFixture[str]) -> None:
    _git(repo, "config", "status.showUntrackedFiles", "no")
    _put(repo, "docs/billing.md", "# Billing\n\nThe taxes are in `app/tax_rules.py`.\n")
    _commit(repo)
    _put(repo, "app/tax_rules.py", "RATE = 1\n")
    assert _check(repo, capsys, "--pushed")[0] == 1


def test_a_change_git_is_told_to_overlook_still_counts(repo: Path, capsys: pytest.CaptureFixture[str]) -> None:
    _put(repo, "docs/billing.md", "# Billing\n\nThe taxes are in `app/tax_rules.py`.\n")
    _commit(repo)
    _git(repo, "update-index", "--assume-unchanged", "docs/billing.md")
    _put(repo, "docs/billing.md", "# Billing\n")
    assert _check(repo, capsys, "--pushed")[0] == 1


def test_a_damaged_copy_never_reaches_a_work_tree_around_it(
    repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _put(repo, ".gitignore", "cache/\n")
    _commit(repo)
    linked = tmp_path / "linked"
    _git(repo, "worktree", "add", "-q", "-b", "other", str(linked))
    monkeypatch.setenv(ts_bridge.CACHE_ENV, str(repo / "cache"))
    _put(linked, "scratch.txt", "x\n")
    assert _check(linked, capsys, "--pushed")[0] == 0
    (copy,) = (repo / "cache").glob("pushed/*/tree/*")
    (copy / ".git" / "HEAD").unlink()
    _put(repo, "app/money.py", "UNCOMMITTED = 1\n")
    assert _check(linked, capsys, "--pushed")[0] == 0
    assert (repo / "app" / "money.py").read_text(encoding="utf-8") == "UNCOMMITTED = 1\n"
    assert _git(repo, "branch", "--show-current") != ""


def test_a_lock_a_killed_run_left_in_the_copy_is_cleared(
    repo: Path, cache: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _put(repo, "scratch.txt", "x\n")
    assert _check(repo, capsys, "--pushed")[0] == 0
    (copy,) = cache.glob("pushed/*/tree/*")
    (copy / ".git" / "index.lock").write_text("", encoding="utf-8")
    (copy / ".git" / "config.lock").write_text("", encoding="utf-8")
    code, out = _check(repo, capsys, "--pushed")
    assert code == 0
    assert "checked commit" in out


def test_a_repo_root_below_the_top_level_gets_a_copy_too(repo: Path, capsys: pytest.CaptureFixture[str]) -> None:
    _put(repo, "service/.stack-intel/config.toml", CONFIG)
    _put(repo, "service/rules.py", "X = 1\n")
    _put(repo, "service/docs/a.md", "# A\n\nSee `rules.py` and `docs/a.md`.\n")
    _commit(repo)
    (repo / "service" / "docs" / "a.md").unlink()
    code, out = _check(repo / "service", capsys, "--pushed")
    assert code == 0, out
    assert "checked commit" in out


@pytest.mark.os_dependent
def test_a_partial_clone_without_the_commits_files_is_not_cloned_from(
    repo: Path, tmp_path: Path, cache: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _git(repo, "config", "uploadpack.allowFilter", "true")
    partial = tmp_path / "partial"
    _git(tmp_path, "clone", "-q", "--no-checkout", "--filter=blob:none", repo.resolve().as_uri(), str(partial))
    _git(partial, "sparse-checkout", "set", "docs", ".stack-intel")
    _git(partial, "checkout", "-q")
    code, out = _check(partial, capsys, "--pushed")
    assert "checked the work tree" in out, (code, out)
    assert "does not hold" in out
    assert not list(cache.glob("pushed/*/tree"))
