"""A checkout whose docs hold every form of reference the docs check resolves, each on a line of its own
kind, over ``fact_cache_repo``'s backend: a history where one commit removed three definitions the docs
still name, an agent file, an agent JSON file, generated regions and ignore entries.
"""

from __future__ import annotations

import itertools
from pathlib import Path
from typing import Any

import pytest
from fact_cache_repo import BACKEND_LAYOUT, FILES, Checkout, git, make_checkout
from fixture_repo import hermetic_git
from mcp_fixtures import CONFIG_FILE, config_toml

from stack_intel import git_history

FORMS = "docs/forms.md"
FORMS_MD = """\
# Forms

Spans: `ItemStore.load`, `list_items` and `gone_function`.
A call the index alone resolves, `ItemStore.load()`, and one it does not, `ItemStore.purge()`.

Routes in spans: `GET /items`, the bare `/items` and a missing `GET /items/archive`.
In prose GET /items stands without a span, and so does DELETE /items/archive.

```http
GET /items
DELETE /items/{item_id}
GET /nowhere
```

```sh
make build
touch made.js
node made.js
cd tools
./run.sh
make nothing
```

Claims: `backend/service_backend/api/extra.py::delete_item`.
`ItemStore` lives in `backend/service_backend/api/items.py`, and `ping` is defined in `tools/report.py`.

Paths: `backend/service_backend/main.py`, `backend/gone_file.py` and `local/only.txt`.

Create `scripts/new.sh`, then run `./scripts/new.sh`.
Create `server.js` first.
Then run `node server.js`, never `node absent.js`.

Commands: `make build`, `make nothing` and `npm run build`.

Links: [the part](b.md#the-part), [no part](b.md#no-part) and [gone](gone.md).

<!-- stack-intel:begin routes -->
<!-- stack-intel:end routes -->

<!-- stack-intel:begin commands file=Makefile -->
<!-- stack-intel:end commands -->

<!-- stack-intel:end routes -->

## History

`old_function` and `backend/old/file.py` were removed, with `GET /old`.
"""
TABLE = "docs/table.md"
AGENT = "AGENTS.md"
AGENT_MD = """\
# Agents

Run `/deploy` when asked, and hand reviews to the `code-review` agent.
The API lives in `backend/service_backend/api/items.py` and answers `GET /items`.
`ItemStore.load()` reads it, `ItemStore.purge()` does not exist, and `/missing-command` neither.
"""
SETTINGS = ".claude/settings.json"
SETTINGS_JSON = """\
{
  "permissions": {
    "allow": [
      "Bash(make build)",
      "Bash(make nothing)"
    ]
  },
  "hooks": {
    "PostToolUse": [
      {"hooks": [{"type": "command", "command": "$CLAUDE_PROJECT_DIR/tools/report.py"}]},
      {"hooks": [{"type": "command", "command": "$CLAUDE_PROJECT_DIR/tools/gone.py"}]}
    ]
  }
}
"""
LEDGER = """\
class Ledger:
    def load(self):
        return 1

    def purge(self):
        return 2


def gone_function():
    return 3


def old_function():
    return 4
"""
LEDGER_LATER = """\
class Ledger:
    def load(self):
        return 1


def fresh_function():
    return 3
"""
CORPUS = {
    **FILES,
    "docs/README.md": FILES["docs/README.md"] + "- [Forms](forms.md)\n- [Table](table.md)\n",
    FORMS: FORMS_MD,
    AGENT: AGENT_MD,
    SETTINGS: SETTINGS_JSON,
    ".claude/commands/deploy.md": "Deploy the service.\n",
    ".claude/agents/code-review.md": "---\nname: code-review\ndescription: Reviews code.\n---\n\nReview.\n",
    "Makefile": "build:\n\ttrue\n",
    # At the root, where a fence line that runs `./run.sh` after a `cd` must not look for it.
    "run.sh": "true\n",
    TABLE: "# Table\n\n<!-- stack-intel:begin routes -->\n<!-- stack-intel:end routes -->\n\nNot `gone_function`.\n",
    "tools/__init__.py": "",
    "tools/ledger.py": LEDGER,
    ".gitignore": "local/\n",
}
IGNORES = [
    {"file": FORMS, "kind": "path", "text": "backend/gone_file.py", "reason": "an example"},
    {"file": FORMS, "kind": "symbol", "text": "never_named", "reason": "unused"},
]


def make_corpus(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Checkout:
    """Every report searches git with an empty history cache of its own, so no answer of one reaches another."""
    hermetic_git(monkeypatch, tmp_path / "home")
    checkout = make_checkout(tmp_path / "repo", monkeypatch, CORPUS, layout=BACKEND_LAYOUT)
    checkout.write(CONFIG_FILE, config_toml(BACKEND_LAYOUT, ignore=IGNORES))
    git(checkout.root, "add", "-A")
    git(checkout.root, "commit", "-q", "-m", "first")
    checkout.write("tools/ledger.py", LEDGER_LATER)
    git(checkout.root, "commit", "-q", "-a", "-m", "drop three definitions")
    caches = itertools.count()
    monkeypatch.setattr(git_history, "history_cache_dir", lambda root: tmp_path / "history" / str(next(caches)))
    return checkout


def report(corpus: Checkout, docs: list[str] | None = None, **options: Any) -> Any:
    """The report of a new process that reads nothing from the fact store."""
    with corpus.process(store=False) as runtime:
        return runtime.get_doc_report(docs, **options).report
