"""The forms a folder listing and a Mermaid label are written in (``doc_listings``)."""

from __future__ import annotations

import pytest

from stack_intel.doc_listings import diagram_paths, imports, listings
from stack_intel.markdown_facts import Fence, doc_facts_from_text


def _fences(info: str, block: str) -> tuple[Fence, ...]:
    facts, _ = doc_facts_from_text("docs/a.md", f"```{info}\n{block}\n```\n")
    assert facts is not None
    return facts.fences


def _listed(info: str, block: str) -> list[tuple[str, list[str]]]:
    return [(top, [entry.path for entry in entries]) for top, entries in listings(_fences(info, block))]


@pytest.mark.parametrize(
    ("block", "found"),
    [
        (
            "├── app/\n│   ├── main.py\n│   └── db/\n│       └── rows.py\n└── README.md",
            "app app/main.py app/db app/db/rows.py README.md",
        ),
        ("|-- app/\n|   `-- main.py\n`-- README.md", "app app/main.py README.md"),
        ("app/\n  main.py\n  db/\n    rows.py\nREADME.md", "app app/main.py app/db app/db/rows.py README.md"),
        ("- app/\n  - main.py", "app app/main.py"),
        ("backend/    the API\nfrontend/   the web app", "backend frontend"),
        (
            "app/main.py\napp/(site)/[id]/page.tsx\n@types/index.d.ts",
            "app/main.py app/(site)/[id]/page.tsx @types/index.d.ts",
        ),
    ],
    ids=["tree", "ascii-tree", "indented", "list", "columns", "whole-paths"],
)
def test_the_shapes_of_a_listing(block: str, found: str) -> None:
    assert _listed("", block) == [("", found.split())]


@pytest.mark.parametrize(
    "ending",
    [
        "",
        "  the API",
        " # the API",
        " // the API",
        " <- the API",
        " ← the API",
        " — the API",
        " – the API",
        " - the API",
        " (the API)",
    ],
)
def test_the_endings_of_an_entry(ending: str) -> None:
    assert _listed("", f"app/{ending}") == [("", ["app"])]


@pytest.mark.parametrize(
    "line", ["cd app/ && make", "The API lives here.", "app: the API", "$ ls app/", "GET /app/items", "├── …", "│"]
)
def test_a_line_that_is_no_entry(line: str) -> None:
    assert _listed("", line) == []


@pytest.mark.parametrize("first", ["~/.claude/", "/app", "<output>/", "$ tree", "# Layout"])
@pytest.mark.parametrize(
    "below",
    ["├── app/\n└── README.md", "  app/\n  README.md", "\n  app/\n\n    README.md"],
    ids=["drawn", "indented", "blank-lines"],
)
def test_a_tree_under_a_first_line_that_is_no_folder_is_not_read(first: str, below: str) -> None:
    assert _listed("", f"{first}\n{below}") == []


@pytest.mark.parametrize(
    ("block", "found"),
    [
        ("~/.claude/\n  skills/\napp/\n  main.py", ["app", "app/main.py"]),
        ("app/\n  $ ls\n    out.txt\n  main.py", ["app", "app/main.py"]),
        ("├── app/\n│\n│   └── main.py", ["app", "app/main.py"]),
    ],
    ids=["a-sibling-of-the-line", "a-line-back-out", "an-empty-rung"],
)
def test_only_the_lines_below_one_that_is_no_entry_are_left_out(block: str, found: list[str]) -> None:
    assert [path for _, paths in _listed("", block) for path in paths] == found


@pytest.mark.parametrize(
    ("block", "found"),
    [
        ("api       8000\nworker    5555", []),
        ("Makefile  the targets\nworker    the jobs\nREADME.md", ["README.md"]),
        ("app\n  main.py", ["app/main.py"]),
        ("app.d/\n.env", ["app.d", ".env"]),
    ],
)
def test_outside_a_drawn_tree_an_entry_has_a_slash_or_a_file_ending(block: str, found: list[str]) -> None:
    assert [path for _, paths in _listed("", block) for path in paths] == found


