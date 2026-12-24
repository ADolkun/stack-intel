"""A pull request runs only the ``os_dependent`` tests on macOS, so a test that visibly reaches into the system
must carry the marker. The check follows a test's names through its module and the helper modules beside it."""

from __future__ import annotations

import ast
from pathlib import Path
from typing import TYPE_CHECKING

import pytest

if TYPE_CHECKING:
    from collections.abc import Iterator

TESTS = Path(__file__).resolve().parent
MARKER = "os_dependent"

# Every use of anything imported from these. The last ones are helpers beside the tests that start and watch processes.
_MODULES = frozenset({"signal", "fcntl", "stack_intel.process_group", "processes", "oracle_group"})
# The helpers beside the tests that reach into the system without that making their callers depend on it.
_EXEMPT = {
    "command_layouts": "links only in the layouts that ask for one, and the tests that pick those link themselves",
    "fake_lsp": "the stand-in server: the tests that drive its signals use signals themselves",
    "fake_npm": "links the stand-in runtime into its own folder, the same on every system",
    "fastapi_fixtures": "a lock that shares one oracle run between workers",
    "polyglot_fixtures": "writes its layouts with command_layouts",
}
_ATTRIBUTES = frozenset(
    {
        "os.kill",
        "os.killpg",
        "os.fork",
        "os.setsid",
        "os.getpgid",
        "os.symlink",
        "os.link",
        "os.path.realpath",
        "os.uname",
        "sys.platform",
        "platform.system",
        "platform.mac_ver",
        "subprocess.Popen",
    }
)
_METHODS = frozenset({"symlink_to", "hardlink_to"})
_KEYWORDS = frozenset({"start_new_session", "process_group", "preexec_fn"})

# What reaches into the system and still runs on macOS only on ``main``, where the whole suite does.
_MAIN_ONLY = {
    "test_app_routes_capture.py::<module>": "the shared capture interpreter holds one linked package; the tests "
    "about links are marked",
    **dict.fromkeys(
        (
            "test_fact_cache_equality.py::test_a_server_answers_symbol_resolve_and_doc_refs_as_an_uncached_process",
            "test_fact_cache_equality.py::test_a_server_gives_odd_files_the_uncached_report_too",
            "test_fact_cache_equality.py::test_odd_files_give_the_uncached_report_cold_warm_and_after_a_change",
        ),
        "cached against uncached over a tree with links among other odd files; together they take longer than the "
        "rest of the marked tests",
    ),
}
_Def = ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef | ast.Assign | ast.AnnAssign


def _imports(tree: ast.Module) -> dict[str, str]:
    """Each name an import binds, anywhere in the module, with what it stands for."""
    bound: dict[str, str] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                top = alias.name.partition(".")[0]
                bound[alias.asname or top] = alias.name if alias.asname else top
        elif isinstance(node, ast.ImportFrom) and node.module:
            for alias in node.names:
                bound[alias.asname or alias.name] = f"{node.module}.{alias.name}"
    return bound


def _dotted(node: ast.expr, bound: dict[str, str]) -> str:
    if isinstance(node, ast.Name):
        return bound.get(node.id, node.id)
    if isinstance(node, ast.Attribute):
        return f"{_dotted(node.value, bound)}.{node.attr}"
    return ""


def _is_use(node: ast.AST, bound: dict[str, str]) -> bool:
    if isinstance(node, ast.keyword):
        return node.arg in _KEYWORDS
    if not isinstance(node, (ast.Name, ast.Attribute)) or not isinstance(node.ctx, ast.Load):
        return False
    if isinstance(node, ast.Attribute) and node.attr in _METHODS:
        return True
    name = _dotted(node, bound)
    imported = not isinstance(node, ast.Name) or node.id in bound
    return name in _ATTRIBUTES or (imported and any(name.startswith(f"{m}.") for m in _MODULES))


def _resolves(node: ast.AST) -> bool:
    """A test's own call of ``.resolve()``: a temporary path resolves to another one on macOS. In a helper it removes
    that difference for its callers, and where the test file is never differs."""
    return (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "resolve"
        and not node.args
        and "__file__" not in ast.unparse(node.func.value)
    )


def _names(node: ast.AST) -> set[str]:
    """What ``node`` refers to by a bare name, the fixtures it asks for by parameter included."""
    used = {child.id for child in ast.walk(node) if isinstance(child, ast.Name) and isinstance(child.ctx, ast.Load)}
    used |= {child.arg for child in ast.walk(node) if isinstance(child, ast.arg)}
    return used


def _bound_by(node: ast.stmt) -> list[str]:
    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
        return [node.name]
    targets = node.targets if isinstance(node, ast.Assign) else [node.target] if isinstance(node, ast.AnnAssign) else []
    return [target.id for target in targets if isinstance(target, ast.Name)]


def _dependent(tree: ast.Module) -> set[str]:
    """The module's top-level names that reach into the system, directly or through one another."""
    bound = _imports(tree)
    definitions = {name: node for node in tree.body if isinstance(node, _Def) for name in _bound_by(node)}
    found = {name for name, node in definitions.items() if any(_is_use(n, bound) for n in ast.walk(node))}
    references = {name: _names(node) for name, node in definitions.items()}
    while grown := {name for name, used in references.items() if name not in found and used & found}:
        found |= grown
    return found


def _marked(decorators: list[ast.expr]) -> bool:
    return any(ast.unparse(decorator) == f"pytest.mark.{MARKER}" for decorator in decorators)


def _module_marked(tree: ast.Module) -> bool:
    values = [node.value for node in tree.body if isinstance(node, ast.Assign) and "pytestmark" in _bound_by(node)]
    return any(f"pytest.mark.{MARKER}" in ast.unparse(value) for value in values)


