"""Tests for the shared foundations: file walking, problems, route paths, lock pins,
the result shapes and the interpreter floor.
"""

from __future__ import annotations

import ast
import hashlib
import json
import os
import re
import threading
from collections.abc import Callable
from pathlib import Path
from typing import Any, get_args, get_type_hints

import pytest

from stack_intel import (
    backend_model,
    code_paths,
    config,
    file_reads,
    problems,
    queries,
    repo_files,
    result_types,
    route_paths,
    toolchain_pins,
)


def _write(path: Path, text: str = "x\n") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def test_iter_source_files_filters_sorts_and_skips(tmp_path: Path) -> None:
    root = tmp_path / "frontend"
    _write(root / "b.tsx")
    _write(root / "a" / "z.ts")
    _write(root / "a" / "y.jsx")
    _write(root / "a" / "notes.md")
    for skipped in ("node_modules", ".next", "dist", ".git", "__pycache__", ".venv", "venv", ".hidden"):
        _write(root / skipped / "skip.ts")
    found: list[problems.Problem] = []
    files = code_paths.iter_source_files(root, code_paths.TS_SUFFIXES, tmp_path, found)
    assert [f.rel for f in files] == ["frontend/a/y.jsx", "frontend/a/z.ts", "frontend/b.tsx"]
    assert found == []
    first = files[0]
    assert first.path == root / "a" / "y.jsx"
    st = first.path.stat()
    assert first.stamp == code_paths.FileStamp(st.st_mtime_ns, st.st_size, st.st_ino, st.st_ctime_ns)


@pytest.mark.os_dependent
@pytest.mark.parametrize("walked", ["the repository", "a subdirectory", "a symlinked spelling", "outside"])
def test_iter_source_files_relative_paths_are_rel_posixs(tmp_path: Path, walked: str) -> None:
    """The walk takes a path spelled under the repository root apart as a string, and leaves every
    other spelling to ``rel_posix``.
    """
    repo = tmp_path / "repo"
    for rel in ("frontend/a/z.ts", "frontend/b.tsx", "top.ts"):
        _write(repo / rel)
    _write(tmp_path / "outside" / "o.ts")
    (tmp_path / "link").symlink_to(repo, target_is_directory=True)
    root = {
        "the repository": repo,
        "a subdirectory": repo / "frontend",
        "a symlinked spelling": tmp_path / "link" / "frontend",
        "outside": tmp_path / "outside",
    }[walked]
    found: list[problems.Problem] = []
    plain = code_paths.iter_source_files(root, code_paths.TS_SUFFIXES, repo, found)
    rels = [f.rel for f in plain]
    assert rels
    assert rels == [code_paths.rel_posix(f.path, repo) for f in plain]
    seen = code_paths.iter_source_files(root, code_paths.TS_SUFFIXES, repo, found, visible=frozenset(rels))
    assert [f.rel for f in seen] == rels
    assert found == []
    if walked == "a symlinked spelling":
        assert rels == ["frontend/a/z.ts", "frontend/b.tsx"]


def test_generated_output_is_skipped_only_directly_under_its_parent(tmp_path: Path) -> None:
    frontend = tmp_path / "frontend"
    for name in sorted(code_paths.FRONTEND_GENERATED_DIRS):
        _write(frontend / name / "skip.ts")
    _write(frontend / "app" / "build" / "page.tsx")
    _write(frontend / "app" / "coverage" / "x.ts")
    backend = tmp_path / "backend"
    _write(backend / "coverage" / "report.py")
    _write(backend / "build" / "steps.py")

    def rels(root: Path, suffixes: tuple[str, ...], generated_parent: Path | None = None) -> list[str]:
        found: list[problems.Problem] = []
        files = code_paths.iter_source_files(root, suffixes, tmp_path, found, generated_parent=generated_parent)
        assert found == []
        return [f.rel for f in files]

    assert rels(frontend, code_paths.TS_SUFFIXES, generated_parent=frontend) == [
        "frontend/app/build/page.tsx",
        "frontend/app/coverage/x.ts",
    ]
    # The default walk, used for Python, keeps every generated-looking name.
    assert rels(backend, (".py",)) == ["backend/build/steps.py", "backend/coverage/report.py"]
    assert len(rels(frontend, code_paths.TS_SUFFIXES)) == len(code_paths.FRONTEND_GENERATED_DIRS) + 2
    # A walk from the repo root skips them under frontend/ only.
    assert rels(tmp_path, (".py", ".ts", ".tsx"), generated_parent=frontend) == [
        "backend/build/steps.py",
        "backend/coverage/report.py",
        "frontend/app/build/page.tsx",
        "frontend/app/coverage/x.ts",
    ]


def test_iter_source_files_missing_root_names_directory_and_step(tmp_path: Path) -> None:
    found: list[problems.Problem] = []
    assert code_paths.iter_source_files(tmp_path / "gone", (".py",), tmp_path, found, stage="di_map") == []
    [problem] = found
    assert problem.kind == "list_failed"
    assert problem.category == "content_lost"
    assert problem.step == "list directory"
    assert problem.stage == "di_map"
    assert problem.file == "gone"
    assert problem.exception == "FileNotFoundError"
    assert problem.message.startswith("gone: could not list directory (FileNotFoundError:")


@pytest.mark.skipif(os.name == "nt" or os.geteuid() == 0, reason="needs POSIX permissions as a non-root user")
def test_iter_source_files_unreadable_directory_is_a_diagnostic(tmp_path: Path) -> None:
    _write(tmp_path / "ok.py")
    locked = tmp_path / "locked"
    _write(locked / "hidden.py")
    locked.chmod(0)
    try:
        found: list[problems.Problem] = []
        files = code_paths.iter_source_files(tmp_path, (".py",), tmp_path, found)
    finally:
        locked.chmod(0o755)
    assert [f.rel for f in files] == ["ok.py"]
    assert [(p.kind, p.step, p.file) for p in found] == [("list_failed", "list directory", "locked")]
    assert "PermissionError" in found[0].message


