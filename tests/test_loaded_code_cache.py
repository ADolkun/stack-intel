"""The recorder's bytecode cache: checked hash-based pycs that can only run the bytes the recorder just read."""

from __future__ import annotations

import hashlib
import importlib.machinery
import importlib.util
import json
import marshal
import os
import shutil
import stat
import subprocess
import sys
from pathlib import Path
from types import CodeType
from typing import Any

import pytest

from stack_intel import loaded_code

HASH_CHECKED = 0b11


@pytest.fixture(autouse=True)
def default_pycache(monkeypatch: pytest.MonkeyPatch) -> None:
    """A PYTHONPYCACHEPREFIX would put every pyc elsewhere and make the tests that look beside the source vacuous."""
    monkeypatch.setattr(sys, "pycache_prefix", None)


def child_env(**extra: str) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if k not in {"PYTHONPYCACHEPREFIX", "PYTHONDONTWRITEBYTECODE"}}
    env.pop("PYTHONOPTIMIZE", None)
    return {**env, **extra}


def module(tmp_path: Path, text: str = "VALUE = 1\n\n\ndef f():\n    return VALUE\n") -> Path:
    path = tmp_path / "mod.py"
    tmp_path.mkdir(exist_ok=True)
    path.write_bytes(text.encode())
    return path


def pyc_of(path: Path) -> Path:
    return Path(importlib.util.cache_from_source(str(path)))


def refuse(*args: object, **kwargs: object) -> None:
    raise AssertionError("compiled")


def run_code(code: CodeType | None) -> dict[str, object]:
    assert code is not None
    namespace: dict[str, object] = {}
    exec(code, namespace)  # noqa: S102 -- runs the code object under test
    return namespace


def record(path: Path) -> tuple[CodeType, str | None]:
    loader = loaded_code._RecordingLoader("mod", str(path))
    return loader.get_code("mod"), loader._compiled_digest


def flags_and_hash(pyc: Path) -> tuple[bytes, int, bytes]:
    raw = pyc.read_bytes()
    return raw[:4], int.from_bytes(raw[4:8], "little"), raw[8:16]


def rewrite_same_length(path: Path, old: bytes, new: bytes) -> None:
    assert len(old) == len(new)
    stat = path.stat()
    path.write_bytes(path.read_bytes().replace(old, new))
    os.utime(path, ns=(stat.st_atime_ns, stat.st_mtime_ns))
    assert path.stat().st_size == stat.st_size
    assert path.stat().st_mtime_ns == stat.st_mtime_ns


def test_the_first_load_writes_a_checked_hash_pyc(tmp_path: Path) -> None:
    path = module(tmp_path)
    code, digest = record(path)
    assert run_code(code)["VALUE"] == 1
    magic, flags, source_hash = flags_and_hash(pyc_of(path))
    assert (magic, flags) == (importlib.util.MAGIC_NUMBER, HASH_CHECKED)
    assert source_hash == importlib.util.source_hash(path.read_bytes())
    assert digest == hashlib.sha256(path.read_bytes()).hexdigest()


