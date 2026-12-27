"""``doc-check --pushed``: what ``HEAD`` holds is checked, not the uncommitted work beside it."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest
from fixture_repo import git_init, hermetic_git

from stack_intel import cli, doc_check, doc_compare, doc_report, pushed_copy, ts_bridge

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


STALE = "# Taxes\n\nThe taxes are in `app/tax_rules.py`.\n"
IN_PLACE_OR_COPY = pytest.mark.parametrize("dirty", [False, True], ids=["in place", "from the copy"])


def _push(repo: Path, origin: Path) -> str:
    """``HEAD`` of ``repo`` pushed to ``origin``, a bare repository made and added as a remote on first use."""
    if not origin.exists():
        _git(origin.parent, "init", "-q", "--bare", str(origin))
        _git(repo, "remote", "add", "origin", str(origin))
    _git(repo, "push", "-q", "origin", "HEAD")
    return _git(repo, "rev-parse", "HEAD")


def _published_with_a_stale_doc(repo: Path, tmp_path: Path) -> str:
    _put(repo, "docs/taxes.md", STALE)
    _commit(repo)
    return _push(repo, tmp_path / "origin.git")


def _unrelated_commit(repo: Path, rel: str = "app/money.py") -> None:
    _put(repo, rel, "UNIT = 2\n")
    _commit(repo)


def _streams(repo: Path, capsys: pytest.CaptureFixture[str], *args: str) -> tuple[int, str, str]:
    capsys.readouterr()
    code = cli.main(["doc-check", "--repo-root", str(repo), "--pushed", *args])
    seen = capsys.readouterr()
    return code, seen.out, seen.err


def _apart(repo: Path) -> tuple[int, str, str]:
    """``doc-check --pushed`` in a process of its own: a second lock on the copy's file would never be given."""
    command = [sys.executable, "-m", "stack_intel.cli", "doc-check", "--repo-root", str(repo), "--pushed"]
    done = subprocess.run(command, check=False, capture_output=True, text=True, timeout=120)
    return done.returncode, done.stdout, done.stderr


def _older(number: int, base: str) -> str:
    already = "finding was" if number == 1 else "findings were"
    them = "it" if number == 1 else "them"
    return f"doc-check: {number} {already} already at {base[:12]}; run doc-check without --pushed to list {them}\n"


def test_what_a_remote_branch_holds_does_not_stop_a_push(
    repo: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    base = _published_with_a_stale_doc(repo, tmp_path)
    _unrelated_commit(repo)

    code, out, err = _streams(repo, capsys)

    assert (code, out) == (0, ""), err
    assert _older(1, base) in err
    _, out, _ = _streams(repo, capsys, "--json")
    document = json.loads(out)
    assert (document["base"], document["older_count"], document["findings"]) == (base, 1, [])


@IN_PLACE_OR_COPY
def test_a_break_since_the_last_push_fails_alone(repo: Path, tmp_path: Path, dirty: bool) -> None:
    base = _published_with_a_stale_doc(repo, tmp_path)
    _git(repo, "mv", "app/billing_rules.py", "app/billing_limits.py")
    _put(repo, "docs/new.md", "# New\n\nThe rates are in `app/never_here.py`.\n")
    _commit(repo)
    if dirty:
        _put(repo, "scratch.txt", "x\n")

    code, out, err = _apart(repo)

    assert code == 1, err
    (only,) = out.splitlines()
    assert only.startswith("docs/billing.md:3: stale path: app/billing_rules.py")
    assert _older(1, base) in err
    assert "does not fail; run doc-check without --pushed to list it\n" in err


@IN_PLACE_OR_COPY
def test_a_head_a_remote_holds_has_nothing_new(
    repo: Path, tmp_path: Path, cache: Path, capsys: pytest.CaptureFixture[str], dirty: bool
) -> None:
    head = _published_with_a_stale_doc(repo, tmp_path)
    if dirty:
        _put(repo, "scratch.txt", "x\n")

    code, out, err = _streams(repo, capsys)

    assert (code, out) == (0, ""), err
    assert _older(1, head) in err
    assert not list(cache.glob("pushed/*/base"))


def _two_pushed_sides(repo: Path, tmp_path: Path, files: dict[str, tuple[str, str]], longer: str) -> None:
    """``one`` and ``two``, each with the file ``files`` gives it, pushed, then merged. ``longer`` has a commit
    more, which makes its tip the second of the two bases.
    """
    origin = tmp_path / "origin.git"
    start = _git(repo, "rev-parse", "HEAD")
    for branch, (rel, text) in files.items():
        _git(repo, "checkout", "-q", "-b", branch, start)
        _put(repo, rel, text)
        _commit(repo)
        if branch == longer:
            _git(repo, "commit", "-q", "--allow-empty", "-m", "c")
        _push(repo, origin)
    _git(repo, "merge", "-q", "--no-ff", "-m", "m", "one")


@pytest.mark.parametrize("longer", ["one", "two"])
def test_what_any_merged_side_had_is_old(
    repo: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str], longer: str
) -> None:
    files = {"one": ("docs/taxes.md", STALE), "two": ("docs/fees.md", "# Fees\n\nSee `app/fees.py`.\n")}
    _two_pushed_sides(repo, tmp_path, files, longer)

    code, out, err = _streams(repo, capsys)

    assert (code, out) == (0, ""), err
    assert "2 findings were already at " in err


