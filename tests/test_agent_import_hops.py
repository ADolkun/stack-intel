"""Imports followed as Claude Code 2.1.358 follows them. Each expected set is what its
``InstructionsLoaded`` hook named for the same files.
"""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path

import pytest
from fake_repo_files import repo_files_on_disk
from fixture_repo import write
from scaling_check import assert_scales_linearly

from stack_intel import agent_files, agent_imports
from stack_intel.config import AgentsConfig


def report(root: Path) -> tuple[set[str], list[str]]:
    """The agent files the check read, and its findings."""
    found = agent_files.check(root, AgentsConfig(), repo_files_on_disk(root))
    return set(found.files), [f"{f.file}:{f.line}: {f.message}" for f in found.findings]


def tree(root: Path, files: dict[str, str]) -> Path:
    for rel, text in files.items():
        write(root / rel, text)
    return root


def chain(length: int) -> dict[str, str]:
    files = {"CLAUDE.md": "@c/1.md\n"}
    files.update({f"c/{i}.md": f"@{i + 1}.md\n" for i in range(1, length)})
    files[f"c/{length}.md"] = "# end\n"
    return files


def test_imports_are_followed_four_hops(tmp_path: Path) -> None:
    files, findings = report(tree(tmp_path, chain(6)))
    assert files == {"CLAUDE.md", "c/1.md", "c/2.md", "c/3.md", "c/4.md"}
    assert findings == []


@pytest.mark.parametrize(("hops", "reported"), [(1, True), (3, True), (4, False)])
def test_a_missing_import_is_reported_where_claude_code_would_load_it(
    tmp_path: Path, hops: int, reported: bool
) -> None:
    files = chain(hops)
    files[f"c/{hops}.md"] = "@gone.md\n"
    expected = [f"c/{hops}.md:1: @gone.md imports a file that does not exist"] if reported else []
    assert report(tree(tmp_path, files))[1] == expected


def test_an_import_in_a_nested_file_may_resolve_from_the_root_too(tmp_path: Path) -> None:
    files, findings = report(tree(tmp_path, {"CLAUDE.md": "@n/a.md\n", "n/a.md": "@top.md\n", "top.md": "# t\n"}))
    assert findings == []
    assert "top.md" not in files  # Claude Code reads it from the file's own folder only


def test_a_circle_is_read_once(tmp_path: Path) -> None:
    files, findings = report(
        tree(
            tmp_path,
            {"CLAUDE.md": "@x.md\n", "x.md": "@y.md\n", "y.md": "@x.md\n@CLAUDE.md\n@y.md\n@z.md\n", "z.md": "z\n"},
        )
    )
    assert files == {"CLAUDE.md", "x.md", "y.md", "z.md"}
    assert findings == []


def test_a_file_first_reached_at_the_last_hop_is_not_read_again(tmp_path: Path) -> None:
    files = {
        "CLAUDE.md": "@d/1.md\n\n@d/shared.md\n",
        "d/1.md": "@2.md\n",
        "d/2.md": "@3.md\n",
        "d/3.md": "@shared.md\n",
        "d/shared.md": "@child.md\n",
        "d/child.md": "c\n",
    }
    assert "d/child.md" not in report(tree(tmp_path, files))[0]


@pytest.mark.parametrize(
    "name", ["notes.txt", "data.json", "noext", "Makefile", "run.sh", "conf.yaml", "code.py", ".env"]
)
def test_a_text_file_passes_its_imports_on(tmp_path: Path, name: str) -> None:
    files = {"CLAUDE.md": f"@t/{name}\n", f"t/{name}": "@after.md\n", "t/after.md": "a\n"}
    assert "t/after.md" in report(tree(tmp_path, files))[0]


@pytest.mark.parametrize("name", ["page.mdx", "rule.mdc", "infra.tf", "log.jsonl", "Dockerfile.dockerfile"])
def test_other_files_pass_nothing_on(tmp_path: Path, name: str) -> None:
    files = {"CLAUDE.md": f"@./t/{name}\n", f"t/{name}": "@after.md\n", "t/after.md": "a\n"}
    assert "t/after.md" not in report(tree(tmp_path, files))[0]