def test_a_second_load_in_a_fresh_process_compiles_nothing(tmp_path: Path) -> None:
    path = module(tmp_path)
    record(path)
    probe = """
import builtins, importlib.machinery, sys
from stack_intel import loaded_code

def refuse(*args, **kwargs):
    raise AssertionError("compiled")

builtins.compile = refuse
importlib.machinery.SourceFileLoader.source_to_code = refuse
loader = loaded_code._RecordingLoader("mod", sys.argv[1])
namespace = {}
exec(loader.get_code("mod"), namespace)
print(namespace["VALUE"], loader._compiled_digest)
"""
    proc = subprocess.run(
        [sys.executable, "-c", probe, str(path)],
        capture_output=True,
        text=True,
        timeout=60,
        env=child_env(),
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout.split() == ["1", hashlib.sha256(path.read_bytes()).hexdigest()]


def test_a_same_length_rewrite_with_the_old_mtime_runs_the_new_bytes(tmp_path: Path) -> None:
    """The default loader's timestamp pyc cannot tell: it checks mtime and size."""
    path = module(tmp_path)
    default = importlib.machinery.SourceFileLoader("mod", str(path))
    assert run_code(default.get_code("mod"))["VALUE"] == 1
    rewrite_same_length(path, b"VALUE = 1", b"VALUE = 2")
    assert run_code(importlib.machinery.SourceFileLoader("mod", str(path)).get_code("mod"))["VALUE"] == 1, (
        "the premise: the default loader runs the old code"
    )

    code, digest = record(path)
    assert run_code(code)["VALUE"] == 2
    assert digest == hashlib.sha256(path.read_bytes()).hexdigest()
    assert flags_and_hash(pyc_of(path))[1:] == (HASH_CHECKED, importlib.util.source_hash(path.read_bytes()))

    rewrite_same_length(path, b"VALUE = 2", b"VALUE = 3")
    code, digest = record(path)
    assert run_code(code)["VALUE"] == 3
    assert digest == hashlib.sha256(path.read_bytes()).hexdigest()


def test_a_timestamp_pyc_is_replaced_by_a_checked_hash_pyc(tmp_path: Path) -> None:
    path = module(tmp_path)
    importlib.machinery.SourceFileLoader("mod", str(path)).get_code("mod")
    assert flags_and_hash(pyc_of(path))[1] == 0
    record(path)
    assert flags_and_hash(pyc_of(path))[1] == HASH_CHECKED


def test_the_default_loader_checks_the_hash_of_our_pyc(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = module(tmp_path)
    record(path)

    with monkeypatch.context() as patch:
        patch.setattr(importlib.machinery.SourceFileLoader, "source_to_code", refuse)
        default = importlib.machinery.SourceFileLoader("mod", str(path))
        assert run_code(default.get_code("mod"))["VALUE"] == 1, "a matching hash is used"

    rewrite_same_length(path, b"VALUE = 1", b"VALUE = 2")
    default = importlib.machinery.SourceFileLoader("mod", str(path))
    assert run_code(default.get_code("mod"))["VALUE"] == 2, "a hash that does not match is not run"
    assert flags_and_hash(pyc_of(path))[1:] == (HASH_CHECKED, importlib.util.source_hash(path.read_bytes()))


def test_a_moved_package_gets_the_new_path_in_every_code_object(tmp_path: Path) -> None:
    path = module(tmp_path / "a")
    record(path)
    moved = tmp_path / "b"
    shutil.copytree(path.parent, moved)
    code, _ = record(moved / "mod.py")
    function = next(c for c in code.co_consts if isinstance(c, CodeType))
    assert (code.co_filename, function.co_filename) == (str(moved / "mod.py"),) * 2


def valid_pyc_with(source: bytes, body: bytes) -> bytes:
    return loaded_code._pyc_header(source) + body


@pytest.mark.parametrize("damage", ["empty", "garbage", "truncated", "not code", "short header", "wrong magic"])
def test_a_pyc_that_cannot_be_trusted_is_compiled_over(tmp_path: Path, damage: str) -> None:
    path = module(tmp_path)
    source = path.read_bytes()
    record(path)
    good = pyc_of(path).read_bytes()
    bad = {
        "empty": valid_pyc_with(source, b""),
        "garbage": valid_pyc_with(source, b"\x00\xffnot marshal data"),
        "truncated": good[: len(good) - 20],
        "not code": valid_pyc_with(source, marshal.dumps({"VALUE": 5})),
        "short header": good[:10],
        "wrong magic": b"\x00\x00\x00\x00" + good[4:],
    }[damage]
    pyc_of(path).write_bytes(bad)
    assert loaded_code.load_cached_code(str(pyc_of(path)), source, str(path)) is None

    code, digest = record(path)
    assert run_code(code)["VALUE"] == 1
    assert digest == hashlib.sha256(source).hexdigest()
    assert pyc_of(path).read_bytes() == good


def test_a_pyc_for_other_flags_is_not_used(tmp_path: Path) -> None:
    path = module(tmp_path)
    record(path)
    pyc = pyc_of(path)
    raw = pyc.read_bytes()
    pyc.write_bytes(raw[:4] + (0b01).to_bytes(4, "little") + raw[8:])
    assert loaded_code.load_cached_code(str(pyc), path.read_bytes(), str(path)) is None


def test_a_missing_pyc_reads_as_none(tmp_path: Path) -> None:
    assert loaded_code.load_cached_code(str(tmp_path / "nothing.pyc"), b"", "x.py") is None


def test_nothing_is_written_when_the_pycache_cannot_be_made(tmp_path: Path) -> None:
    path = module(tmp_path)
    (tmp_path / "__pycache__").write_text("a file where the directory goes")
    code, digest = record(path)
    assert run_code(code)["VALUE"] == 1
    assert digest == hashlib.sha256(path.read_bytes()).hexdigest()
    assert sorted(p.name for p in tmp_path.iterdir()) == ["__pycache__", "mod.py"]
    assert (tmp_path / "__pycache__").is_file()


@pytest.mark.skipif(os.name == "nt" or os.geteuid() == 0, reason="needs a directory the user cannot write")
def test_nothing_is_written_to_a_read_only_pycache(tmp_path: Path) -> None:
    path = module(tmp_path)
    cache = tmp_path / "__pycache__"
    cache.mkdir()
    cache.chmod(0o500)
    try:
        code, _ = record(path)
        assert run_code(code)["VALUE"] == 1
        assert list(cache.iterdir()) == []
    finally:
        cache.chmod(0o700)


def test_nothing_is_written_with_dont_write_bytecode(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sys, "dont_write_bytecode", True)
    path = module(tmp_path)
    code, digest = record(path)
    assert run_code(code)["VALUE"] == 1
    assert digest == hashlib.sha256(path.read_bytes()).hexdigest()
    assert not (tmp_path / "__pycache__").exists()


def test_an_existing_pyc_is_still_read_with_dont_write_bytecode(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = module(tmp_path)
    record(path)
    monkeypatch.setattr(sys, "dont_write_bytecode", True)
    monkeypatch.setattr(importlib.machinery.SourceFileLoader, "source_to_code", refuse)
    assert run_code(record(path)[0])["VALUE"] == 1


def test_a_syntax_error_writes_nothing_and_records_nothing(tmp_path: Path) -> None:
    path = module(tmp_path, "def (\n")
    loader = loaded_code._RecordingLoader("mod", str(path))
    with pytest.raises(SyntaxError):
        loader.get_code("mod")
    assert loader._compiled_digest is None
    assert not pyc_of(path).exists()


def test_the_write_leaves_no_temporary_file(tmp_path: Path) -> None:
    path = module(tmp_path)
    record(path)
    assert [p.name for p in pyc_of(path).parent.iterdir()] == [pyc_of(path).name]


def test_the_pyc_has_the_permissions_the_default_loader_gives_it(tmp_path: Path) -> None:
    if os.name == "nt":
        pytest.skip("POSIX modes")
    for mode, expected in ((0o600, 0o600), (0o644, 0o644), (0o444, 0o644), (0o755, 0o644)):
        ours, theirs = module(tmp_path / f"ours{mode}"), module(tmp_path / f"theirs{mode}")
        ours.chmod(mode)
        theirs.chmod(mode)
        record(ours)
        importlib.machinery.SourceFileLoader("mod", str(theirs)).get_code("mod")
        written, default = (stat.S_IMODE(pyc_of(p).stat().st_mode) for p in (ours, theirs))
        assert written == default, oct(mode)
        assert written & 0o600 == expected & 0o600, oct(mode)


def test_an_interrupt_while_writing_leaves_no_temporary_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = module(tmp_path)

    def interrupt(*args: object) -> bytes:
        raise KeyboardInterrupt

    monkeypatch.setattr(loaded_code.marshal, "dumps", interrupt)
    with pytest.raises(KeyboardInterrupt):
        record(path)
    assert list(pyc_of(path).parent.iterdir()) == []


def test_a_failed_replace_leaves_no_temporary_file_and_the_import_works(tmp_path: Path) -> None:
    path = module(tmp_path)
    blocker = pyc_of(path)
    (blocker / "inside").mkdir(parents=True)
    code, digest = record(path)
    assert run_code(code)["VALUE"] == 1
    assert digest == hashlib.sha256(path.read_bytes()).hexdigest()
    assert [p.name for p in blocker.parent.iterdir()] == [blocker.name]


def test_an_interpreter_without_a_cache_tag_compiles_and_writes_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def no_tag(*args: object, **kwargs: object) -> str:
        raise NotImplementedError

    monkeypatch.setattr(importlib.util, "cache_from_source", no_tag)
    path = module(tmp_path)
    code, digest = record(path)
    assert run_code(code)["VALUE"] == 1
    assert digest == hashlib.sha256(path.read_bytes()).hexdigest()
    assert [p.name for p in tmp_path.iterdir()] == ["mod.py"]


_LOAD_PROBE = """
import sys
from stack_intel import loaded_code

loader = loaded_code._RecordingLoader("mod", sys.argv[1])
try:
    exec(loader.get_code("mod"), {})
    print("ran")
except AssertionError:
    print("assert")
"""


def load_in_child(path: Path, *flags: str, **env: str) -> str:
    proc = subprocess.run(
        [sys.executable, *flags, "-c", _LOAD_PROBE, str(path)],
        capture_output=True,
        text=True,
        timeout=60,
        env=child_env(**env),
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    return proc.stdout.strip()


def test_optimized_runs_write_and_read_their_own_pycs(tmp_path: Path) -> None:
    path = module(tmp_path, "assert False\n")
    assert load_in_child(path) == "assert"
    assert load_in_child(path, "-O") == "ran"
    assert load_in_child(path, "-OO") == "ran"
    names = sorted(p.name for p in pyc_of(path).parent.iterdir())
    expected = sorted(Path(importlib.util.cache_from_source(str(path), optimization=o)).name for o in ("", 1, 2))
    assert names == expected
    for flags, outcome in (((), "assert"), (("-O",), "ran"), (("-OO",), "ran")):
        assert load_in_child(path, *flags) == outcome


def test_a_pycache_prefix_holds_the_pyc_and_nothing_goes_beside_the_source(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = module(tmp_path / "src")
    prefix = tmp_path / "prefix"
    assert load_in_child(path, PYTHONPYCACHEPREFIX=str(prefix)) == "ran"
    monkeypatch.setattr(sys, "pycache_prefix", str(prefix))
    pyc = pyc_of(path)
    assert pyc.is_relative_to(prefix)
    assert flags_and_hash(pyc)[1] == HASH_CHECKED
    assert not (path.parent / "__pycache__").exists()
    pyc.write_bytes(pyc.read_bytes()[:20])
    assert load_in_child(path, PYTHONPYCACHEPREFIX=str(prefix)) == "ran"
    assert flags_and_hash(pyc)[1] == HASH_CHECKED
    assert len(pyc.read_bytes()) > 20


@pytest.mark.os_dependent
@pytest.mark.skipif(os.name == "nt", reason="needs symlinks")
def test_a_symlinked_package_gets_the_path_it_is_imported_by(tmp_path: Path) -> None:
    real = module(tmp_path / "real").parent
    link = tmp_path / "link"
    link.symlink_to(real, target_is_directory=True)
    record(real / "mod.py")
    code, _ = record(link / "mod.py")
    function = next(c for c in code.co_consts if isinstance(c, CodeType))
    assert (code.co_filename, function.co_filename) == (str(link / "mod.py"),) * 2


_PROLOGUE = """
import builtins, importlib.machinery, json, os, sys, hashlib
from pathlib import Path

site = Path(sys.argv[1])
sys.path.insert(0, str(site))
import stack_intel
from stack_intel import loaded_code

assert loaded_code.PACKAGE_DIR == (site / "stack_intel").resolve(), loaded_code.PACKAGE_DIR
if sys.argv[2] == "no-compile":
    real_compile = builtins.compile
    real_source_to_code = importlib.machinery.SourceFileLoader.source_to_code

    def guarded(real, filename, *args, **kwargs):
        if str(filename).startswith(str(site)):
            raise AssertionError("compiled " + str(filename))
        return real(*args, **kwargs)

    builtins.compile = lambda source, filename, *a, **k: guarded(real_compile, filename, source, filename, *a, **k)
    importlib.machinery.SourceFileLoader.source_to_code = (
        lambda self, data, path, **k: guarded(real_source_to_code, path, self, data, path, **k)
    )
import stack_intel.doc_check
import stack_intel.analysis_runtime as analysis_runtime

package = loaded_code.PACKAGE_DIR
"""

_PACKAGE_PROBE = (
    _PROLOGUE
    + """
loaded = sorted(
    str(Path(m.__file__).resolve()) for m in list(sys.modules.values())
    if getattr(m, "__file__", None) and Path(m.__file__).resolve().is_relative_to(package)
)
print(json.dumps({
    "loaded": loaded,
    "imported": {str(p): d for p, d in loaded_code.IMPORTED.items()},
    "doc": stack_intel.doc_check.__doc__[:12],
}))
"""
)

_WATCH_PROBE = (
    _PROLOGUE
    + """
watch = analysis_runtime.CodeWatch(
    analysis_runtime.watched_files(package), loaded_at_ns=loaded_code.LOADED_AT_NS, imported=loaded_code.IMPORTED
)
before = watch.state()
target = package / "doc_check.py"
stat = target.stat()
target.write_bytes(target.read_bytes().replace(b"``stack-intel doc-check``", b"'`stack-intel doc-check``", 1))
os.utime(target, ns=(stat.st_atime_ns, stat.st_mtime_ns))
assert target.stat().st_size == stat.st_size and target.stat().st_mtime_ns == stat.st_mtime_ns
after = watch.state()
print(json.dumps({
    "before": [before.stale, [p.name for p in before.changed], [p.name for p in before.unconfirmed]],
    "after": [after.stale, [p.name for p in after.changed], [p.name for p in after.unconfirmed]],
}))
"""
)


@pytest.fixture
def site(tmp_path: Path) -> Path:
    target = tmp_path / "site"
    shutil.copytree(loaded_code.PACKAGE_DIR, target / "stack_intel", ignore=shutil.ignore_patterns("__pycache__"))
    return target


def run_probe(script: str, site: Path, mode: str) -> dict[str, Any]:
    proc = subprocess.run(
        [sys.executable, "-c", script, str(site), mode],
        capture_output=True,
        text=True,
        cwd=str(site.parent),
        timeout=180,
        env=child_env(),
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    return json.loads(proc.stdout.strip().splitlines()[-1])


def package_modules(out: dict[str, Any]) -> list[Path]:
    """Every module the recorder compiled: all but the two that run before it exists."""
    return [Path(f) for f in out["loaded"] if Path(f).name not in {"__init__.py", "loaded_code.py"}]


def test_a_second_import_of_the_package_runs_from_checked_hash_pycs(site: Path) -> None:
    first = run_probe(_PACKAGE_PROBE, site, "compile")
    modules = package_modules(first)
    assert len(modules) > 10
    for source in modules:
        magic, flags, source_hash = flags_and_hash(pyc_of(source))
        assert (magic, flags) == (importlib.util.MAGIC_NUMBER, HASH_CHECKED), source.name
        assert source_hash == importlib.util.source_hash(source.read_bytes()), source.name

    second = run_probe(_PACKAGE_PROBE, site, "no-compile")
    assert second["loaded"] == first["loaded"]
    for out in (first, second):
        assert out["imported"] == {f: hashlib.sha256(Path(f).read_bytes()).hexdigest() for f in out["loaded"]}


def test_the_code_watch_sees_an_edit_after_a_cached_load(site: Path) -> None:
    run_probe(_PACKAGE_PROBE, site, "compile")
    out = run_probe(_WATCH_PROBE, site, "no-compile")
    assert out["before"] == [False, [], []]
    assert out["after"] == [True, ["doc_check.py"], []]

    third = run_probe(_PACKAGE_PROBE, site, "compile")
    assert third["doc"] == "'`stack-inte"
    assert third["imported"] == {f: hashlib.sha256(Path(f).read_bytes()).hexdigest() for f in third["loaded"]}
