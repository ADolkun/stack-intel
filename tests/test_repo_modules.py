"""``repo_modules.RepoModules``: module constants followed across the import roots of a monorepo."""

from __future__ import annotations

import ast
import random
import textwrap
from pathlib import Path

import pytest
import scaling_check
from fixture_repo import Clock, git_init, write

from stack_intel import code_paths, repo_modules, symbol_resolve, ts_facts
from stack_intel.backend_model import Located, Unknown
from stack_intel.py_values import IMPORT_CYCLE_REASON, ValueEvaluator

pytestmark = pytest.mark.usefixtures("module_git")

LAYOUT = symbol_resolve.SymbolLayout(None, None, ())
BILLING = "services/billing/src/billing"
CHANGED = "changed in place by another module (tools/patch_prefix.py:{})"
HANDED = "handed on by another module (tools/patch_prefix.py:{})"
API = "services/api/src/api"


def _repo(root: Path, files: dict[str, str]) -> Path:
    for rel, text in files.items():
        write(root / rel, textwrap.dedent(text).lstrip("\n"))
    return git_init(root)


def _modules(root: Path, clock: Clock | None = None) -> repo_modules.RepoModules:
    def no_toolchain() -> ts_facts.Toolchain:
        raise AssertionError("no TypeScript here")

    clock = clock or Clock()
    index = symbol_resolve.SymbolIndex(root, ts_facts.FactsCache(root, no_toolchain), LAYOUT, clock=clock)
    return repo_modules.RepoModules(index, clock=clock).load()


def _string(modules: repo_modules.RepoModules, module: str, source: str) -> str | Unknown:
    return ValueEvaluator(modules).string(Located(module, ast.parse(source, mode="eval").body, None))


def _monorepo(tmp_path: Path, routes: str, **extra: str) -> Path:
    return _repo(
        tmp_path,
        {
            f"{BILLING}/__init__.py": "from .consts import PREFIX as BILLING_PREFIX\n",
            f"{BILLING}/consts.py": 'PREFIX = "/billing"\nVERSION = "v2"\n',
            f"{API}/__init__.py": "",
            f"{API}/routes.py": routes,
            **extra,
        },
    )


@pytest.mark.parametrize(
    ("routes", "expr"),
    [
        ("from billing.consts import PREFIX\n", "PREFIX"),
        ("import billing.consts\n", "billing.consts.PREFIX + '/' + billing.consts.VERSION"),
        ("from billing import BILLING_PREFIX\n", "BILLING_PREFIX"),
        ("from billing.consts import *\n", "PREFIX"),
        ("from billing import *\n", "BILLING_PREFIX"),
        ("from . import other\n", "other.PATH"),
    ],
    ids=["cross_root_import", "module_attribute", "init_reexport", "star_import", "star_reexport", "relative"],
)
def test_constant_resolves_across_import_roots(tmp_path: Path, routes: str, expr: str) -> None:
    root = _monorepo(tmp_path, routes, **{f"{API}/other.py": "from billing.consts import PREFIX as PATH\n"})
    modules = _modules(root)
    expected = "/billing/v2" if "VERSION" in expr else "/billing"
    assert _string(modules, "api.routes", expr) == expected
    assert not modules.problems


