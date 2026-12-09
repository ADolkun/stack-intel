"""Paths the docs check reads against a real git checkout that the listing alone cannot settle: a
path through a tracked symlink to a directory, and a shortened path to a file git ignores, which
code generation makes. Neither is ``missing`` while the repository may have it; a file that is not
there and that git would not ignore still is."""

from __future__ import annotations

import subprocess
from collections.abc import Mapping
from pathlib import Path

import pytest
from doc_config import doc_config
from fixture_repo import hermetic_git

from stack_intel.doc_refs import DocIndex, DocReport
from stack_intel.repo_files import list_repo_files


def checkout_report(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    files: Mapping[str, str],
    *,
    symlinks: Mapping[str, str] = {},  # noqa: B006
    forced: tuple[str, ...] = (),
) -> DocReport:
    """The docs check of a git checkout of ``files``, with ``symlinks`` (path to target) tracked
    too and ``forced`` added although ignored."""
    hermetic_git(monkeypatch, tmp_path / "home")
    root = tmp_path / "git"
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
    config = doc_config({"scope": ["**/*.md"], "reachability": None, "rules": []})
    return DocIndex(root).report(list_repo_files(root), [], [], [], [], True, config)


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
    ".gitignore": "*.pb.go\nlogs\ninternal/pb/*.json\n",
    "internal/.gitignore": "*_pb2.py\n",
    "logs/.gitignore": "*\n",
    "internal/pb/service.proto": 'syntax = "proto3";\n',
    "models/base.py": "class Base: pass\n",
    "cmd/server/main.go": "package main\n",
}


def test_a_shortened_path_to_a_file_git_would_ignore_is_not_checked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    doc = "`pb/hello.pb.go` `pb/hello_pb2.py` `pb/schema.json`\n\n`pb/gone.py` `models/gone.py`\n"
    report = checkout_report(tmp_path, monkeypatch, {**GENERATED, "docs/guide.md": doc}, forced=("logs/.gitignore",))
    found = {r.text: (r.status, r.detail) for r in report.docs["docs/guide.md"].references if r.kind == "path"}
    status = {text: verdict[0] for text, verdict in found.items()}
    assert status == {
        # A file-name rule of any ignore file: the root's, or one in a subdirectory.
        "pb/hello.pb.go": "not_checked",
        "pb/hello_pb2.py": "not_checked",
        # Placed under the tracked directory that ends with `pb`, git ignores it.
        "pb/schema.json": "not_checked",
        # Nothing ignores these; `logs` ignores `logs/gone.py` as a directory, not by its name.
        "pb/gone.py": "missing",
        "models/gone.py": "missing",
    }
    assert "*.pb.go" in (found["pb/hello.pb.go"][1] or "")
    assert "*_pb2.py" in (found["pb/hello_pb2.py"][1] or "")
    assert "internal/pb/schema.json" in (found["pb/schema.json"][1] or "")


def test_shortened_paths_ask_git_once(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[bytes | None] = []
    real_run = subprocess.run

    def counting(argv, *args, **kwargs):  # noqa: ANN001, ANN002, ANN003, ANN202
        if "check-ignore" in argv:
            calls.append(kwargs.get("input"))
        return real_run(argv, *args, **kwargs)

    monkeypatch.setattr(subprocess, "run", counting)
    doc = "`pb/a.pb.go` `pb/b.pb.go` `pb/schema.json` `pb/gone.py` `models/gone.py`\n"
    checkout_report(tmp_path, monkeypatch, {**GENERATED, "docs/guide.md": doc}, forced=("logs/.gitignore",))
    assert len(calls) == 1