def _autouse(node: ast.stmt) -> bool:
    return isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and any(
        "autouse=True" in ast.unparse(decorator) for decorator in node.decorator_list
    )


def _tests(tree: ast.Module) -> Iterator[tuple[str, ast.FunctionDef | ast.AsyncFunctionDef, bool]]:
    """Each test with the top-level name it lives under, and whether it or its class is marked."""
    for node in tree.body:
        members = node.body if isinstance(node, ast.ClassDef) and node.name.startswith("Test") else [node]
        for member in members:
            if isinstance(member, (ast.FunctionDef, ast.AsyncFunctionDef)) and member.name.startswith("test_"):
                marked = _marked(member.decorator_list)
                if isinstance(node, ast.ClassDef):
                    marked = marked or _marked(node.decorator_list)
                yield node.name if isinstance(node, ast.ClassDef) else member.name, member, marked


def unmarked(source: str) -> list[str]:
    """The tests of ``source`` that reach into the system without the marker; ``<module>`` for code that runs
    for every test of the module."""
    tree = ast.parse(source)
    if _module_marked(tree):
        return []
    bound = _imports(tree)
    dependent = _dependent(tree)
    everywhere = any(
        any(_is_use(n, bound) for n in ast.walk(node)) for node in tree.body if not isinstance(node, _Def)
    ) or any(_autouse(node) and set(_bound_by(node)) & dependent for node in tree.body)
    missing = ["<module>"] if everywhere else []
    for owner, test, marked in _tests(tree):
        direct = any(_is_use(n, bound) or _resolves(n) for n in ast.walk(test))
        if not marked and (direct or _names(test) & dependent or (owner == test.name and owner in dependent)):
            missing.append(test.name)
    return missing


def test_every_helper_that_reaches_into_the_system_is_listed() -> None:
    """A test sees what a helper does only through its name: ``_MODULES`` flags its callers, ``_EXEMPT`` does not."""
    reaching = {
        path.stem
        for path in TESTS.glob("*.py")
        if not path.name.startswith("test_")
        and path.name != "conftest.py"
        and _dependent(ast.parse(path.read_text(encoding="utf-8")))
    }
    assert reaching - _MODULES == set(_EXEMPT)


def test_every_test_that_reaches_into_the_system_is_marked() -> None:
    found = {
        f"{path.name}::{name}"
        for path in sorted(TESTS.glob("test_*.py"))
        for name in unmarked(path.read_text(encoding="utf-8"))
    }
    stale = sorted(set(_MAIN_ONLY) - found)
    assert not stale, "\n".join(["take out of _MAIN_ONLY:", *stale])
    missing = sorted(found - set(_MAIN_ONLY))
    assert not missing, "\n".join(
        [f"mark with pytest.mark.{MARKER}, so that a pull request runs these on macOS too:", *missing]
    )


@pytest.mark.parametrize(
    "source",
    [
        "import os\ndef test_a():\n    os.killpg(1, 9)\n",
        "import signal\ndef test_a():\n    signal.alarm(1)\n",
        "from signal import SIGTERM\ndef test_a():\n    print(SIGTERM)\n",
        "import subprocess\ndef test_a():\n    subprocess.run([], start_new_session=True)\n",
        "import sys\ndef test_a():\n    assert sys.platform\n",
        "def test_a(tmp_path):\n    (tmp_path / 'a').symlink_to(tmp_path)\n",
        "def test_a(tmp_path):\n    print(tmp_path.resolve())\n",
        "import os\ndef _kill():\n    os.kill(1, 9)\ndef _twice():\n    _kill()\ndef test_a():\n    _twice()\n",
        "import os, pytest\n@pytest.fixture\ndef child():\n    os.fork()\ndef test_a(child):\n    pass\n",
        "from processes import alive\ndef test_a():\n    alive(1)\n",
        "from oracle_group import outlived\ndef test_a():\n    outlived(1)\n",
        "import signal, pytest\nN = [signal.SIGINT]\n@pytest.mark.parametrize('n', N)\ndef test_a(n):\n    pass\n",
        "import os\nclass TestA:\n    def test_a(self):\n        os.fork()\n",
    ],
)
def test_an_unmarked_test_that_reaches_into_the_system_is_refused(source: str) -> None:
    assert unmarked(source) == ["test_a"]


@pytest.mark.parametrize(
    "source",
    [
        "import sys\nif sys.platform == 'darwin':\n    pass\ndef test_a():\n    pass\n",
        "import os, pytest\n@pytest.fixture(autouse=True)\ndef group():\n    os.setsid()\ndef test_a():\n    pass\n",
    ],
)
def test_code_that_runs_for_every_test_needs_the_module_marked(source: str) -> None:
    assert unmarked(source)[0] == "<module>"
    assert unmarked(f"import pytest\npytestmark = pytest.mark.{MARKER}\n{source}") == []


@pytest.mark.parametrize(
    "source",
    [
        f"import os, pytest\n@pytest.mark.{MARKER}\ndef test_a():\n    os.killpg(1, 9)\n",
        f"import os, pytest\n@pytest.mark.{MARKER}\nclass TestA:\n    def test_a(self):\n        os.fork()\n",
        "def test_a():\n    assert 'os.killpg(1, 9) and sys.platform'\n",
        "from pathlib import Path\nROOT = Path(__file__).resolve().parent\ndef test_a():\n    print(ROOT)\n",
        "def signal():\n    pass\ndef test_a():\n    signal()\n",
        "def build(root):\n    return root.resolve()\ndef test_a(tmp_path):\n    build(tmp_path)\n",
    ],
)
def test_a_marked_test_and_one_that_only_looks_like_it_pass(source: str) -> None:
    assert unmarked(source) == []