@pytest.mark.parametrize(
    ("patch", "reason"),
    [
        ('import billing.consts\nbilling.consts.PREFIX = "/other"\n', CHANGED.format(2)),
        ('from billing import consts\nconsts.PREFIX = "/other"\n', CHANGED.format(2)),
        ('import billing.consts as c\n\ndef setup():\n    setattr(c, "PREFIX", "/other")\n', CHANGED.format(4)),
        ("import billing.consts as c\n\ndef setup(attr):\n    setattr(c, attr, None)\n", CHANGED.format(4)),
        ("import billing\n\ndef setup(attr):\n    delattr(billing, attr)\n", CHANGED.format(4)),
        ("import billing\nbilling.consts = None\n", CHANGED.format(2)),
        ('import billing.consts\nvars(billing.consts)["PREFIX"] = "/other"\n', HANDED.format(2)),
        (
            'import sys\nsys.modules["billing.consts"].PREFIX = "/other"\n',
            "looked up by name by another module (tools/patch_prefix.py:2)",
        ),
        ('import billing.consts as c\n\ndef reset(m):\n    m.PREFIX = "/other"\n\nreset(c)\n', HANDED.format(6)),
        ('from billing import facade\nfacade.c.PREFIX = "/other"\n', CHANGED.format(2)),
        ('import billing\n\ndef reset(pkg):\n    pkg.consts.PREFIX = "/other"\n\nreset(billing)\n', HANDED.format(6)),
        ('def setup():\n    import billing.consts as c\n    c.PREFIX = "/other"\n', CHANGED.format(3)),
        ('import billing.consts\nbilling.consts.__dict__["PREFIX"] = "/other"\n', CHANGED.format(2)),
    ],
    ids=[
        "module_attribute",
        "from_import",
        "setattr_in_function",
        "computed_setattr",
        "computed_delattr_on_package",
        "module_rebound",
        "vars",
        "sys_modules",
        "module_passed_on",
        "module_reexported_under_another_name",
        "package_passed_on",
        "function_local_import",
        "module_dict",
    ],
)
def test_constant_rebound_from_another_module_is_unknown(tmp_path: Path, patch: str, reason: str) -> None:
    root = _monorepo(
        tmp_path,
        "from billing.consts import PREFIX\n",
        **{"tools/patch_prefix.py": patch, f"{BILLING}/facade.py": "from billing import consts as c\n"},
    )
    found = _string(_modules(root), "api.routes", "PREFIX")
    assert isinstance(found, Unknown)
    assert (found.reason, found.text) == (reason, "billing.consts.PREFIX")


@pytest.mark.parametrize(("imported", "cycle"), [("pkg.b", True), ("pkg.c", False)], ids=["cycle", "no_cycle"])
def test_a_key_rebound_around_an_import_cycle_is_unknown(tmp_path: Path, imported: str, cycle: bool) -> None:
    root = _repo(
        tmp_path,
        {
            "pkg/__init__.py": "",
            "pkg/a.py": f'KEY = "one"\nimport {imported}\nKEY = "two"\n',
            "pkg/b.py": "import pkg.a\n\n@register(pkg.a.KEY)\nclass Plugin: ...\n",
            "pkg/c.py": "",
        },
    )
    found = _string(_modules(root), "pkg.b", "pkg.a.KEY")
    assert found == (Unknown(IMPORT_CYCLE_REASON, "pkg.a.KEY") if cycle else "two")


def test_module_that_does_not_spell_the_name_is_never_parsed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = _monorepo(
        tmp_path,
        "from billing.consts import PREFIX\n",
        **{
            f"{API}/unrelated.py": "import os\nVERSION = os.sep\n",
            "services/web/src/web/__init__.py": "NAME = 'web'\n",
        },
    )
    modules = _modules(root)
    parsed: list[str] = []
    parse = code_paths.parse_python

    def counting(source: str, filename: str = "<unknown>") -> ast.Module:
        parsed.append(filename)
        return parse(source, filename)

    monkeypatch.setattr(code_paths, "parse_python", counting)
    assert _string(modules, "api.routes", "PREFIX") == "/billing"
    assert sorted(set(parsed)) == [f"{API}/routes.py", f"{BILLING}/__init__.py", f"{BILLING}/consts.py"]