@pytest.mark.parametrize("longer", ["writes", "idles"])
def test_a_break_of_a_line_from_any_merged_side_fails(
    repo: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str], longer: str
) -> None:
    """Against the side that lacks the line, it looks like one the push wrote."""
    files = {
        "one": ("docs/money.md", "# Money\n\nSee `app/money.py`.\n"),
        "two": ("app/other.py", "Y = 1\n"),
    }
    _two_pushed_sides(repo, tmp_path, files, "one" if longer == "writes" else "two")
    (repo / "app" / "money.py").unlink()
    _commit(repo)

    code, out, err = _streams(repo, capsys)

    assert code == 1, err
    assert out.startswith("docs/money.md:3: stale path: app/money.py")


@pytest.mark.os_dependent
def test_the_base_of_a_copy_takes_a_lock_of_its_own(repo: Path, tmp_path: Path, cache: Path) -> None:
    base = _published_with_a_stale_doc(repo, tmp_path)
    _unrelated_commit(repo)
    _put(repo, "scratch.txt", "x\n")

    for _ in range(2):
        code, out, err = _apart(repo)

        assert (code, out) == (0, ""), err
        assert "checked commit " in err
        assert _older(1, base) in err
    assert list(cache.glob("pushed/*/base/tree/*"))


@IN_PLACE_OR_COPY
def test_inside_a_hook_of_a_linked_worktree_the_push_is_compared(
    repo: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch, dirty: bool
) -> None:
    base = _published_with_a_stale_doc(repo, tmp_path)
    linked = tmp_path / "linked"
    _git(repo, "worktree", "add", "-q", "-b", "other", str(linked))
    _unrelated_commit(linked)
    if dirty:
        _put(linked, "scratch.txt", "x\n")
    git_dir = Path(_git(linked, "rev-parse", "--absolute-git-dir"))
    index = (git_dir / "index").read_bytes()
    monkeypatch.setenv("GIT_DIR", str(git_dir))
    monkeypatch.setenv("GIT_INDEX_FILE", str(git_dir / "index"))
    monkeypatch.setenv("GIT_PREFIX", "")

    code, out, err = _streams(linked, capsys)

    assert (code, out) == (0, ""), err
    assert _older(1, base) in err
    assert (git_dir / "index").read_bytes() == index


