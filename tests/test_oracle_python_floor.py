"""The files an analyzed app's interpreter runs, which may be older than the tool's 3.14.

``capture``, ``verify``'s ``library-capture`` and ``runtime-check`` start ``runner.ORACLE`` with it, and that
file imports only the standard library, FastAPI and Starlette.
"""

from __future__ import annotations

import ast
import importlib.machinery
import importlib.metadata
from pathlib import Path

import pytest

from stack_intel import runner
from stack_intel.oracles import fastapi_oracle

# The oldest Python a recent FastAPI (up to 0.162) runs on.
FLOOR = (3, 10)


# ``ast.parse`` accepts 3.12's f-string forms whatever ``feature_version``; ``ruff check`` rejects those under
# the file's ``per-file-target-version``.
@pytest.mark.parametrize(
    ("source", "parses"),
    [
        ("try:\n    pass\nexcept (OSError, ValueError):\n    pass\n", True),
        ("try:\n    pass\nexcept (OSError, ValueError) as exc:\n    pass\n", True),
        ("match x:\n    case 1:\n        pass\n", True),
        ("try:\n    pass\nexcept OSError, ValueError:\n    pass\n", False),
        ("try:\n    pass\nfinally:\n    pass\ntry:\n    pass\nexcept* OSError:\n    pass\n", False),
        ("type Rows = list[dict]\n", False),
        ("def first[T](rows: list[T]) -> T: ...\n", False),
        ('x = t"{value}"\n', False),
    ],
)
def test_the_floor_parse_rejects_newer_syntax(source: str, parses: bool) -> None:
    if parses:
        ast.parse(source, feature_version=FLOOR)
    else:
        with pytest.raises(SyntaxError):
            ast.parse(source, feature_version=FLOOR)


def test_the_oracle_parses_on_the_oldest_app_interpreter() -> None:
    ast.parse(runner.ORACLE.read_text(encoding="utf-8"), filename=str(runner.ORACLE), feature_version=FLOOR)


EXTENSION = importlib.machinery.EXTENSION_SUFFIXES[0]


# Each distribution's files, as its RECORD lists them from site-packages, and its top_level.txt if it has one.
@pytest.mark.parametrize(
    ("distributions", "owners"),
    [
        ({"declared": (["mod.py"], "other\n")}, {"other": ["declared"]}),
        ({"packaged": (["pkg/__init__.py", "pkg/sub/a.py"], None)}, {"pkg": ["packaged"]}),
        ({"single": (["mod.py"], None)}, {"mod": ["single"]}),
        ({"ns-a": (["ns/a.py"], None), "ns-b": (["ns/b.py"], None)}, {"ns": ["ns-a", "ns-b"]}),
        (
            {
                "compiled": (
                    [f"_ext{EXTENSION}", "compiled-1.0.dist-info/METADATA", "../bin/tool", "__pycache__/a.pyc"],
                    None,
                )
            },
            {"_ext": ["compiled"], "__pycache__": ["compiled"]},
        ),
    ],
)
def test_a_distribution_owns_its_top_level_names_with_or_without_top_level_txt(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    distributions: dict[str, tuple[list[str], str | None]],
    owners: dict[str, list[str]],
) -> None:
    site = tmp_path / "site-packages"
    for name, (files, top_level) in distributions.items():
        info = site / f"{name.replace('-', '_')}-1.0.dist-info"
        info.mkdir(parents=True)
        for file in files:
            (site / file).parent.mkdir(parents=True, exist_ok=True)
            (site / file).touch()
        (info / "METADATA").write_text(f"Metadata-Version: 2.1\nName: {name}\nVersion: 1.0\n", encoding="utf-8")
        (info / "RECORD").write_text("".join(f"{file},,\n" for file in files), encoding="utf-8")
        if top_level is not None:
            (info / "top_level.txt").write_text(top_level, encoding="utf-8")
    installed = importlib.metadata.distributions
    monkeypatch.setattr(importlib.metadata, "distributions", lambda: installed(path=[str(site)]))
    for found in (
        fastapi_oracle._top_level_owners(importlib.metadata.distributions()),
        importlib.metadata.packages_distributions(),
    ):
        assert {name: sorted(dists) for name, dists in found.items()} == owners


def test_the_owners_on_3_10_are_the_standard_ones_for_every_installed_distribution() -> None:
    ours = fastapi_oracle._top_level_owners(importlib.metadata.distributions())
    standard = importlib.metadata.packages_distributions()
    assert {name: set(dists) for name, dists in ours.items()} == {name: set(dists) for name, dists in standard.items()}