def test_module_name_two_files_share_is_not_read(tmp_path: Path) -> None:
    root = _repo(
        tmp_path,
        {
            "a/src/shared/__init__.py": "",
            "a/src/shared/names.py": 'PREFIX = "/a"\n',
            "b/src/shared/__init__.py": "",
            "b/src/shared/names.py": 'PREFIX = "/b"\n',
            "app/src/app/__init__.py": "from shared.names import PREFIX\n",
        },
    )
    found = _string(_modules(root), "app", "PREFIX")
    assert isinstance(found, Unknown)
    assert found.reason == "2 files share the module name (a/src/shared/names.py, b/src/shared/names.py)"


def test_change_from_a_module_whose_name_two_files_share_is_seen(tmp_path: Path) -> None:
    root = _monorepo(
        tmp_path,
        "from billing.consts import PREFIX\n",
        **{
            "x/tests/conftest.py": 'import billing.consts\nbilling.consts.PREFIX = "/x"\n',
            "y/tests/conftest.py": "",
        },
    )
    found = _string(_modules(root), "api.routes", "PREFIX")
    assert isinstance(found, Unknown)
    assert found.reason == "changed in place by another module (x/tests/conftest.py:2)"


def test_edited_module_is_read_again_and_others_are_kept(tmp_path: Path) -> None:
    root = _monorepo(tmp_path, "from billing.consts import PREFIX\n")
    modules = _modules(root)
    assert _string(modules, "api.routes", "PREFIX") == "/billing"
    routes = modules.module("api.routes")
    write(root / BILLING / "consts.py", 'PREFIX = "/invoices"\n', mtime=2000)
    modules.load()
    assert _string(modules, "api.routes", "PREFIX") == "/invoices"
    assert modules.module("api.routes") is routes


def test_racy_file_is_checked_by_content(tmp_path: Path) -> None:
    root = _monorepo(tmp_path, "from billing.consts import PREFIX\n")
    clock = Clock(1000 * 1_000_000_000)
    modules = _modules(root, clock)
    assert _string(modules, "api.routes", "PREFIX") == "/billing"
    write(root / BILLING / "consts.py", 'PREFIX = "/xxxxxxx"\n')
    modules.load()
    assert _string(modules, "api.routes", "PREFIX") == "/xxxxxxx"


def test_python_words_include_racy_files(tmp_path: Path) -> None:
    root = _monorepo(tmp_path, "from billing.consts import PREFIX\n", **{"loose-script.py": "X = 1\n"})
    index = symbol_resolve.SymbolIndex(
        root, ts_facts.FactsCache(root, lambda: pytest.fail("no TypeScript")), LAYOUT, clock=Clock(1000 * 1_000_000_000)
    )
    found = {entry.source.rel: entry for entry in index.python_words([])}
    assert found[f"{BILLING}/consts.py"].module == "billing.consts"
    words = found[f"{BILLING}/consts.py"].words
    assert words is not None
    assert "PREFIX" in words.words
    assert found["loose-script.py"].module is None


def _mapping(modules: repo_modules.RepoModules, module: str, source: str) -> object:
    return ValueEvaluator(modules).mapping_items(Located(module, ast.parse(source, mode="eval").body, None))


@pytest.mark.parametrize(
    "use",
    ['KW["name"] = "x"\n', "register(KW)\n"],
    ids=["changed", "handed_on"],
)
def test_import_through_a_module_name_two_files_share_is_followed(tmp_path: Path, use: str) -> None:
    root = _repo(
        tmp_path,
        {
            "common/src/common/__init__.py": "",
            "common/src/common/reg.py": 'KW = {"name": "csv"}\n',
            "svc1/app/__init__.py": "",
            "svc1/app/config.py": "from common.reg import KW\n",
            "svc2/app/__init__.py": "",
            "svc2/app/config.py": "from common.reg import KW\n",
            "svc1/app/main.py": "from app.config import KW\n" + use,
        },
    )
    assert isinstance(_mapping(_modules(root), "common.reg", "KW"), Unknown)