@pytest.mark.parametrize(
    "written",
    [
        "@v/a.md.",
        "@v/a.md,",
        "Read @v/a.md:",
        "(see @v/a.md)",
        "@v/a.md).,",
        "@v//a.md",
        "@v/a.md#part.",
        "| @v/a.md |\n|---|",
        "> @v/a.md",
        "## @v/a.md",
        "- @v/a.md",
        "**@v/a.md**",
        "[see @v/a.md](u)",
        "<!-- c --> @v/a.md",
        "a <b>@v/a.md</b>",
        "`a`@v/a.md",
        "text\n    @v/a.md",
    ],
)
def test_the_forms_claude_code_imports(tmp_path: Path, written: str) -> None:
    files = {"CLAUDE.md": "@hop.md\n", "hop.md": f"{written}\n", "v/a.md": "a\n"}
    assert "v/a.md" in report(tree(tmp_path, files))[0]


@pytest.mark.parametrize(
    "written",
    [
        "`@v/a.md`",
        "```\n@v/a.md\n```",
        "    @v/a.md",
        "<!-- @v/a.md -->",
        "a <!-- @v/a.md --> b",
        "<div>\n@v/a.md\n</div>",
        "(@v/a.md)",
        '"@v/a.md"',
        "\\@v/a.md",
        "see:@v/a.md",
        "~~@v/a.md~~",
        "![@v/a.md](u)",
        "[r]: @v/a.md",
        "f[^1]\n\n[^1]: @v/a.md",
        "<@v/a.md>",
        "@v/a.md'",
        "@v/a.md,and",
        "@v/a.md.bak",
    ],
)
def test_the_forms_claude_code_leaves_alone(tmp_path: Path, written: str) -> None:
    files = {"CLAUDE.md": "@hop.md\n", "hop.md": f"{written}\n", "v/a.md": "a\n"}
    assert "v/a.md" not in report(tree(tmp_path, files))[0]


def test_frontmatter_of_an_imported_file_imports_nothing(tmp_path: Path) -> None:
    files = {"CLAUDE.md": "@a.md\n", "a.md": "---\nk: @in.md\n---\n@body.md\n", "in.md": "i\n", "body.md": "b\n"}
    found = report(tree(tmp_path, files))[0]
    assert "body.md" in found
    assert "in.md" not in found


@pytest.mark.os_dependent
def test_imports_of_a_symlinked_file_are_read_from_its_target(tmp_path: Path) -> None:
    tree(tmp_path, {"docs/real.md": "@sib.md\n", "docs/sib.md": "s\n", "sib.md": "root\n"})
    (tmp_path / "CLAUDE.md").symlink_to("docs/real.md")
    files, _ = report(tmp_path)
    assert "docs/sib.md" in files


def test_an_absolute_path_inside_the_repository_is_followed(tmp_path: Path) -> None:
    tree(tmp_path, {"a.md": "a\n", "CLAUDE.md": f"@{tmp_path}/a.md\n"})
    assert "a.md" in report(tmp_path)[0]


def test_a_path_under_home_is_followed_inside_the_repository_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    root = tree(tmp_path / "repo", {"a.md": "a\n", "CLAUDE.md": "@~/repo/a.md\n@~/outside.md\n@../outside.md\n"})
    write(tmp_path / "outside.md", "@gone.md\n`x/gone.py`\n")
    files, findings = report(root)
    assert files == {"CLAUDE.md", "a.md"}
    assert findings == []


@pytest.mark.os_dependent
def test_a_link_out_of_the_repository_is_not_read(tmp_path: Path) -> None:
    root = tree(tmp_path / "repo", {"CLAUDE.md": "@a.md\n", "a.md": "@out.md\n"})
    write(tmp_path / "outside.md", "@gone.md\n")
    (root / "out.md").symlink_to(tmp_path / "outside.md")
    assert report(root)[1] == []


def test_a_rule_under_claude_rules_passes_its_imports_on(tmp_path: Path) -> None:
    files = {".claude/rules/r.md": "@../../n/a.md\n@gone.md\n", "n/a.md": "@b.md\n", "n/b.md": "b\n"}
    found, findings = report(tree(tmp_path, files))
    assert {"n/a.md", "n/b.md"} <= found
    assert findings == [".claude/rules/r.md:2: @gone.md imports a file that does not exist"]


