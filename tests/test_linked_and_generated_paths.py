"""Paths the docs check reads against a real git checkout that the listing alone cannot settle: a
path through a tracked symlink to a directory, and a shortened path to a file git ignores, which
code generation makes. Neither is ``missing`` while the repository may have it; a file that is not
there and that git would not ignore still is.
"""

from __future__ import annotations

import subprocess
from collections.abc import Mapping
from pathlib import Path

import pytest
from doc_config import doc_config
from fixture_repo import hermetic_git

from stack_intel.doc_refs import DocIndex, DocReport
from stack_intel.repo_files import list_repo_files

pytestmark = pytest.mark.os_dependent


def checkout_report(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    files: Mapping[str, str],
    *,
    symlinks: Mapping[str, str] = {},
    forced: tuple[str, ...] = (),
    untracked: Mapping[str, str] = {},
) -> DocReport:
    """The docs check of a git checkout of ``files``, with ``symlinks`` (path to target) tracked
    too, ``forced`` added although ignored, and ``untracked`` written but not added.
    """
    hermetic_git(monkeypatch, tmp_path / "home")
    root = tmp_path / "git"
    root.mkdir(exist_ok=True)
    for rel, text in files.items():
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_text(text, encoding="utf-8")
    for rel, target in symlinks.items():
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).symlink_to(target)
    subprocess.run(["git", "init", "-q"], cwd=root, check=True)
    subprocess.run(["git", "add", "."], cwd=root, check=True)
    if forced:
        subprocess.run(["git", "add", "-f", *forced], cwd=root, check=True)
    for rel, text in untracked.items():
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_text(text, encoding="utf-8")
    config = doc_config({"scope": ["**/*.md"], "reachability": None, "rules": []})
    return DocIndex(root).report(list_repo_files(root), [], [], [], [], frontend_available=True, config=config)


def path_verdicts(report: DocReport, doc: str = "docs/guide.md") -> dict[str, tuple[str, str | None]]:
    return {r.text: (r.status, r.target) for r in report.docs[doc].references if r.kind == "path"}