def test_a_drawn_tree_needs_neither() -> None:
    assert _listed("", "├── worker\n└── Makefile") == [("", ["worker", "Makefile"])]


@pytest.mark.parametrize(
    ("first", "top"), [("my-app/", "my-app"), (".", ""), ("./", ""), ("packages/api", "packages/api")]
)
def test_the_folder_a_tree_starts_at(first: str, top: str) -> None:
    assert _listed("", f"{first}\n└── main.py") == [(top, ["main.py"])]


@pytest.mark.parametrize("info", ["", "text", "txt", "tree", "plaintext", "Text", "text title=layout"])
def test_the_blocks_a_listing_is_read_from(info: str) -> None:
    assert _listed(info, "app/main.py") == [("", ["app/main.py"])]


@pytest.mark.parametrize("info", ["bash", "python", "yaml", "json", "mermaid", "console", "diff", "md"])
def test_the_blocks_that_are_no_listing(info: str) -> None:
    assert _listed(info, "app/main.py") == []


def _labelled(info: str, line: str) -> list[str]:
    return [entry.text for entry in diagram_paths(_fences(info, f"flowchart LR\n  {line}"))]


@pytest.mark.parametrize(
    ("line", "found"),
    [
        ("A[app/main.py]", ["app/main.py"]),
        ('A["app/main.py<br/>(entry)"]', ["app/main.py"]),
        ("A(app/db/) --> B{web/src/api.ts}", ["app/db/", "web/src/api.ts"]),
        ("A -->|reads .stack-intel/config.toml| B", [".stack-intel/config.toml"]),
        ("A[Loads app/main.py.]", ["app/main.py"]),
    ],
)
def test_the_paths_a_label_writes(line: str, found: list[str]) -> None:
    assert _labelled("mermaid", line) == found


@pytest.mark.parametrize(
    "line",
    [
        "A[main.py]",
        "A[app/db]",
        "A[GET /api/items]",
        "A[https://example.com/app/main.py]",
        "A[read/write]",
        "A[/app/main.py]",
        "A[TCP/IP v1.2]",
    ],
)
def test_a_label_that_writes_no_path(line: str) -> None:
    assert _labelled("mermaid", line) == []


@pytest.mark.parametrize("info", ["", "text", "python"])
def test_labels_are_read_from_mermaid_only(info: str) -> None:
    assert _labelled(info, "A[app/main.py]") == []


def _imported(info: str, line: str) -> list[str]:
    return [entry.path for entry in imports(_fences(info, line))]


@pytest.mark.parametrize(
    ("line", "path"),
    [
        ("from svc.util import slug", "svc/util"),
        ("import svc.util", "svc/util"),
        ("import svc.util as util", "svc/util"),
        ("from svc.db.rows import (", "svc/db/rows"),
        ("    from svc.util import slug", "svc/util"),
        (">>> from svc.util import slug", "svc/util"),
        ("import svc.util, svc.other", "svc/util"),
    ],
)
def test_the_forms_of_an_import(line: str, path: str) -> None:
    assert _imported("python", line) == [path]


@pytest.mark.parametrize(
    "line",
    [
        "import os",
        "from svc import util",
        "from .util import slug",
        "from ..svc.util import slug",
        "# from svc.util import slug",
        "x = import_module('svc.util')",
        "Run from svc.util import slug.",
    ],
)
def test_a_line_that_imports_no_dotted_module(line: str) -> None:
    assert _imported("python", line) == []


@pytest.mark.parametrize("info", ["python", "py", "python3", "pycon", "Python"])
def test_the_blocks_imports_are_read_from(info: str) -> None:
    assert _imported(info, "import svc.util") == ["svc/util"]


@pytest.mark.parametrize("info", ["", "text", "bash", "ts", "java", "mermaid"])
def test_the_blocks_imports_are_not_read_from(info: str) -> None:
    assert _imported(info, "import svc.util") == []