def test_a_submodule_is_compared_with_its_own_remote_under_the_superproject_s_hook(
    repo: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    _put(repo, "docs/taxes.md", STALE)
    _commit(repo)
    top = git_init(tmp_path / "top")
    _git(top, "submodule", "add", "-q", str(repo), "vendor")
    _commit(top)
    base = _git(top / "vendor", "rev-parse", "HEAD")
    _unrelated_commit(top / "vendor")
    monkeypatch.setenv("GIT_DIR", str(top / ".git"))
    monkeypatch.setenv("GIT_WORK_TREE", str(top))

    code, out, err = _streams(top / "vendor", capsys)

    assert (code, out) == (0, ""), err
    assert _older(1, base) in err


def test_the_remotes_of_the_repository_around_an_overlay_are_not_compared_with(
    repo: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    outer = git_init(tmp_path / "outer")
    _put(outer, "readme.txt", "public\n")
    _commit(outer)
    _push(outer, tmp_path / "public.git")
    _put(outer, ".git/info/exclude", "/.overlay/\n/.stack-intel/\n/docs/\n/app/\n")
    (repo / ".git").rename(outer / ".overlay")
    for name in (".stack-intel", "app", "docs"):
        (repo / name).rename(outer / name)
    (outer / "app" / "billing_rules.py").unlink()
    monkeypatch.setenv("GIT_DIR", str(outer / ".overlay"))
    monkeypatch.setenv("GIT_WORK_TREE", str(outer))

    code, out, err = _streams(outer, capsys)

    assert code == 1, err
    assert "stale path: app/billing_rules.py" in out
    assert "doc-check: every finding counts: git reads another repository's HEAD from this folder\n" in err


@pytest.mark.parametrize("broken", [False, True], ids=["left as pushed", "broken since"])
def test_a_config_no_commit_holds_leaves_the_work_tree_compared_with_what_was_pushed(
    repo: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str], broken: bool
) -> None:
    _git(repo, "rm", "-q", "--cached", ".stack-intel/config.toml")
    _put(repo, ".gitignore", ".stack-intel/\n")
    _put(repo, "docs/taxes.md", STALE)
    _commit(repo)
    _push(repo, tmp_path / "origin.git")
    if broken:
        _git(repo, "mv", "app/billing_rules.py", "app/billing_limits.py")

    code, out, err = _streams(repo, capsys)

    # Without the break the work tree is what ``HEAD`` holds, as the config is ignored.
    assert ("checked the work tree" in err) is broken
    assert code == int(broken), err
    assert [line.split(": ")[0] for line in out.splitlines()] == (["docs/billing.md:3"] if broken else [])
    assert "1 finding was already at " in err


@pytest.mark.parametrize("added", [True, False], ids=["added by the push", "pushed before"])
@IN_PLACE_OR_COPY
def test_an_ignore_entry_of_a_config_outside_the_project_folder(
    repo: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str], dirty: bool, added: bool
) -> None:
    shared = '[docs]\nscope = ["*.md"]\n'
    entry = '\n[[docs.ignore]]\nfile = "README.md"\nkind = "path"\ntext = "lost.py"\nreason = "none"\n'
    _put(repo, "tools/shade/README.md", "Lamps.\n")
    _put(repo, "shared.toml", shared + ("" if added else entry))
    _commit(repo)
    _push(repo, tmp_path / "origin.git")
    _put(repo, "shared.toml", shared + entry)
    _unrelated_commit(repo)
    if dirty:
        _put(repo, "scratch.txt", "x\n")
        _put(repo, "tools/shade/scratch.txt", "x\n")

    code, _, err = _streams(repo / "tools" / "shade", capsys, "--config", str(repo / "shared.toml"))

    assert code == int(added), err


@pytest.mark.parametrize("remote", [False, True], ids=["no remote", "nothing fetched"])
def test_without_a_remote_branch_every_finding_counts(
    repo: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str], remote: bool
) -> None:
    _put(repo, "docs/taxes.md", STALE)
    _commit(repo)
    if remote:
        _git(repo, "remote", "add", "origin", str(tmp_path / "origin.git"))

    code, out, err = _streams(repo, capsys)

    assert code == 1
    assert out.startswith("docs/taxes.md:3: stale path: app/tax_rules.py")
    assert "doc-check: every finding counts: no remote branch to compare the push with\n" in err
    assert "already at" not in err


# Where a run is when ``HEAD`` moves under it: the function then called, and its module.
MOMENTS = {
    "before the check": (doc_check, "evaluate"),
    "before the comparison": (doc_compare, "against_pushed"),
    "while the base is read": (pushed_copy, "of_commit"),
}