def test_container_changed_through_a_star_reexport_is_unknown(tmp_path: Path) -> None:
    root = _repo(
        tmp_path,
        {
            "src/billing/__init__.py": "from .consts import *\n",
            "src/billing/consts.py": 'KW = {"name": "csv"}\n',
            "tools/patch.py": 'from billing import KW\nKW["name"] = "x"\n',
        },
    )
    assert isinstance(_mapping(_modules(root), "billing.consts", "KW"), Unknown)


@pytest.mark.parametrize(
    ("patch", "reason"),
    [
        (
            'import acme.billing.consts as c\nc.PREFIX = "/other"\n',
            "changed in place by another module (tools/patch.py:2)",
        ),
        ("import acme\n\nregister(acme)\n", "handed on by another module (tools/patch.py:3)"),
    ],
    ids=["full_name", "bare_namespace_top_handed_on"],
)
def test_change_through_a_namespace_package_name_is_seen(tmp_path: Path, patch: str, reason: str) -> None:
    root = _repo(
        tmp_path,
        {
            "src/acme/billing/__init__.py": "",
            "src/acme/billing/consts.py": 'PREFIX = "/billing"\n',
            "tools/patch.py": patch,
        },
    )
    modules = _modules(root)
    assert modules.source("billing.consts") is not None
    found = _string(modules, "billing.consts", "PREFIX")
    assert isinstance(found, Unknown)
    assert found.reason == reason


@pytest.mark.parametrize("broken", ["def broken(:\n", "PREFIX = 1\0"], ids=["syntax", "null_byte"])
def test_a_file_python_cannot_import_changes_nothing(tmp_path: Path, broken: str) -> None:
    root = _monorepo(tmp_path, "from billing.consts import PREFIX\n", **{"tools/broken.py": broken})
    assert _string(_modules(root), "api.routes", "PREFIX") == "/billing"


@pytest.mark.parametrize("broken", [b"PREFIX = '\xff'\n", b"# -*- coding: nope -*-\nPREFIX = 1\n"])
def test_a_file_that_does_not_decode_changes_nothing(tmp_path: Path, broken: bytes) -> None:
    root = _monorepo(tmp_path, "from billing.consts import PREFIX\n")
    (root / "tools").mkdir()
    (root / "tools" / "latin.py").write_bytes(broken)
    assert _string(_modules(root), "api.routes", "PREFIX") == "/billing"


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("import billing.consts\nbilling.consts.PREFIX = '/x'\n" + "#" * 80 + "\n", "unknown"),
        ("OTHER = 1\n" + "#" * 80 + "\n", "/billing"),
    ],
    ids=["spells_the_name", "spells_other_names"],
)
def test_an_oversized_file_may_change_a_name_its_text_spells(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, text: str, expected: str
) -> None:
    monkeypatch.setattr(code_paths, "MAX_PARSE_SIZE", 80)
    root = _monorepo(tmp_path, "from billing.consts import PREFIX\n", **{"tools/generated.py": text})
    found = _string(_modules(root), "api.routes", "PREFIX")
    if expected == "unknown":
        assert isinstance(found, Unknown)
        assert found.reason == "an unreadable or unparsable Python file (tools/generated.py) may change it"
    else:
        assert found == expected