def test_iter_source_files_stat_failure_names_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _write(tmp_path / "a.py")
    _write(tmp_path / "b.py")

    def failing_stat(entry: os.DirEntry[str]) -> os.stat_result:
        if entry.name == "a.py":
            raise PermissionError(13, "Permission denied")
        return entry.stat(follow_symlinks=False)

    monkeypatch.setattr(code_paths, "_stat", failing_stat)
    found: list[problems.Problem] = []
    files = code_paths.iter_source_files(tmp_path, (".py",), tmp_path, found)
    assert [f.rel for f in files] == ["b.py"]
    assert [(p.kind, p.step, p.file) for p in found] == [("stat_failed", "stat file", "a.py")]
    assert found[0].message.startswith("a.py: could not stat file (PermissionError:")


@pytest.mark.parametrize(
    ("rel", "expected"),
    [
        ("frontend/components/__tests__/Table.tsx", True),
        ("frontend/__mocks__/api.ts", True),
        ("frontend/test/setup.ts", True),
        ("frontend/e2e/login.ts", True),
        ("frontend/components/Table.test.tsx", True),
        ("frontend/lib/api.spec.mts", True),
        ("frontend/lib/a.test.cjs", True),
        ("backend/tests/routes/x.py", True),
        ("backend/service_backend/test_utils.py", True),
        ("backend/service_backend/x_test.py", True),
        ("backend/conftest.py", True),
        ("frontend\\components\\__tests__\\Table.tsx", True),
        ("frontend/components/Table.tsx", False),
        ("frontend/lib/testing-utils.ts", False),
        ("frontend/lib/latest.ts", False),
        ("backend/service_backend/testing.py", False),
        ("backend/service_backend/contest.py", False),
        ("tests.py", False),
    ],
)
def test_is_test_path_is_one_rule_for_python_and_js(rel: str, expected: bool) -> None:
    assert code_paths.is_test_path(rel) is expected


def test_split_source_lines_matches_ast_line_numbers() -> None:
    source = "a = 1\r\nb = '\x0c\x85\u2028'\rc = 3\nd = 4\n"
    lines = code_paths.split_source_lines(source)
    tree = ast.parse(source)
    for node in tree.body:
        assert isinstance(node, ast.Assign)
        target = node.targets[0]
        assert isinstance(target, ast.Name)
        assert lines[node.lineno - 1].startswith(f"{target.id} = ")
    assert lines == ["a = 1", "b = '\x0c\x85\u2028'", "c = 3", "d = 4", ""]


def test_read_python_source_decodes_like_the_interpreter(tmp_path: Path) -> None:
    utf8 = tmp_path / "utf8.py"
    utf8.write_bytes("x = 'é'\n".encode())
    bom = tmp_path / "bom.py"
    bom.write_bytes(b"\xef\xbb\xbfx = 1\n")
    latin = tmp_path / "latin.py"
    latin.write_bytes(b"# -*- coding: latin-1 -*-\nx = '\xe9'\n")
    assert code_paths.read_python_source(utf8) == ("x = 'é'\n", None)
    assert code_paths.read_python_source(bom) == ("x = 1\n", None)
    text, problem = code_paths.read_python_source(latin)
    assert problem is None
    assert text is not None
    assert "'é'" in text


def test_read_python_source_names_read_and_decode_steps(tmp_path: Path) -> None:
    text, problem = code_paths.read_python_source(tmp_path / "missing.py", "backend/missing.py", stage="symbols")
    assert text is None
    assert problem is not None
    assert (problem.kind, problem.step, problem.file, problem.stage) == (
        "read_failed",
        "read file",
        "backend/missing.py",
        "symbols",
    )
    assert problem.message.startswith("backend/missing.py: could not read file (FileNotFoundError:")

    bad = tmp_path / "bad.py"
    bad.write_bytes(b"x = 1\ny = 2\nz = '\xff\xfe'\n")
    text, problem = code_paths.read_python_source(bad, "bad.py")
    assert text is None
    assert problem is not None
    assert (problem.kind, problem.step, problem.exception) == ("decode_failed", "decode file", "UnicodeDecodeError")

    # Bad bytes in the first two lines fail encoding detection, which raises SyntaxError;
    # that is a decode failure, never an interpreter-version hint.
    early = tmp_path / "early.py"
    early.write_bytes(b"x = '\xff\xfe'\n")
    text, problem = code_paths.read_python_source(early, "early.py")
    assert problem is not None
    assert (problem.kind, problem.step, problem.exception) == ("decode_failed", "decode file", "SyntaxError")
    assert problem.likely_cause is None

    cookie = tmp_path / "cookie.py"
    cookie.write_bytes(b"# coding: no-such-codec\nx = 1\n")
    text, problem = code_paths.read_python_source(cookie, "cookie.py")
    assert text is None
    assert problem is not None
    assert (problem.kind, problem.step) == ("decode_failed", "decode file")


posix_only = pytest.mark.skipif(os.name == "nt", reason="FIFOs, devices and symlinks without privileges are POSIX")