@pytest.mark.parametrize("moment", MOMENTS)
@IN_PLACE_OR_COPY
def test_a_head_that_moves_while_the_hook_runs_does_not_pass_the_push(
    repo: Path,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    dirty: bool,
    moment: str,
) -> None:
    _published_with_a_stale_doc(repo, tmp_path)
    pushed = _git(repo, "branch", "--show-current")
    _git(repo, "checkout", "-q", "-b", "feat")
    _git(repo, "mv", "app/billing_rules.py", "app/billing_limits.py")
    _commit(repo)
    if dirty:
        _put(repo, "scratch.txt", "x\n")
    module, name = MOMENTS[moment]
    real = getattr(module, name)
    moved: list[str] = []

    def move_first(*args: object, **kwargs: object) -> object:
        if not moved:
            moved.append(_git(repo, "checkout", "-q", pushed))
        return real(*args, **kwargs)

    monkeypatch.setattr(module, name, move_first)

    code, out, err = _streams(repo, capsys)

    assert moved
    assert code == 1, err
    if dirty:
        # The copy holds the commit the run started with, so it says what it would have said.
        assert [line.split(": ")[0] for line in out.splitlines()] == ["docs/billing.md:3"]
    else:
        assert out
        assert "doc-check: every finding counts: HEAD moved while the check ran\n" in err


def test_remote_branches_git_cannot_compare_with_are_not_called_absent(
    repo: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _published_with_a_stale_doc(repo, tmp_path)
    _unrelated_commit(repo)
    _put(repo, ".git/refs/remotes/origin/lost", f"{'1' * 40}\n")

    code, out, err = _streams(repo, capsys)

    assert code == 1, err
    assert out.startswith("docs/taxes.md:3: stale path: app/tax_rules.py")
    said = "git rev-list failed, so what the remote branches hold of HEAD is unknown"
    assert f"doc-check: every finding counts: {said}\n" in err


@pytest.mark.parametrize("how", ["no remote", "unknown revision", "a break since the last push"])
def test_a_finding_that_fails_no_check_fails_no_comparison(
    repo: Path, capsys: pytest.CaptureFixture[str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch, how: str
) -> None:
    monkeypatch.setattr(doc_report.Finding, "fails", property(lambda _: False))
    if how == "a break since the last push":
        _push(repo, tmp_path / "origin.git")
    _git(repo, "mv", "app/billing_rules.py", "app/billing_limits.py")
    _put(repo, "docs/taxes.md", "# Taxes\n\nThe taxes are in `app/never_here.py`.\n")
    _commit(repo)
    args = ("--base", "no-such-rev") if how == "unknown revision" else ("--pushed",)
    code, out = _check(repo, capsys, *args)
    assert code == 0, out
    # Where no base was read it is listed: nothing is known to be new.
    assert ("never_here.py" in out) == (how != "a break since the last push"), out


def _old_findings_and_an_unrelated_commit(repo: Path, tmp_path: Path) -> None:
    """A stale path, which fails, and a name no code ever held, which fails nothing, both pushed."""
    _put(repo, "docs/old.md", "# Old\n\nSee `app/never_here.py`.\n\n`mirror_partner_rows()` draws it.\n")
    _commit(repo)
    _push(repo, tmp_path / "origin.git")
    _put(repo, "app/money.py", "UNIT = 2\n")
    _commit(repo)


def test_old_findings_fail_a_plain_check_and_not_a_push(
    repo: Path, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    _old_findings_and_an_unrelated_commit(repo, tmp_path)
    plain, out = _check(repo, capsys)
    assert (plain, "(1 does not fail the check)" in out) == (1, True), out
    pushed, out = _check(repo, capsys, "--pushed")
    # With a base read, the lines about it say what does not fail; a second count would read as one that does.
    assert (pushed, "fail the check" in out) == (0, False), out


def test_json_says_of_each_finding_whether_this_run_fails_for_it(
    repo: Path, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    _old_findings_and_an_unrelated_commit(repo, tmp_path)
    _put(repo, "docs/new.md", "# New\n\nSee `app/money_old.py`.\n")
    _commit(repo)

    def fails(*args: str) -> dict[str, bool]:
        cli.main(["doc-check", "--repo-root", str(repo), "--json", *args])
        return {f["text"]: f["fails"] for f in json.loads(capsys.readouterr().out)["findings"]}

    assert fails() == {"app/never_here.py": True, "mirror_partner_rows()": False, "app/money_old.py": True}
    # The new path is on a line this push wrote.
    assert fails("--pushed") == {"app/money_old.py": False}