@pytest.mark.parametrize(
    ("patch", "reason"),
    [
        (
            'import importlib\n\nfor n in NAMES:\n    importlib.import_module(n).PREFIX = "/b"\n',
            "looked up by name by another module (tools/patch.py:4)",
        ),
        (
            'import sys\n\nfor n in NAMES:\n    m = sys.modules[n]\n    m.PREFIX = "/b"\n',
            "looked up by name by another module (tools/patch.py:4)",
        ),
        (
            'import sys\n\nfor n in NAMES:\n    sys.modules.get(n).PREFIX = "/b"\n',
            "looked up by name by another module (tools/patch.py:4)",
        ),
        (
            'from sys import modules\n\nfor n in NAMES:\n    modules[n].PREFIX = "/b"\n',
            "looked up by name by another module (tools/patch.py:4)",
        ),
        (
            'from importlib import import_module as imp\n\nfor n in NAMES:\n    imp(n).PREFIX = "/b"\n',
            "looked up by name by another module (tools/patch.py:4)",
        ),
        (
            'import sys\n\nfor m in sys.modules.values():\n    m.PREFIX = "/b"\n',
            "looked up by name by another module (tools/patch.py:3)",
        ),
        ("import importlib\n\nvalue = importlib.import_module(NAME).PREFIX\n", None),
        ('import importlib\n\nimportlib.import_module("web.consts").PREFIX = "/b"\n', None),
        (
            'import importlib\n\nimportlib.import_module("billing.consts").PREFIX = "/b"\n',
            "looked up by name by another module (tools/patch.py:3)",
        ),
        ('import importlib\n\nfor n in NAMES:\n    importlib.import_module(n).OTHER = "/b"\n', None),
        (
            'import importlib\n\nimportlib.import_module("acme.billing.consts").PREFIX = "/b"\n',
            "looked up by name by another module (tools/patch.py:3)",
        ),
        ('import importlib\n\nimportlib.import_module(".consts", "billing").PREFIX = "/b"\n', None),
        (
            'import importlib\n\nregister(importlib.import_module("billing"))\n',
            "looked up by name by another module (tools/patch.py:3)",
        ),
        (
            'import importlib\n\nregister(importlib.import_module("acme.billing"))\n',
            "looked up by name by another module (tools/patch.py:3)",
        ),
    ],
    ids=[
        "attribute_set",
        "handed_on",
        "sys_modules_get",
        "modules_imported_from_sys",
        "import_module_imported_under_another_name",
        "sys_modules_values",
        "attribute_read",
        "other_module_by_literal_name",
        "module_by_literal_name",
        "other_attribute_set",
        "module_by_a_full_name_under_a_namespace_directory",
        "relative_name",
        "package_above_handed_on",
        "package_above_by_a_full_name_handed_on",
    ],
)
def test_module_looked_up_by_a_computed_name(tmp_path: Path, patch: str, reason: str | None) -> None:
    root = _monorepo(tmp_path, "from billing.consts import PREFIX\n", **{"tools/patch.py": patch})
    found = _string(_modules(root), "api.routes", "PREFIX")
    if reason is None:
        assert found == "/billing"
    else:
        assert isinstance(found, Unknown)
        assert found.reason == reason


@pytest.mark.parametrize(
    ("attribute", "escapes"),
    [("KW", True), ("OTHER", False)],
    ids=["the_name", "another_name"],
)
def test_a_container_whose_name_a_looked_up_module_hands_on_is_unknown(
    tmp_path: Path, attribute: str, escapes: bool
) -> None:
    root = _repo(
        tmp_path,
        {
            "pkg/__init__.py": "",
            "pkg/reg.py": 'KW = {"name": "csv"}\n',
            "tools/patch.py": f"import importlib\n\nregister(importlib.import_module(NAME).{attribute})\n",
        },
    )
    modules = _modules(root)
    assert isinstance(_mapping(modules, "pkg.reg", "KW"), Unknown) == escapes
    assert modules.escaped_elsewhere("pkg.reg", "KW") == escapes


def test_answers_do_not_depend_on_query_order(tmp_path: Path) -> None:
    root = _monorepo(
        tmp_path,
        "from billing.consts import PREFIX, VERSION\n",
        **{
            "tools/broken.py": "def broken(:\n",
            "tools/patch.py": 'import billing.consts\nbilling.consts.VERSION = "v3"\n',
        },
    )
    exprs = ["PREFIX", "VERSION", "PREFIX + VERSION"]
    forward = [_string(_modules(root), "api.routes", e) for e in exprs]
    modules = _modules(root)
    backward = [_string(modules, "api.routes", e) for e in reversed(exprs)]
    assert forward == list(reversed(backward))
    assert forward[0] == "/billing"
    assert isinstance(forward[1], Unknown)