@pytest.mark.os_dependent
def test_an_ignored_target_beside_a_symlinks_file_is_not_reported(tmp_path: Path) -> None:
    tree(tmp_path, {"docs/real.md": "@./local.md\n"})
    (tmp_path / "CLAUDE.md").symlink_to("docs/real.md")
    files = replace(repo_files_on_disk(tmp_path), ignored_paths=frozenset({"docs/local.md"}))
    assert agent_files.check(tmp_path, AgentsConfig(), files).findings == []


@pytest.mark.scaling
@pytest.mark.parametrize("shape", ["many roots on one chain", "many comments on one line"])
def test_following_imports_stays_linear(tmp_path: Path, shape: str) -> None:
    def make(n: int) -> tuple[Path, list[str]]:
        root = tmp_path / str(n)
        if shape == "many comments on one line":
            tree(root, {"CLAUDE.md": "@a.md\n", "a.md": "<!---->" * (200 * n) + "\n"})
            return root, ["CLAUDE.md"]
        roots = [f"p{i}/CLAUDE.md" for i in range(n)]
        tree(
            root,
            dict.fromkeys(roots, "@../index.md\n") | {"index.md": "@a.md\n@b.md\n", "a.md": "a\n", "b.md": "b\n"},
        )
        return root, roots

    def run(made: tuple[Path, list[str]]) -> None:
        root, roots = made
        files = repo_files_on_disk(root)
        agent_imports.loaded(
            agent_imports.worktree(root, files.files.__contains__), [], later=[[root] for root in roots]
        )

    assert_scales_linearly(make, run, 100)


@pytest.mark.parametrize(
    "name", ["(app)/y", "[id]", "+x", "$NAME", "{feature}/SPEC", "中", "é", "%x", "=x", "!x", "~x", ",x", "#x"]
)
def test_an_at_word_claude_code_takes_for_no_path_is_left_alone(tmp_path: Path, name: str) -> None:
    files = {"CLAUDE.md": f"@hop.md\n\n@{name}-gone.md\n", "hop.md": f"@{name}.md\n", f"{name}.md": "@gone.md\n"}
    found, findings = report(tree(tmp_path, files))
    assert f"{name}.md" not in found
    assert findings == []


@pytest.mark.parametrize("name", ["./(app)/y", "_u", "-d", ".hid/x", "0n", "a(b)", "d/中"])
def test_an_at_word_claude_code_takes_for_a_path(tmp_path: Path, name: str) -> None:
    files = {"CLAUDE.md": "@hop.md\n", "hop.md": f"@{name}.md\n", f"{name.removeprefix('./')}.md": "y\n"}
    assert f"{name.removeprefix('./')}.md" in report(tree(tmp_path, files))[0]


@pytest.mark.parametrize("rel", ["CLAUDE.md", ".claude/rules/r.md", "n/a.md"])
def test_an_import_in_frontmatter_is_not_reported(tmp_path: Path, rel: str) -> None:
    files = {"CLAUDE.md": "@n/a.md\n", "n/a.md": "a\n"}
    files[rel] = f"---\ndescription: replaces @gone.md of 2024\n---\n{files.get(rel, 'r')}\n"
    assert report(tree(tmp_path, files))[1] == []


@pytest.mark.parametrize(
    "written",
    [
        "<!-- a\nb --> @v/a.md",
        "<!-- s -->\n@v/a.md",
        "<!-- s --> <!-- t --> @v/a.md",
        "- <!-- s --> @v/a.md",
        "<!-- s --> `@b.md` @v/a.md",
        "<!-- c --> ` @v/a.md `",
    ],
)
def test_text_after_a_block_comment_is_read(tmp_path: Path, written: str) -> None:
    files = {"CLAUDE.md": "@hop.md\n", "hop.md": f"{written}\n", "v/a.md": "a\n"}
    assert "v/a.md" in report(tree(tmp_path, files))[0]