def test_a_path_through_a_tracked_directory_symlink_resolves_to_its_target(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    files = {
        ".gitignore": "*.gen.py\n",
        "real/mod.py": "x = 1\n",
        "real/sub/deep.py": "x = 1\n",
        "a/keep.py": "x = 1\n",
        "docs/guide.md": (
            "`alias/mod.py` `a/link/mod.py` `../alias/sub/deep.py` `alias/sub/`\n\n`alias/gone.py` `alias/out.gen.py`\n"
        ),
    }
    report = checkout_report(tmp_path, monkeypatch, files, symlinks={"alias": "real", "a/link": "../real"})
    assert path_verdicts(report) == {
        "alias/mod.py": ("ok", "real/mod.py"),
        "a/link/mod.py": ("ok", "real/mod.py"),
        "../alias/sub/deep.py": ("ok", "real/sub/deep.py"),
        "alias/sub/": ("ok", "real/sub"),
        # The target holds no such file, and git would not ignore one there.
        "alias/gone.py": ("missing", "alias/gone.py"),
        # git ignores the file the symlink leads to.
        "alias/out.gen.py": ("local_only", "alias/out.gen.py"),
    }


def test_a_symlink_that_leaves_the_repository_or_leads_to_another_symlink_is_not_followed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    files = {"real/mod.py": "x = 1\n", "docs/guide.md": "`out/mod.py` `chain/mod.py` `loop/mod.py` `abs/mod.py`\n"}
    symlinks = {"out": "../outside", "chain": "alias", "alias": "real", "loop": "loop", "abs": str(outside)}
    report = checkout_report(tmp_path, monkeypatch, files, symlinks=symlinks)
    verdicts = {r.text: (r.status, r.checked) for r in report.docs["docs/guide.md"].references if r.kind == "path"}
    assert verdicts == {
        "out/mod.py": ("not_checked", False),
        "chain/mod.py": ("not_checked", False),
        "loop/mod.py": ("not_checked", False),
        "abs/mod.py": ("not_checked", False),
    }


GENERATED = {
    ".gitignore": "*.pb.go\n!keep.pb.go\nlogs\ninternal/pb/*.json\ndist/\n",
    "internal/.gitignore": "*_pb2.py\n",
    "other/.gitignore": "*.gen.ts\n",
    "other/x.ts": "export {};\n",
    "logs/.gitignore": "*\n",
    "tmp/.gitignore": "*\n*.*\n.*\n**\n!.gitignore\n",
    "internal/pb/service.proto": 'syntax = "proto3";\n',
    "app/config/base.py": "x = 1\n",
    "app/config/app.toml": "x = 1\n",
    "web/utils/x.ts": "export {};\n",
    "web/pb/y.ts": "export {};\n",
    "a/dist/keep.js": "x\n",
    "models/base.py": "class Base: pass\n",
    "cmd/server/main.go": "package main\n",
}


@pytest.mark.parametrize(
    ("text", "status", "cited"),
    [
        # A specific file-name rule of the root, or of a .gitignore above where the file would be.
        ("pb/hello.pb.go", "not_checked", "*.pb.go"),
        ("pb/hello_pb2.py", "not_checked", "*_pb2.py"),
        # A full-path rule, where the file would be under the tracked `internal/pb`.
        ("pb/schema.json", "not_checked", "internal/pb/*.json"),
        # An ignored directory on the shortened path's way (`a/dist/keep.js` is force-added).
        ("dist/old.js", "not_checked", "dist/"),
        # Nothing ignores these.
        ("pb/gone.py", "missing", None),
        ("models/gone.py", "missing", None),
        # A later negation re-includes the name.
        ("pb/keep.pb.go", "missing", None),
        # `logs` ignores `logs/gone.py` as a directory, not by its name.
        ("pb/gone.ts", "missing", None),
        # `*`, `*.*`, `.*` and `**` say nothing about a name (`tmp/.gitignore` keeps a directory).
        ("config/settings.py", "missing", None),
        ("utils/gone.ts", "missing", None),
        # A rule of `other/.gitignore` applies only under `other/`.
        ("pb/x.gen.ts", "missing", None),
        # Only tracked .gitignore files count: not info/exclude or the global excludes file.
        ("config/app.yaml", "missing", None),
        ("pb/x_gen.go", "missing", None),
    ],
)
def test_a_shortened_path_is_not_checked_only_where_a_specific_tracked_rule_ignores_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, text: str, status: str, cited: str | None
) -> None:
    hermetic_git(monkeypatch, tmp_path / "home")
    (tmp_path / "home" / ".config" / "git").mkdir(parents=True)
    (tmp_path / "home" / ".config" / "git" / "ignore").write_text("*.yaml\n", encoding="utf-8")
    files = {**GENERATED, "docs/guide.md": f"`{text}`\n"}
    root = tmp_path / "git"
    (root / ".git" / "info").mkdir(parents=True)
    (root / ".git" / "info" / "exclude").write_text("*_gen.go\n", encoding="utf-8")
    report = checkout_report(tmp_path, monkeypatch, files, forced=("logs/.gitignore", "a/dist/keep.js"))
    (found,) = [r for r in report.docs["docs/guide.md"].references if r.kind == "path"]
    assert found.status == status, found
    if cited is not None:
        assert f"({cited}, line" in (found.detail or "")