@pytest.mark.scaling
def test_many_constants_cost_one_scan_of_the_files_that_spell_their_module(tmp_path: Path) -> None:
    constants = 50
    files = {"app/__init__.py": "", "app/consts.py": "".join(f'C{k} = "/c{k}"\n' for k in range(constants))}
    files.update({f"app/m{n}.py": f"import app.consts\nVALUE{n} = app.consts.C{n % constants}\n" for n in range(3000)})
    root = _repo(tmp_path, files)
    modules = _modules(root)
    _string(modules, "app.consts", "C0")

    def query(count: int) -> None:
        modules.load()
        for k in range(count):
            assert _string(modules, "app.consts", f"C{k}") == f"/c{k}"

    scaling_check.assert_costs_like(constants, 1, query, max_ratio=3.0)


def _reference_spellers(modules: repo_modules.RepoModules, word: str) -> list[repo_modules.Speller]:
    """What ``spellers`` answers for ``word``, by a scan of every file."""
    found = [
        repo_modules.Speller(f.source.rel, f.name, modules.unseen_reason(f.name) if f.name in modules._shared else None)
        for f in modules._all
        if f.words is not None and word in f.words.words
    ]
    found += [
        repo_modules.Speller(f.source.rel, None, "its path is no module name")
        for f in modules._loose
        if f.words is not None and word in f.words.words
    ]
    found += [
        repo_modules.Speller(rel, None, f"{rel} cannot be read or does not parse")
        for rel, spelled in modules._opaque
        if spelled is None or word in spelled
    ]
    return found


def test_spellers_match_a_scan_of_every_file_before_and_after_the_word_index_is_built(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(code_paths, "MAX_PARSE_SIZE", 200)
    rng = random.Random(20261215)
    vocabulary = [f"w{k}" for k in range(12)]
    switched = {"modules": False, "loose": False, "opaque": False}
    for repo in range(12):

        def spelling() -> str:
            return ", ".join(rng.sample(vocabulary, rng.randint(1, 4)))

        files = {"pkg/__init__.py": ""}
        files.update({f"pkg/m{k}.py": f"V = [{spelling()}]\n" for k in range(rng.randint(1, 8))})
        files.update({f"root{k}/shared.py": f"V = [{spelling()}]\n" for k in range(rng.randint(0, 2))})
        files.update({f"migrations/{k}_rev.py": f"V = [{spelling()}]\n" for k in range(rng.randint(1, 4))})
        files.update({f"gen/big{k}.py": f"V = [{spelling()}]\n" + "#" * 200 + "\n" for k in range(rng.randint(2, 3))})
        # Sorts between two oversized files, so the unreadable one is listed among them in load order.
        files["gen/big0_locked.py"] = "V = [w0]\n"
        root = _repo(tmp_path / str(repo), files)
        (root / "gen/big0_locked.py").chmod(0)
        try:
            modules = _modules(root)
        finally:
            (root / "gen/big0_locked.py").chmod(0o644)
        assert modules._loose
        assert any(s is None for _, s in modules._opaque)
        assert modules._opaque[-1][1] is not None, "the unreadable file sorts between oversized ones"
        for _ in range(30):
            words = frozenset(rng.sample([*vocabulary, "absent"], rng.randint(1, 3)))
            if rng.random() < 0.5:
                assert modules.spellers(words) == {w: _reference_spellers(modules, w) for w in words}
            for word in words:
                assert modules.word_spellers(word) == [
                    f for f in modules._all if f.words is not None and word in f.words.words
                ]
        switched["modules"] |= modules._module_words.complete
        switched["loose"] |= modules._loose_words.complete
        switched["opaque"] |= modules._opaque_words.complete
    assert switched == {"modules": True, "loose": True, "opaque": True}