@pytest.mark.os_dependent
def test_a_regular_file_and_an_in_repo_symlink_to_one_are_read(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    real = _write(repo / "notes" / "real.md", "# Real\n")
    (repo / "docs").mkdir()
    (repo / "docs" / "link.md").symlink_to("../notes/real.md")
    assert file_reads.read_regular_file(real, repo) == b"# Real\n"
    assert file_reads.read_regular_file(repo / "docs" / "link.md", repo) == b"# Real\n"
    assert file_reads.regular_file_stat(repo / "docs" / "link.md", repo).st_size == 7


@pytest.mark.os_dependent
@posix_only
@pytest.mark.parametrize(
    ("target", "reason"),
    [
        ("gone/x.py", "symlink target does not exist"),
        ("/dev/zero", "symlink points outside the repository"),
        ("pipe", "symlink target is a FIFO"),
        ("sub", "symlink target is a directory"),
    ],
    ids=["dangling", "device-outside", "fifo-inside", "directory"],
)
def test_a_symlink_to_anything_but_a_regular_file_in_the_repo_is_refused_without_opening_it(
    tmp_path: Path, target: str, reason: str
) -> None:
    repo = tmp_path / "repo"
    (repo / "sub").mkdir(parents=True)
    os.mkfifo(repo / "pipe")
    (repo / "link").symlink_to(target)
    with pytest.raises(file_reads.NotRegularFile) as caught:
        file_reads.read_regular_file(repo / "link", repo)
    assert str(caught.value) == reason
    with pytest.raises(file_reads.NotRegularFile):
        file_reads.regular_file_stat(repo / "link", repo)


@pytest.mark.os_dependent
@posix_only
def test_without_a_root_a_symlink_may_leave_the_directory_but_must_reach_a_regular_file(tmp_path: Path) -> None:
    outside = _write(tmp_path / "outside.txt", "out\n")
    (tmp_path / "repo").mkdir()
    (tmp_path / "repo" / "out").symlink_to(outside)
    (tmp_path / "repo" / "zero").symlink_to("/dev/zero")
    assert file_reads.read_regular_file(tmp_path / "repo" / "out") == b"out\n"
    with pytest.raises(file_reads.NotRegularFile, match="symlink points outside the repository"):
        file_reads.read_regular_file(tmp_path / "repo" / "out", tmp_path / "repo")
    with pytest.raises(file_reads.NotRegularFile, match="symlink target is a device"):
        file_reads.read_regular_file(tmp_path / "repo" / "zero")


@pytest.mark.os_dependent
@posix_only
def test_a_fifo_is_refused_without_blocking(tmp_path: Path) -> None:
    os.mkfifo(tmp_path / "pipe")
    with pytest.raises(file_reads.NotRegularFile, match="is a FIFO"):
        code_paths.read_file_bytes(tmp_path / "pipe")


@pytest.mark.os_dependent
@posix_only
def test_a_symlinked_parent_directory_cannot_lead_out_of_the_repository(tmp_path: Path) -> None:
    _write(tmp_path / "outside" / "s.txt", "secret\n")
    _write(tmp_path / "outside" / ".python-version", "3.99\n")
    _write(tmp_path / "repo" / "real" / "s.txt", "inside\n")
    (tmp_path / "repo" / "backend").symlink_to("../outside")
    (tmp_path / "repo" / "alias").symlink_to("real")
    repo = tmp_path / "repo"
    with pytest.raises(file_reads.NotRegularFile, match="a symlinked directory leads outside the repository"):
        file_reads.read_regular_file(repo / "backend" / "s.txt", repo)
    with pytest.raises(file_reads.NotRegularFile):
        file_reads.regular_file_stat(repo / "backend" / "s.txt", repo)
    assert problems.read_min_python(repo / "backend" / ".python-version", repo) == (
        problems._FALLBACK_MIN_PYTHON,
        "cannot read it (NotRegularFile: a symlinked directory leads outside the repository)",
    )
    assert file_reads.read_regular_file(repo / "alias" / "s.txt", repo) == b"inside\n"


@pytest.mark.os_dependent
@posix_only
def test_a_root_is_resolved_once_per_block_and_again_in_the_next(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write(tmp_path / "a" / "x.txt", "a\n")
    _write(tmp_path / "a" / "secret.txt", "secret\n")
    _write(tmp_path / "b" / "x.txt", "b\n")
    (tmp_path / "b" / "leak.txt").symlink_to("../a/secret.txt")
    root = tmp_path / "root"
    root.symlink_to("a")
    real_realpath = os.path.realpath
    resolved: list[str] = []

    def counting(path: Any, *args: Any, **kwargs: Any) -> str:
        if Path(path) == root:
            resolved.append(os.fspath(path))
        return real_realpath(path, *args, **kwargs)

    monkeypatch.setattr(os.path, "realpath", counting)
    with file_reads.one_root_resolution():
        assert [file_reads.read_regular_file(root / "x.txt", root) for _ in range(3)] == [b"a\n"] * 3
        with file_reads.one_root_resolution():
            assert file_reads.read_regular_file(root / "secret.txt", root) == b"secret\n"
    assert len(resolved) == 1
    # The next block sees the root's new target, so a link into the old one leads outside it.
    root.unlink()
    root.symlink_to("b")
    with file_reads.one_root_resolution():
        assert file_reads.read_regular_file(root / "x.txt", root) == b"b\n"
        with pytest.raises(file_reads.NotRegularFile, match="symlink points outside the repository"):
            file_reads.read_regular_file(root / "leak.txt", root)
    assert len(resolved) == 2
    file_reads.read_regular_file(root / "x.txt", root)
    file_reads.read_regular_file(root / "x.txt", root)
    assert len(resolved) == 4


@pytest.mark.os_dependent
def test_one_listing_resolves_each_root_once(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = tmp_path / "repo"
    _write(root / "x.txt")
    calls: list[str] = []
    real_realpath = os.path.realpath
    monkeypatch.setattr(os.path, "realpath", lambda p, *a, **k: calls.append(os.fspath(p)) or real_realpath(p, *a, **k))
    with repo_files.one_listing():
        file_reads.read_regular_file(root / "x.txt", root)
        file_reads.read_regular_file(root / "x.txt", root)
    assert calls.count(os.fspath(root)) == 1


@pytest.mark.os_dependent
@posix_only
def test_the_open_itself_never_blocks_on_a_fifo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Past the checks before the open (a path swapped for a FIFO after its
    stat), O_NONBLOCK keeps the open from waiting for a writer.
    """
    regular = _write(tmp_path / "regular")
    os.mkfifo(tmp_path / "pipe")
    monkeypatch.setattr(file_reads, "_regular", lambda _path, _root: (str(tmp_path / "pipe"), regular.stat()))
    outcome: list[BaseException | bytes] = []

    def read() -> None:
        try:
            outcome.append(file_reads.read_regular_file(tmp_path / "pipe"))
        except OSError as exc:
            outcome.append(exc)

    worker = threading.Thread(target=read, daemon=True)
    worker.start()
    worker.join(timeout=5)
    if worker.is_alive():
        with (tmp_path / "pipe").open("wb"):  # unblocks the reader so the thread can end
            pass
        pytest.fail("opening the FIFO blocked")
    [result] = outcome
    assert isinstance(result, file_reads.NotRegularFile)
    assert str(result) == "is a FIFO"


def test_a_file_replaced_between_its_stat_and_the_open_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    first = _write(tmp_path / "first")
    second = _write(tmp_path / "second")
    monkeypatch.setattr(file_reads, "_regular", lambda _path, _root: (str(second), first.stat()))
    with pytest.raises(file_reads.RefusedFile, match="replaced while it was opened"):
        file_reads.read_regular_file(first)


def test_a_file_over_the_read_limit_is_refused(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(file_reads, "MAX_FILE_BYTES", 8)
    _write(tmp_path / "small", "12345678")
    _write(tmp_path / "big", "123456789")
    assert file_reads.read_regular_file(tmp_path / "small") == b"12345678"
    with pytest.raises(file_reads.FileTooLarge, match="9 bytes is over the"):
        file_reads.read_regular_file(tmp_path / "big")
    _, _, problem = code_paths.read_bytes_with_digest(tmp_path / "big", "big")
    assert problem is not None
    assert problem.kind == "read_failed"
    assert "9 bytes is over the" in problem.message


def test_read_regular_text_translates_newlines_like_read_text(tmp_path: Path) -> None:
    path = tmp_path / "crlf"
    path.write_bytes(b"\xef\xbb\xbfa\r\nb\rc\n")
    assert file_reads.read_regular_text(path, encoding="utf-8-sig") == path.read_text(encoding="utf-8-sig")


def test_is_racy_uses_the_two_second_window() -> None:
    stamp = code_paths.FileStamp(mtime_ns=10_000_000_000, size=1, ino=1, ctime_ns=10_000_000_000)
    assert code_paths.is_racy(stamp, now_ns=11_999_999_999)
    assert not code_paths.is_racy(stamp, now_ns=12_000_000_000)
    assert code_paths.is_racy(stamp, now_ns=9_000_000_000)  # mtime in the future
    assert not code_paths.is_racy(stamp, now_ns=10_500_000_000, window_ns=100)


def test_is_racy_measures_from_the_newer_of_mtime_and_ctime() -> None:
    """A file whose mtime was set back is still as recent as its ctime."""
    restored = code_paths.FileStamp(mtime_ns=1_000_000_000, size=1, ino=1, ctime_ns=10_000_000_000)
    assert code_paths.is_racy(restored, now_ns=11_999_999_999)
    assert not code_paths.is_racy(restored, now_ns=12_000_000_000)
    future_mtime = code_paths.FileStamp(mtime_ns=10_000_000_000, size=1, ino=1, ctime_ns=1_000_000_000)
    assert code_paths.is_racy(future_mtime, now_ns=11_999_999_999)


def test_a_same_size_rewrite_with_its_mtime_restored_changes_the_stamp(
    tmp_path: Path, rewrite_keeping_mtime: Callable[[Path, str], None]
) -> None:
    """ctime is set by the kernel on every write and cannot be set back, so the
    stamp changes even though mtime, size and inode all match again.
    """
    path = _write(tmp_path / "a.py", "x = 1\n")
    stamp = code_paths.FileStamp.from_stat(path.stat())
    rewrite_keeping_mtime(path, "x = 2\n")
    assert code_paths.FileStamp.from_stat(path.stat()) != stamp


def test_is_under_compares_whole_segments() -> None:
    assert code_paths.is_under("vendor/sub", "vendor/sub")
    assert code_paths.is_under("vendor/sub/a.md", "vendor/sub")
    assert code_paths.is_under("vendor/sub/a.md", "vendor/sub/")
    assert not code_paths.is_under("vendor/subway.md", "vendor/sub")
    assert not code_paths.is_under("vendor", "vendor/sub")


def test_content_digest_and_fingerprint(tmp_path: Path) -> None:
    path = _write(tmp_path / "a.py", "x = 1\n")
    assert code_paths.content_digest(path) == hashlib.sha256(b"x = 1\n").hexdigest()
    one = code_paths.SourceFile(path, "a.py", code_paths.FileStamp(1, 2, 3, 7))
    two = code_paths.SourceFile(path, "b.py", code_paths.FileStamp(4, 5, 6, 8))
    assert code_paths.fingerprint([one, two]) == code_paths.fingerprint([two, one])
    moved = code_paths.SourceFile(path, "a.py", code_paths.FileStamp(1, 2, 4, 7))
    assert code_paths.fingerprint([one, two]) != code_paths.fingerprint([moved, two])
    rewritten = code_paths.SourceFile(path, "a.py", code_paths.FileStamp(1, 2, 3, 9))
    assert code_paths.fingerprint([one, two]) != code_paths.fingerprint([rewritten, two])


def test_rel_posix_inside_and_outside_repo(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    assert code_paths.rel_posix(repo / "frontend" / "lib" / "api.ts", repo) == "frontend/lib/api.ts"
    outside = tmp_path / "elsewhere" / "x.ts"
    assert code_paths.rel_posix(outside, repo) == outside.as_posix()


EXPECTED_LIMITATIONS = {
    "library_capture_stale",
    "routes_capture_stale",
    "unmounted_router",
    "unresolved_include",
    "unresolved_include_prefix",
    "unresolved_dependencies",
    "unresolved_route_path",
    "unresolved_dependency",
    "shared_dependency_id",
    "opaque_router_call",
    "opaque_router_change",
    "asgi_mount",
    "unread_caller",
    "unread_client",
    "router_include_cycle",
    "unsupported_route_registration",
    "conditional_router_mount",
    "deferred_router_mount",
    "deferred_route_registration",
    "unresolved_route_router",
    "unresolved_route_prefix",
    "unresolved_mount_path",
    "mount_shadows_route",
    "unresolved_route_methods",
    "unresolved_http_method",
    "url_variants_truncated",
    "unresolved_prop_value",
    "unimported_router_change",
    "unread_router_change",
    "unsupported_router_argument",
    "custom_router_class",
    "unresolved_redirect_slashes",
    "opaque_decorator",
    "recursive_router_call",
    "router_call_limit",
    "conditional_import",
    "unresolved_lazy_modules",
    "submodule_missing",
    "history_too_long",
    "history_timeout",
    "history_unreadable",
    "unparsable_code_file",
    "oversized_code_file",
    "undecodable_code_file",
    "untracked_code_file",
    "frontend_definitions_unavailable",
    "frontend_pages_unavailable",
    "next_app_unread",
    "frontend_provisioning",
    "not_configured",
    "files_not_read",
    "string_search_unread",
    "unscanned_import",
    "unplaced_hole_call",
}
EXPECTED_DIAGNOSTICS = {
    "read_failed",
    "decode_failed",
    "parse_failed",
    "list_failed",
    "stat_failed",
    "analysis_failed",
    "unresolved_app",
    "typescript_syntax_error",
    "frontend_unavailable",
    "frontend_client_module_missing",
    "unparsed_frontend_callsite",
    "unresolved_frontend_path",
    "routes_capture_absent",
    "docs_scope_empty",
}
REMOVED_KINDS = {"duplicate_router_mount", "ambiguous_router_binding", "unresolved_guarded_mount", "invalid_annotation"}


def test_problem_registries_hold_exactly_the_documented_kinds() -> None:
    assert set(problems.LIMITATION_KINDS) == EXPECTED_LIMITATIONS
    assert set(problems.DIAGNOSTIC_KINDS) == EXPECTED_DIAGNOSTICS
    assert not (set(problems.LIMITATION_KINDS) | set(problems.DIAGNOSTIC_KINDS)) & REMOVED_KINDS
    assert not set(problems.LIMITATION_KINDS) & set(problems.DIAGNOSTIC_KINDS)
    for kind, (category, description) in problems.DIAGNOSTIC_KINDS.items():
        assert category in ("content_lost", "resolver"), kind
        assert description, kind
    assert all(problems.LIMITATION_KINDS.values())


def test_backend_route_gap_kinds_are_the_keys_of_the_route_gap_effects() -> None:

    assert frozenset(queries.BACKEND_ROUTE_GAPS) == problems.BACKEND_ROUTE_GAP_KINDS
    assert queries.BACKEND_ROUTE_GAP_KINDS is problems.BACKEND_ROUTE_GAP_KINDS


def test_unregistered_kinds_are_rejected() -> None:
    with pytest.raises(ValueError, match="'made_up' is not registered"):
        problems.diagnostic("made_up", stage="s", step="read file", file="f", message="m")
    with pytest.raises(ValueError, match="'made_up' is not registered"):
        problems.limitation("made_up", stage="s", file="f", line=1, message="m")


def test_diagnostic_and_limitation_json_shapes() -> None:
    exc = PermissionError(13, "Permission denied")
    diag = problems.diagnostic("read_failed", stage="route_map", step="read file", file="frontend/lib/api.ts", exc=exc)
    assert diag.as_dict() == {
        "kind": "read_failed",
        "category": "content_lost",
        "stage": "route_map",
        "step": "read file",
        "file": "frontend/lib/api.ts",
        "line": None,
        "message": "frontend/lib/api.ts: could not read file (PermissionError: [Errno 13] Permission denied)",
        "exception": "PermissionError",
    }
    lim = problems.limitation(
        "opaque_router_call", stage="router_graph", file="backend/x.py", line=764, message="app escapes"
    )
    assert lim.as_dict() == {
        "kind": "opaque_router_call",
        "stage": "router_graph",
        "file": "backend/x.py",
        "line": 764,
        "message": "app escapes",
    }
    assert diag.is_diagnostic
    assert not lim.is_diagnostic
    assert problems.partition([lim, diag, lim]) == ([diag], [lim, lim])


def test_diagnostic_takes_line_from_exception_and_needs_a_message() -> None:
    exc = SyntaxError("bad", ("x.py", 7, 1, "x"))
    diag = problems.diagnostic("parse_failed", stage="s", step="parse file", file="x.py", exc=exc)
    assert diag.line == 7
    assert diag.exception == "SyntaxError"
    with pytest.raises(ValueError, match="needs a message or an exception"):
        problems.diagnostic("parse_failed", stage="s", step="parse file", file="x.py")


def test_syntax_error_on_old_interpreter_names_likely_cause() -> None:
    diag = problems.diagnostic(
        "parse_failed",
        stage="s",
        step="parse file",
        file="x.py",
        exc=SyntaxError("invalid syntax"),
        python_floor=(3, 99),
    )
    assert diag.likely_cause is not None
    assert "interpreter too old" in diag.likely_cause
    assert "3.99" in diag.likely_cause
    assert diag.as_diagnostic()["likely_cause"] == diag.likely_cause
    other = problems.diagnostic("read_failed", stage="s", step="read file", file="x.py", exc=OSError("boom"))
    assert other.likely_cause is None
    assert "likely_cause" not in other.as_dict()
    unconstrained = problems.diagnostic(
        "parse_failed", stage="s", step="parse file", file="x.py", exc=SyntaxError("invalid syntax")
    )
    assert unconstrained.likely_cause is None


def test_incomplete_banner_groups_by_step_and_category() -> None:
    def read(name: str) -> problems.Problem:
        return problems.diagnostic("read_failed", stage="s", step="read file", file=name, exc=OSError("x"))

    listed = problems.diagnostic("list_failed", stage="s", step="list directory", file="d", exc=OSError("x"))
    banner = problems.incomplete_banner([read("a"), listed, read("b")])
    assert banner == (
        "⚠ INCOMPLETE — 2 files could not be read, 1 directory could not be listed; counts may be undercounts."
    )
    resolver = problems.diagnostic(
        "unparsed_frontend_callsite", stage="routes", step="extract calls", file="f.ts", message="m"
    )
    assert problems.incomplete_banner([resolver]) == (
        "⚠ INCOMPLETE — 1 API client reference could not be read; results may be imprecise."
    )
    written = problems.diagnostic(
        "unresolved_frontend_path", stage="routes", step="read written url", file="f.ts", message="m"
    )
    other = problems.diagnostic(
        "unresolved_frontend_path", stage="routes", step="evaluate url", file="f.ts", message="m"
    )
    assert problems.incomplete_banner([written, other, written]) == (
        "⚠ INCOMPLETE — 2 frontend URLs read values written elsewhere, 1 frontend URL is not a path; "
        "results may be imprecise."
    )
    # JSON dicts work as well as Problem objects.
    assert problems.incomplete_banner([read("a").as_dict()]).startswith("⚠ INCOMPLETE — 1 file could not be read;")


# Steps whose diagnostics always carry a kind with its own banner phrase.
_KIND_PHRASED_STEPS = {
    "analyze frontend": "frontend_unavailable",
    "resolve client": "frontend_client_module_missing",
    "resolve app": "unresolved_app",
    "list docs": "docs_scope_empty",
    "evaluate url": "unresolved_frontend_path",
    "read written url": "unresolved_frontend_path",
    "read base_path": "unresolved_frontend_path",
    "read call": "unparsed_frontend_callsite",
    "read route capture": "routes_capture_absent",
}
_STEP_LITERAL = re.compile(r"""\bstep\s*(?:=|:)\s*["']([^"']+)["']""")


def test_every_emitted_diagnostic_step_has_a_banner_phrase() -> None:
    """A step without a phrase would read "1 failure at step 'x'" in the banner."""
    tool_dir = Path(problems.__file__).resolve().parent
    producers = [
        p
        for p in (*tool_dir.glob("*.py"), *(tool_dir / "ts").glob("*.cjs"))
        if not p.name.startswith(("test_", "conftest", "tool_fixtures", "analysis_runtime"))
    ]
    steps = {m for p in producers for m in _STEP_LITERAL.findall(p.read_text(encoding="utf-8"))}
    route_map = pytest.importorskip("stack_intel.route_map")

    steps |= {step for step, _ in route_map._UNRESOLVED_TEXT.values()}
    assert {"read file", "extract calls", "read tsconfig", "extract facts", "index symbols"} <= steps
    unphrased = sorted(s for s in steps if s not in problems._STEP_PHRASES and s not in _KIND_PHRASED_STEPS)
    assert unphrased == []
    assert all(kind in problems._KIND_PHRASES for kind in _KIND_PHRASED_STEPS.values())


def test_the_routes_reply_type_lists_every_reason_the_scan_gives() -> None:
    route_map = pytest.importorskip("stack_intel.route_map")
    listed = set(get_args(get_type_hints(result_types.RoutesUnresolvedJson)["reason"]))
    assert listed == set(route_map._UNRESOLVED_TEXT)
    helper = (Path(problems.__file__).resolve().parent / "ts" / "routes.cjs").read_text(encoding="utf-8")
    calls = re.findall(r"\baddUnresolved\(.*\);", helper)
    calls += re.findall(r"\blet reason = .*\n.*reason = .*;", helper)
    given = {reason for call in calls for reason in re.findall(r'"([a-z]+(?:_[a-z]+)+)"', call)}
    assert {"url_assigned", "base_path_missing", "client_subclassed"} <= given <= listed


def test_limitations_banner_lists_each_with_location() -> None:
    lim = problems.limitation("asgi_mount", stage="g", file="backend/main.py", line=12, message="StaticFiles")
    banner = problems.limitations_banner([lim, lim.as_dict()])
    lines = banner.splitlines()
    assert lines[0].startswith("ⓘ 2 analysis limitation(s)")
    assert lines[1] == "  • [asgi_mount] backend/main.py:12: StaticFiles"
    assert lines[2] == lines[1]


def test_a_limitation_of_no_file_has_no_location_prefix() -> None:
    lim = problems.limitation("routes_capture_stale", stage="g", file=None, line=None, message="no table: fix")
    banner = problems.limitations_banner([lim, lim.as_dict()])
    assert banner.splitlines()[1:] == ["  • [routes_capture_stale] no table: fix"] * 2


@pytest.mark.parametrize(
    ("running", "minimum", "expected"),
    [
        ((3, 14), (3, 14), True),
        ((3, 15), (3, 14), True),
        ((4, 0), (3, 14), True),
        ((3, 12), (3, 14), False),
        ((3, 13), (3, 14), False),
    ],
)
def test_runtime_is_compatible_uses_ge(running: tuple[int, int], minimum: tuple[int, int], expected: bool) -> None:
    assert problems.runtime_is_compatible(minimum, running) is expected


def test_min_python_version_parses_and_falls_back(tmp_path: Path) -> None:
    good = tmp_path / "good"
    good.write_text("# pinned\n3.14.3\n")
    assert problems.min_python_version(good) == (3, 14)
    assert problems.min_python_version(tmp_path / "missing") == problems._FALLBACK_MIN_PYTHON
    junk = tmp_path / "junk"
    junk.write_text("not-a-version\n")
    assert problems.min_python_version(junk) == problems._FALLBACK_MIN_PYTHON
    assert problems.min_python_version(None) == problems._FALLBACK_MIN_PYTHON


@pytest.mark.parametrize(
    "text",
    [
        "3.15\n",
        "3.15.2\n",
        "3.15t\n",
        "3.15+freethreaded\n",
        "cpython@3.15\n",
        "cpython-3.15\n",
        "python3.15\n",
        "\ufeff3.15\n",
        "# pinned\r\n3.15\r\n",
    ],
)
def test_every_python_version_form_uv_and_pyenv_write_sets_the_floor(tmp_path: Path, text: str) -> None:
    path = tmp_path / ".python-version"
    path.write_bytes(text.encode())
    assert problems.read_min_python(path, tmp_path) == ((3, 15), None)


def test_a_version_too_long_to_be_one_falls_back(tmp_path: Path) -> None:
    path = tmp_path / ".python-version"
    path.write_text("3." + "1" * 5000 + "\n", encoding="utf-8")
    assert problems.read_min_python(path, tmp_path) == (problems._FALLBACK_MIN_PYTHON, None)
    path.write_text("1" * 5000 + ".15\n", encoding="utf-8")
    assert problems.read_min_python(path, tmp_path) == (problems._FALLBACK_MIN_PYTHON, None)


@pytest.mark.os_dependent
@pytest.mark.skipif(os.name == "nt", reason="FIFOs are POSIX")
def test_an_unreadable_python_version_file_falls_back_and_says_why(tmp_path: Path) -> None:
    os.mkfifo(tmp_path / "pipe")
    (tmp_path / ".python-version").symlink_to("pipe")
    assert problems.read_min_python(tmp_path / ".python-version", tmp_path) == (
        problems._FALLBACK_MIN_PYTHON,
        "cannot read it (NotRegularFile: symlink target is a FIFO)",
    )
    assert problems.read_min_python(tmp_path / "missing", tmp_path) == (problems._FALLBACK_MIN_PYTHON, None)


@pytest.mark.parametrize(
    ("path", "key"),
    [
        ("/articles/{article_id}", "/articles/{}"),
        ("/articles/{id:int}/files", "/articles/{}/files"),
        ("/files/{file_path:path}", "/files/{}"),
        ("/search?q=1", "/search"),
        ("/a/", "/a/"),
        ("/", "/"),
    ],
)
def test_path_key(path: str, key: str) -> None:
    assert route_paths.path_key(path) == key


def test_split_segments_and_param_re() -> None:
    assert route_paths.split_segments("/a/{b}") == ["a", "{b}"]
    assert route_paths.split_segments("/a/?x=1") == ["a", ""]
    assert route_paths.split_segments("/") == [""]
    match = route_paths.PARAM_RE.fullmatch("{file_path:path}")
    assert match is not None
    assert match.groups() == ("file_path", "path")
    assert route_paths.PARAM_RE.fullmatch("{1bad}") is None


def test_backend_model_shapes_are_frozen_and_constructible() -> None:
    call = ast.parse("router.get('/x')").body[0]
    assert isinstance(call, ast.Expr)
    endpoint = backend_model.Located("pkg.mod", call.value, at=0)
    assert endpoint.line == 1
    layer = backend_model.DepLayer("router", "pkg.mod:router", ())
    route = backend_model.LiveRoute(
        method="GET",
        path="/x",
        kind="http",
        handler="get_x",
        handler_id="pkg.mod:get_x",
        file="pkg/mod.py",
        line=2,
        registered_file="pkg/mod.py",
        registered_line=1,
        chain=("pkg.main:app", "pkg.mod:router"),
        mount="static",
        layers=(layer,),
        order=0,
        endpoint=endpoint,
    )
    frozen: Any = route
    with pytest.raises(AttributeError):
        frozen.path = "/y"
    target = backend_model.DepTarget("pkg.deps:get_db", "pkg.deps", "get_db", "get_db", "function", "pkg/deps.py", 3)
    use = backend_model.DepUse(target, "get_db", "direct", "db", None, "Depends", "pkg/mod.py", 2)
    assert use.target.id == "pkg.deps:get_db"
    unknown = backend_model.Unknown("cycle", "PREFIX")
    edge = backend_model.IncludeEdge("a", "b", unknown, (), "pkg/main.py", 5, 3, "conditional")
    assert (edge.seq, edge.mount) == (3, "conditional")


def test_name_resolver_protocol_is_structural() -> None:
    class Fake:
        def resolve_name(self, module: str, name: str, at: int | None) -> list[backend_model.Target]:
            return [backend_model.External(f"{module}.{name}")]

        def resolve_expr(self, loc: backend_model.Located) -> list[backend_model.Target]:
            return [backend_model.Value(loc)]

        def string(self, loc: backend_model.Located) -> str | backend_model.Unknown:
            return backend_model.Unknown("depth", "x")

        def sequence(self, loc: backend_model.Located) -> tuple[backend_model.Located, ...] | backend_model.Unknown:
            return ()

    resolver: backend_model.NameResolver = Fake()
    assert resolver.resolve_name("fastapi", "Depends", None) == [backend_model.External("fastapi.Depends")]


def test_client_spec_request_shape() -> None:
    call = config.ClientSpec(
        kind="call", module="src/lib/api.ts", export="apiJson", url_arg=0, init_arg=1, default_method="GET"
    )
    assert call.as_request() == {
        "kind": "call",
        "module": "src/lib/api.ts",
        "export": "apiJson",
        "url_arg": 0,
        "init_arg": 1,
        "default_method": "GET",
    }
    instance = config.ClientSpec(kind="instance", module="src/lib/api.ts", export="api", base_path="/api")
    assert instance.as_request() == {
        "kind": "instance",
        "module": "src/lib/api.ts",
        "export": "api",
        "default_method": "GET",
        "base_path": "/api",
    }
    fetch = config.ClientSpec(kind="global", name="fetch", url_arg=0, init_arg=1, same_origin_only=True)
    assert fetch.as_request() == {
        "kind": "global",
        "name": "fetch",
        "url_arg": 0,
        "init_arg": 1,
        "default_method": "GET",
        "same_origin_only": True,
    }


def test_error_fields_cover_every_error_code() -> None:
    assert set(result_types.ERROR_FIELDS) == {
        "invalid_argument",
        "invalid_root",
        "runtime_incompatible",
        "analysis_failed",
        "frontend_unavailable",
        "internal_error",
        "not_configured",
        "not_analysed",
    }
    assert result_types.ERROR_FIELDS["not_configured"] == ("tables", "config", "fix")


def test_backend_pins_reads_both_packages(tmp_path: Path) -> None:
    lock = tmp_path / "uv.lock"
    lock.write_text(
        'version = 1\n[[package]]\nname = "fastapi"\nversion = "0.162.0"\n'
        '[[package]]\nname = "starlette"\nversion = "1.10.0"\n',
        encoding="utf-8",
    )
    assert toolchain_pins.backend_pins(lock) == {"fastapi": "0.162.0", "starlette": "1.10.0"}


def test_a_package_locked_at_two_versions_is_refused(tmp_path: Path) -> None:
    lock = tmp_path / "uv.lock"
    lock.write_text(
        'version = 1\n[[package]]\nname = "fastapi"\nversion = "0.162.0"\n'
        '[[package]]\nname = "fastapi"\nversion = "0.136.3"\n',
        encoding="utf-8",
    )
    with pytest.raises(toolchain_pins.PinError, match="several versions"):
        toolchain_pins.locked_versions(lock, ("fastapi",))


def test_backend_pins_reports_missing_and_unreadable(tmp_path: Path) -> None:
    lock = tmp_path / "uv.lock"
    lock.write_text('version = 1\n[[package]]\nname = "fastapi"\nversion = "0.1.0"\n', encoding="utf-8")
    with pytest.raises(toolchain_pins.PinError, match="package 'starlette' not found"):
        toolchain_pins.backend_pins(lock)
    with pytest.raises(toolchain_pins.PinError, match="could not read lockfile"):
        toolchain_pins.backend_pins(tmp_path / "missing.lock")


def test_a_lock_nested_past_the_parser_is_a_pin_error(tmp_path: Path) -> None:
    lock = tmp_path / "uv.lock"
    lock.write_text("version = 1\nx = " + "[" * 1000 + "]" * 1000 + "\n", encoding="utf-8")
    with pytest.raises(toolchain_pins.PinError, match="nested too deeply to parse"):
        toolchain_pins.backend_pins(lock)


def test_lock_packages_holds_every_entry_by_normalized_name() -> None:
    lock = (
        b'version = 1\n[[package]]\nname = "Typing_Extensions"\nversion = "4.0"\n'
        b'[[package]]\nname = "fastapi"\nversion = "0.162.0"\n'
        b'[[package]]\nname = "fastapi"\nversion = "0.136.3"\n'
    )
    found = toolchain_pins.lock_packages(lock, "uv.lock")
    assert sorted(found) == ["fastapi", "typing-extensions"]
    assert [entry["version"] for entry in found["fastapi"]] == ["0.162.0", "0.136.3"]
    assert found["typing-extensions"][0]["name"] == "Typing_Extensions"


@pytest.mark.parametrize(
    ("data", "reason"),
    [
        (b"[[package]\n", "TOMLDecodeError"),
        (b"\xff", "UnicodeDecodeError"),
        (b"version = 1\n", "it has no [[package]] list"),
        (b'version = 1\npackage = "x"\n', "it has no [[package]] list"),
        (b'[[package]]\nversion = "1"\n', "a [[package]] has no name"),
    ],
)
def test_lock_packages_refuses_what_is_not_a_lock(data: bytes, reason: str) -> None:
    with pytest.raises(toolchain_pins.PinError, match=re.escape(f"backend/uv.lock cannot be read as a lock ({reason}")):
        toolchain_pins.lock_packages(data, "backend/uv.lock")


def test_helper_typescript_version(tmp_path: Path) -> None:
    lock = tmp_path / "package-lock.json"
    lock.write_text(json.dumps({"packages": {"node_modules/typescript": {"version": "7.1.2"}}}), encoding="utf-8")
    assert toolchain_pins.helper_typescript_version(lock) == "7.1.2"
    lock.write_text(json.dumps({"packages": {}}), encoding="utf-8")
    assert toolchain_pins.helper_typescript_version(lock) is None
    assert toolchain_pins.helper_typescript_version(tmp_path / "missing.json") is None


def test_the_packaged_helper_lock_pins_typescript_7_1() -> None:
    assert toolchain_pins.helper_typescript_version() == "7.1.2"


def test_dot_directories_are_walked_when_git_names_their_files(tmp_path: Path) -> None:
    visible = [".github/scripts/a.py", "pkg/.hidden/b.py", "c.py"]
    skipped = [".venv/d.py", ".tox/e.py", ".nox/f.py", ".yarn/sdks/g.py"]
    for rel in (*visible, *skipped):
        _write(tmp_path / rel)
    found: list[problems.Problem] = []
    files = code_paths.iter_source_files(
        tmp_path, code_paths.PY_SUFFIXES, tmp_path, found, visible=frozenset([*visible, *skipped])
    )
    assert [f.rel for f in files] == [".github/scripts/a.py", "c.py", "pkg/.hidden/b.py"]
    assert found == []
