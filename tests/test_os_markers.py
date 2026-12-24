"""A pull request runs only the ``os_dependent`` tests on macOS. The rule follows nothing: a watched name in a test's
own body asks for the marker on that test, and one anywhere else in a module asks for it on the whole module."""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

TESTS = Path(__file__).resolve().parent
MARKER = "os_dependent"

# Every use of anything imported from these. The last ones are helpers beside the tests that start and watch processes.
_MODULES = frozenset({"signal", "fcntl", "multiprocessing", "stack_intel.process_group", "processes", "oracle_group"})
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
        "os.waitpid",
        "os.mkfifo",
        "os.readlink",
        "os.symlink",
        "os.link",
        "os.path.realpath",
        "os.uname",
        "sys.platform",
        "platform.system",
        "platform.mac_ver",
        "subprocess.Popen",
        "asyncio.create_subprocess_exec",
        "asyncio.create_subprocess_shell",
    }
)
_METHODS = frozenset({"symlink_to", "hardlink_to", "kill", "terminate", "send_signal"})
_KEYWORDS = frozenset({"start_new_session", "process_group", "preexec_fn"})

# Modules that use a watched name outside their tests and are not marked whole: on a pull request only their marked
# tests run on macOS, and a new one that only calls a helper is not refused.
_MAIN_ONLY = {
    "test_app_routes_capture.py": "capturing starts an interpreter per test: too slow for the one macOS job",
    "test_fact_cache_equality.py": "compares whole reports, cached against not: too slow for the one macOS job",
    "test_git_history.py": "builds a git history per test: too slow for the one macOS job",
    "test_nav_ts.py": "starts the TypeScript helper in most tests: too slow for the one macOS job",
    "test_router_facts.py": "builds every corpus case's facts: too slow for the one macOS job",
}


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
    if isinstance(node, ast.Call):
        # ``monkeypatch.setattr(sys, "platform", ...)`` acts out another system.
        return [ast.unparse(argument) for argument in node.args[:2]] == ["sys", "'platform'"]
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


def _requested(node: ast.AST) -> set[str]:
    """The fixtures ``usefixtures`` names under ``node``."""
    return {
        argument.value
        for call in ast.walk(node)
        if isinstance(call, ast.Call) and ast.unparse(call.func).endswith("mark.usefixtures")
        for argument in call.args
        if isinstance(argument, ast.Constant) and isinstance(argument.value, str)
    }


def _marked(decorators: list[ast.expr]) -> bool:
    return any(ast.unparse(decorator) == f"pytest.mark.{MARKER}" for decorator in decorators)


def _module_marked(tree: ast.Module) -> bool:
    values = [
        node.value
        for node in tree.body
        if isinstance(node, ast.Assign) and "pytestmark" in [ast.unparse(target) for target in node.targets]
    ]
    return any(f"pytest.mark.{MARKER}" in ast.unparse(value) for value in values)


def _uses(node: ast.AST, bound: dict[str, str]) -> bool:
    return any(_is_use(child, bound) for child in ast.walk(node))


def unmarked(source: str) -> list[str]:
    """The tests of ``source`` to mark, and ``<module>`` when the whole module is to be marked."""
    tree = ast.parse(source)
    if _module_marked(tree):
        return []
    bound = _imports(tree)
    tests: list[str] = []
    elsewhere: list[ast.AST] = []

    def visit(body: list[ast.stmt], *, marked: bool) -> None:
        for node in body:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name.startswith("test_"):
                reaches = _uses(node, bound) or any(_resolves(child) for child in ast.walk(node))
                if reaches and not (marked or _marked(node.decorator_list)):
                    tests.append(node.name)
            elif isinstance(node, ast.ClassDef) and node.name.startswith("Test"):
                elsewhere.extend([*node.decorator_list, *node.bases, *node.keywords])
                visit(node.body, marked=marked or _marked(node.decorator_list))
            else:
                elsewhere.append(node)

    visit(tree.body, marked=False)
    module = ["<module>"] if any(_uses(node, bound) for node in elsewhere) else []
    return module + tests


