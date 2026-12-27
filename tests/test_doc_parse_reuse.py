"""What the fact store keeps of a doc's text between processes, over the real analyzers: an unchanged doc is not
parsed again, and after the tree changed a report that reuses those parses gives what one that keeps nothing gives.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from doc_forms_repo import AGENT, FORMS, IGNORES, make_corpus, report
from fact_cache_repo import BACKEND_LAYOUT, Checkout, git
from mcp_fixtures import CONFIG_FILE, config_toml

from stack_intel import doc_refs, doc_resolvers

pytestmark = pytest.mark.usefixtures("ctime_follows_mtime")

RUN = "docs/run.md"
RUN_MD = """\
# Run

```sh
./setup.sh
make nothing
```

Then `make build`, or `cd tools && ./run.sh` to read `tools/report.py`.
"""


@pytest.fixture
def corpus(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Checkout:
    checkout = make_corpus(tmp_path, monkeypatch)
    checkout.write("setup.sh", "true\n")
    checkout.write(RUN, RUN_MD)
    git(checkout.root, "add", "-A")
    git(checkout.root, "commit", "-q", "-m", "a doc that runs a program")
    return checkout


def reused(corpus: Checkout, **options: Any) -> Any:
    """The report of a new process that reads the fact store."""
    with corpus.process() as runtime:
        return runtime.get_doc_report(None, **options).report


def verdicts(found: Any) -> tuple[Any, ...]:
    return found.docs, found.config_findings


def _write(rel: str, old: str, new: str) -> Callable[[Checkout], None]:
    def change(corpus: Checkout) -> None:
        text = (corpus.root / rel).read_text(encoding="utf-8")
        assert old in text
        corpus.write(rel, text.replace(old, new))
        git(corpus.root, "add", "-A")

    return change


def _add(rel: str, text: str) -> Callable[[Checkout], None]:
    def change(corpus: Checkout) -> None:
        corpus.write(rel, text)
        git(corpus.root, "add", "-A")

    return change


def _git(*args: str) -> Callable[[Checkout], None]:
    return lambda corpus: git(corpus.root, *args)


def _no_ignores(corpus: Checkout) -> None:
    corpus.write(CONFIG_FILE, config_toml(BACKEND_LAYOUT, ignore=IGNORES[1:]))


CHANGES: dict[str, Callable[[Checkout], None]] = {
    "file added": _add("backend/gone_file.py", ""),
    "file removed": _git("rm", "-q", "tools/report.py"),
    "file moved": _git("mv", "tools/report.py", "tools/reporting.py"),
    "symbol renamed": _write("backend/service_backend/api/items.py", "def load(", "def fetch("),
    "route renamed": _write("backend/service_backend/api/items.py", 'prefix="/items"', 'prefix="/things"'),
    "config changed": _no_ignores,
    "make target renamed": _write("Makefile", "build:", "compile:"),
    "program now writes the makefile": _write("setup.sh", "true\n", "echo 'nothing:' > Makefile\n"),
    "program appears beside the doc": _add("docs/setup.sh", "echo 'nothing:' > Makefile\n"),
    "doc edited": _write(FORMS, "Commands: `make build`", "Commands: `make gone`"),
    "doc copied to another folder": _add("docs/sub/run.md", RUN_MD),
    "agent file edited": _write(AGENT, "`ItemStore.load()` reads it", "`ItemStore.gone()` reads it"),
}


@pytest.mark.parametrize("prose_commands", [False, True], ids=["doc-check", "doc-impact"])
@pytest.mark.parametrize("change", CHANGES)
def test_after_the_tree_changed_a_reused_parse_gives_the_fresh_verdicts(
    corpus: Checkout, change: str, *, prose_commands: bool
) -> None:
    before = reused(corpus, prose_commands=prose_commands)
    assert verdicts(before) == verdicts(report(corpus, prose_commands=prose_commands))
    assert verdicts(reused(corpus, prose_commands=prose_commands)) == verdicts(before), "a warm store"

    CHANGES[change](corpus)

    after = verdicts(report(corpus, prose_commands=prose_commands))
    assert after != verdicts(before), "the change moves no verdict, so it would not show a stale parse"
    assert verdicts(reused(corpus, prose_commands=prose_commands)) == after


def test_an_unchanged_doc_is_not_parsed_again(corpus: Checkout, monkeypatch: pytest.MonkeyPatch) -> None:
    parsed: Counter[str] = Counter()

    def counting(module: Any, name: str) -> None:
        real = getattr(module, name)

        def wrapped(*args: Any, **kwargs: Any) -> Any:
            parsed[name] += 1
            return real(*args, **kwargs)

        monkeypatch.setattr(module, name, wrapped)

    counting(doc_refs, "fence_command_mentions")
    counting(doc_resolvers, "command_directories")
    reused(corpus)
    assert parsed["fence_command_mentions"]
    assert parsed["command_directories"]

    parsed.clear()
    reused(corpus)
    assert not parsed

    _write(RUN, "Then `make build`", "Now `make build`")(corpus)
    reused(corpus)
    # The one shell fence of the edited doc; its lines and its one command span.
    assert parsed["fence_command_mentions"] == 1
    assert parsed["command_directories"] == 4