def test_a_link_through_a_directory_symlink_fails_with_the_link_to_its_target(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # GitHub answers 404 for a blob or tree URL through a directory symlink, so the link stays broken.
    outside = tmp_path / "outside"
    outside.mkdir()
    files = {
        "real/mod.py": "x = 1\n",
        "real/sub/notes.md": "# Notes\n",
        "docs/guide/intro.md": (
            "[a](../../alias/mod.py#L1) [b](../../alias/sub/) [c](/alias/sub/notes.md)\n\n"
            "[d](../../alias/gone.py) [e](../../out/x.py) [f](../../loop/x.py)\n"
        ),
    }
    symlinks = {"alias": "real", "out": "../outside", "loop": "loop"}
    report = checkout_report(tmp_path, monkeypatch, files, symlinks=symlinks)
    links = {r.text: r for r in report.docs["docs/guide/intro.md"].references if r.kind == "link"}
    assert {text: (r.status, r.fix) for text, r in links.items() if text.startswith(("../../alias/", "/alias/"))} == {
        "../../alias/mod.py#L1": (
            "missing",
            "link to ../../real/mod.py#L1, since GitHub does not follow the directory symlink alias",
        ),
        "../../alias/sub/": (
            "missing",
            "link to ../../real/sub/, since GitHub does not follow the directory symlink alias",
        ),
        "/alias/sub/notes.md": (
            "missing",
            "link to /real/sub/notes.md, since GitHub does not follow the directory symlink alias",
        ),
        "../../alias/gone.py": ("missing", "remove the mention, or restore alias/gone.py"),
    }
    assert links["../../alias/mod.py#L1"].detail == (
        "GitHub does not follow a directory symlink in a link (alias -> real); the file is at real/mod.py"
    )
    assert links["../../alias/gone.py"].detail == "alias/gone.py does not exist"
    assert (links["../../out/x.py"].status, links["../../loop/x.py"].status) == ("not_checked", "not_checked")


def test_a_checkout_without_symlinks_reads_each_target_from_its_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Git for Windows checks a symlink out as a plain file holding its target (`core.symlinks=false`).
    files = {
        "real/mod.py": "x = 1\n",
        "docs/guide.md": "`alias/mod.py` `alias/gone.py`\n\n[a](../alias/mod.py)\n",
    }
    checkout_report(tmp_path / "source", monkeypatch, files, symlinks={"alias": "real"})
    source = tmp_path / "source" / "git"
    subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "init"], cwd=source, check=True
    )
    clone = tmp_path / "clone"
    subprocess.run(["git", "clone", "-q", "-c", "core.symlinks=false", str(source), str(clone)], check=True)
    assert (clone / "alias").is_file()
    config = doc_config({"scope": ["**/*.md"], "reachability": None, "rules": []})
    report = DocIndex(clone).report(list_repo_files(clone), [], [], [], [], frontend_available=True, config=config)
    found = {r.text: r for r in report.docs["docs/guide.md"].references}
    assert (found["alias/mod.py"].status, found["alias/mod.py"].target) == ("ok", "real/mod.py")
    assert found["alias/gone.py"].status == "missing"
    assert found["../alias/mod.py"].status == "missing"
    assert "GitHub does not follow" in (found["../alias/mod.py"].detail or "")


def test_a_file_claim_through_a_directory_symlink_is_checked_at_the_target(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    files = {
        "real/mod.py": "class Foo:\n    pass\n",
        "docs/guide.md": "`Foo` is defined in `alias/mod.py`.\n\n`Gone` is defined in `alias/mod.py`.\n",
    }
    report = checkout_report(tmp_path, monkeypatch, files, symlinks={"alias": "real"})
    claims = [(r.status, r.target) for r in report.docs["docs/guide.md"].references if r.kind == "file_claim"]
    assert claims == [("ok", "real/mod.py::Foo"), ("wrong_file", "real/mod.py::Gone")]


def test_an_untracked_directory_does_not_change_a_shortened_path_verdict(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    files = {
        "sandbox/.gitignore": "*.py\n",
        "src/app/config/base.py": "x = 1\n",
        "docs/guide.md": "`config/settings.py`\n",
    }
    clean = checkout_report(tmp_path / "clean", monkeypatch, files)
    assert path_verdicts(clean)["config/settings.py"][0] == "missing"
    local = checkout_report(tmp_path / "local", monkeypatch, files, untracked={"sandbox/x/config/notes.txt": "x\n"})
    assert path_verdicts(local)["config/settings.py"][0] == "missing"


@pytest.mark.parametrize(
    ("extra", "expected"),
    [
        ({"lib/real/mod.py": "class Other:\n    pass\n"}, ("not_checked", "not_checked")),
        ({"lib/alias/mod.py": "class Bar:\n    pass\n"}, ("not_checked", "ok")),
    ],
)
def test_a_file_claim_through_a_symlink_is_no_stricter_than_through_its_target(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, extra: dict[str, str], expected: tuple[str, str]
) -> None:
    files = {
        "real/mod.py": "class Foo:\n    pass\n",
        **extra,
        "docs/guide.md": "`Bar` is defined in `alias/mod.py`.\n\n`Bar` is defined in `real/mod.py`.\n",
    }
    report = checkout_report(tmp_path, monkeypatch, files, symlinks={"alias": "real"})
    claims = [r.status for r in report.docs["docs/guide.md"].references if r.kind == "file_claim"]
    assert (claims[0], claims[1]) == (expected[0], "not_checked" if "lib/real/mod.py" in extra else "wrong_file")