def test_every_helper_that_reaches_into_the_system_is_listed() -> None:
    """The rule sees a helper module only by its name: ``_MODULES`` watches its importers, ``_EXEMPT`` does not."""
    trees = {
        path.stem: ast.parse(path.read_text(encoding="utf-8"))
        for path in TESTS.glob("*.py")
        if not path.name.startswith("test_") and path.name != "conftest.py"
    }
    reaching = {stem for stem, tree in trees.items() if _uses(tree, _imports(tree))}
    assert reaching - _MODULES == set(_EXEMPT)


def test_every_test_that_reaches_into_the_system_is_marked() -> None:
    found = {path.name: unmarked(path.read_text(encoding="utf-8")) for path in sorted(TESTS.glob("test_*.py"))}
    stale = sorted(name for name in _MAIN_ONLY if "<module>" not in found.get(name, []))
    assert not stale, "\n".join(["take out of _MAIN_ONLY:", *stale])
    missing = [
        f"{name}::{test}"
        for name, tests in found.items()
        for test in tests
        if test != "<module>" or name not in _MAIN_ONLY
    ]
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
        "def test_a(child):\n    child.send_signal(2)\n",
        "import os\ndef test_a(tmp_path):\n    os.mkfifo(tmp_path / 'pipe')\n",
        "import sys\ndef test_a(monkeypatch):\n    monkeypatch.setattr(sys, 'platform', 'linux')\n",
        "from processes import alive\ndef test_a():\n    alive(1)\n",
        "from oracle_group import outlived\ndef test_a():\n    outlived(1)\n",
        "import sys, pytest\n@pytest.mark.skipif(sys.platform == 'darwin', reason='')\ndef test_a():\n    pass\n",
        "import os\nclass TestA:\n    class TestB:\n        def test_a(self):\n            os.fork()\n",
    ],
)
def test_an_unmarked_test_that_reaches_into_the_system_is_refused(source: str) -> None:
    assert unmarked(source) == ["test_a"]


@pytest.mark.parametrize(
    "source",
    [
        "import os\ndef _kill():\n    os.kill(1, 9)\ndef test_a():\n    pass\n",
        "import sys\nif sys.platform == 'darwin':\n    pass\ndef test_a():\n    pass\n",
        (
            "import sys, pytest\npytestmark = pytest.mark.skipif(sys.platform == 'win32', reason='')\n"
            "def test_a():\n    pass\n"
        ),
        (
            "import os\nclass Base:\n    def end(self):\n        os.fork()\nclass TestA(Base):\n"
            "    def test_a(self):\n        pass\n"
        ),
        (
            "import os\nclass TestA:\n    def setup_method(self):\n        os.fork()\n"
            "    def test_a(self):\n        pass\n"
        ),
        "import signal, pytest\nN = [signal.SIGINT]\n@pytest.mark.parametrize('n', N)\ndef test_a(n):\n    pass\n",
    ],
)
def test_a_watched_name_outside_the_tests_asks_for_the_whole_module(source: str) -> None:
    assert unmarked(source) == ["<module>"]
    assert unmarked(f"import pytest\npytestmark = pytest.mark.{MARKER}\n{source}") == []


@pytest.mark.parametrize(
    "source",
    [
        f"import os, pytest\n@pytest.mark.{MARKER}\ndef test_a():\n    os.killpg(1, 9)\n",
        f"import os, pytest\n@pytest.mark.{MARKER}\nclass TestA:\n    def test_a(self):\n        os.fork()\n",
        "def test_a():\n    assert 'os.killpg(1, 9) and sys.platform'\n",
        "from pathlib import Path\nROOT = Path(__file__).resolve().parent\ndef test_a():\n    print(ROOT)\n",
        "def signal():\n    pass\ndef test_a():\n    signal()\n",
        "import signal\ndef test_a():\n    pass\n",
        "def build(root):\n    return root.resolve()\ndef test_a(tmp_path):\n    build(tmp_path)\n",
    ],
)
def test_a_marked_test_and_one_that_only_looks_like_it_pass(source: str) -> None:
    assert unmarked(source) == []