@pytest.mark.parametrize(
    "written",
    [
        "<!-- c --> `a @v/a.md`",
        "x\n\n<!-- TODO drop @v/a.md",
        "<!-- off\n@v/a.md",
        "<!-- c -->\n<!-- off @v/a.md",
        "<!-- off @v/a.md\nmore",
        "- <!-- off @v/a.md",
        "<!-- off @v/a.md --!>",
        "<!-- c --> **@v/a.md** explains it.",
        "<!-- c --> *@v/a.md*",
        "<!-- c --> _see @v/a.md_",
        "<!-- c --> [see @v/a.md](u)",
        "<!-- c --> <b>@v/a.md</b>",
        "<!-- c --> x&#32;@v/a.md",
        "    <!-- s --> @v/a.md",
        "<div>\n<!-- old -->\n@v/a.md\n</div>",
        "```\n<!--\n-->```\n@v/a.md\n```",
    ],
)
def test_a_comment_turns_no_code_or_html_into_an_import(tmp_path: Path, written: str) -> None:
    files = {"CLAUDE.md": "@hop.md\n", "hop.md": f"{written}\n", "v/a.md": "a\n"}
    assert "v/a.md" not in report(tree(tmp_path, files))[0]


def test_an_import_after_a_comment_keeps_its_place_below_frontmatter(tmp_path: Path) -> None:
    files = deep_and_direct("c/0.md", "c/0.md")
    front = "---\n" + "k: v\n" * 6 + "---\n"
    files.update({"CLAUDE.md": "@c/0.md\n", "c/0.md": f"{front}@2.md\n\n<!-- x --> @../s.md\n"})
    assert "child.md" not in report(tree(tmp_path, files))[0]


def deep_and_direct(deep: str, direct: str) -> dict[str, str]:
    """``deep`` reaches ``s.md`` at the last hop, ``direct`` imports it itself."""
    up = {owner: "../" * owner.count("/") for owner in (deep, direct)}
    files = {"c/1.md": "@2.md\n", "c/2.md": "@3.md\n", "c/3.md": "@../s.md\n", "s.md": "@child.md\n", "child.md": "c\n"}
    files[deep] = f"@{up[deep]}c/1.md\n"
    files[direct] = f"@{up[direct]}s.md\n"
    return files


@pytest.mark.parametrize(
    ("deep", "direct", "read"),
    [
        ("CLAUDE.md", ".claude/CLAUDE.md", False),
        (".claude/CLAUDE.md", "CLAUDE.md", True),
        ("CLAUDE.md", ".claude/rules/r.md", False),
        (".claude/rules/r.md", "CLAUDE.md", True),
        (".claude/rules/a.md", ".claude/rules/b.md", True),
        ("CLAUDE.md", "pkg/CLAUDE.md", True),
        ("pkg/CLAUDE.md", "pkg/.claude/CLAUDE.md", False),
    ],
)
def test_the_files_a_session_starts_with_share_what_they_have_read(
    tmp_path: Path, deep: str, direct: str, *, read: bool
) -> None:
    assert ("child.md" in report(tree(tmp_path, deep_and_direct(deep, direct)))[0]) is read


@pytest.mark.parametrize(
    ("beside", "rel", "followed"),
    [
        ({}, "AGENTS.md", True),
        ({".claude/rules/r.md": "r\n"}, "AGENTS.md", True),
        ({}, "pkg/AGENTS.md", True),
        ({"CLAUDE.md": "c\n"}, "AGENTS.md", False),
        ({".claude/CLAUDE.md": "c\n"}, "AGENTS.md", False),
        ({"CLAUDE.local.md": "c\n"}, "AGENTS.md", False),
        ({"CLAUDE.md": "c\n"}, "pkg/AGENTS.md", False),
        ({"pkg/CLAUDE.md": "c\n"}, "pkg/AGENTS.md", False),
        ({"two/CLAUDE.md": "c\n"}, "two/sub/AGENTS.md", True),
        ({}, ".github/copilot-instructions.md", False),
    ],
)
def test_nested_imports_are_followed_only_from_a_file_claude_code_loads(
    tmp_path: Path, beside: dict[str, str], rel: str, *, followed: bool
) -> None:
    up = "../" * rel.count("/")
    files = {**beside, rel: f"@{up}d/a.md\n", "d/a.md": "@b.md\n", "d/b.md": "@gone.md\n"}
    found, findings = report(tree(tmp_path, files))
    assert "d/a.md" in found
    assert ("d/b.md" in found) is followed
    assert bool(findings) is followed


@pytest.mark.os_dependent
def test_an_unreadable_rule_is_reported_once(tmp_path: Path) -> None:
    root = tree(tmp_path / "repo", {".claude/rules/a.md": "a\n"})
    write(tmp_path / "outside.md", "o\n")
    (root / ".claude/rules/r.md").symlink_to(tmp_path / "outside.md")
    assert len(report(root)[1]) == 1
