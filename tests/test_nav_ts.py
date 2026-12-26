"""`symbol_refs` for TypeScript and JavaScript against the installed TypeScript: what is proven, what
is listed as not proven, and that every helper failure gives the not-proven answer.

The whole file runs under the runtime ``STACK_INTEL_NODE`` names (Node.js or Bun). With
``STACK_INTEL_TEST_BUN`` set, one test also compares the two runtimes' answers.
"""

from __future__ import annotations

import contextlib
import dataclasses
import json
import os
import pickle
import re
import signal
import statistics
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Iterator, Mapping
from pathlib import Path
from typing import Any

import pytest
from bun_env import bun_binary, sprung, write_bun_traps
from fixture_repo import hermetic_git
from processes import alive
from test_helper_async import PIDS_ENV, _assert_compilers_gone, _compiler_pids, _wrapped_typescript

from stack_intel import (
    agent_card,
    cli,
    code_paths,
    fact_store,
    nav,
    nav_python,
    nav_ts,
    presenters,
    provision,
    queries,
    tool_answers,
    ts_bridge,
)
from stack_intel import server as mcp_server
from stack_intel.analysis_runtime import AnalysisRuntime
from stack_intel.config import ConfigFile
from stack_intel.problems import Problem

pytestmark = pytest.mark.skipif(os.name == "nt", reason="the helper's process tests use POSIX process groups")

Sites = set[tuple[str, int]]

OPTIONS = (
    '"compilerOptions": { "strict": true, "jsx": "preserve", "module": "esnext", "moduleResolution": "bundler", '
    '"allowJs": true, "noEmit": true, "target": "es2022", "baseUrl": ".", "paths": { "@/*": ["./src/*"] } }'
)
CONFIG = '[frontend]\nroot = "web"\ntsconfig = "web/tsconfig.app.json"\n'

# A frontend the way a Vite app lays it out: a solution tsconfig, one project for the app and one
# that also holds the tests. `scripts/orphan.ts` is in neither.
FILES: dict[str, str | bytes] = {
    ".stack-intel/config.toml": CONFIG,
    "web/tsconfig.json": '{ "files": [], "references": [{ "path": "./tsconfig.app.json" }, '
    '{ "path": "./tsconfig.test.json" }] }\n',
    "web/tsconfig.app.json": "{ "
    + OPTIONS
    + ', "include": ["src"], "exclude": ["src/**/*.test.ts", "src/**/*.test.tsx"] }\n',
    "web/tsconfig.test.json": "{ " + OPTIONS + ', "include": ["src", "tests"] }\n',
    "web/package.json": '{ "name": "web", "private": true }\n',
    "web/src/lib/api.ts": """\
import type { Account } from "../types";

export const accounts = {
  list(): Account[] {
    return [];
  },
  get(id: string): Account {
    return { id, display_name: "x" };
  },
};

export const api = { accounts };

export function load(key: string): string;
export function load(key: number): number;
export function load(key: unknown): unknown {
  return key;
}

export function twice(): void {}

export default function main(): void {}
""",
    "web/src/types.ts": """\
export interface Account {
  id: string;
  display_name: string;
}

export interface Merged {
  first: number;
}
export interface Merged {
  second: number;
}

export function space(): void {}
export namespace space {
  export const inner = 1;
}

export enum Color {
  Red,
}
export enum Color {
  Blue = 5,
}
""",
    "web/src/lib/barrel.ts": """\
export * from "./api";
export { accounts as renamed } from "./api";
export { default as entry } from "./api";
""",
    "web/src/pages/accounts.tsx": """\
import { accounts as accountsApi } from "@/lib/api";
import type { Account } from "@/types";
import { PageHeader } from "@/components/page-header";

export function AccountsPage() {
  const rows: Account[] = accountsApi.list();
  const names = rows.map((row) => row.display_name);
  const queryFn = () => accountsApi.list();
  return (
    <PageHeader title={names.join(queryFn().length ? ", " : "")}>
      list text
    </PageHeader>
  );
}

export const Short = () => <PageHeader title="PageHeader" />;
""",
    "web/src/components/page-header.tsx": """\
export function PageHeader(props: { title: string; children?: unknown }) {
  return <h1 title={props.title}>{props.children as never}</h1>;
}
""",
    "web/src/lib/uses.ts": """\
import main, { load, twice } from "./api";
import * as everything from "./barrel";
import { renamed, entry } from "./barrel";
import { type Merged, space, Color } from "../types";

everything.accounts.list();
renamed.list();
load("a");
load(1);
main();
entry();
const merged: Merged = { first: 1, second: 2 };
space();
space.inner;
Color.Red + Color.Blue;
const key = renamed["list"]();
const text = "list"; // list in a comment
const template = `list ${renamed.list()} list`;
declare const loose: any;
loose.list();
const { list } = renamed;
list();
twice();
export { merged, key, text, template };
""",
    "web/src/lib/shapes.ts": """\
import type { Account } from "../types";

export class Base {
  run(): void {}
}
export class Derived extends Base {
  run(): void {}
}
export interface Runner {
  run(): void;
}
export class Impl implements Runner {
  run(): void {}
}
export class Unrelated {
  run(): void {}
}

const base: Base = new Derived();
base.run();
new Derived().run();
new Unrelated().run();
declare const either: Base | Unrelated;
either.run();

export function make(display_name: string): Account {
  return { id: "1", display_name };
}
const literal: Account = { id: "2", display_name: "x" };
const { display_name, id: renamedId } = literal;
const mixed: Account | { display_name: number } = { id: "3", display_name: "y" };
const untyped = { display_name: "z" };
type Key = keyof Account;
const key: Key = "display_name";
literal["display_name"];
export { base, display_name, renamedId, mixed, untyped, key };
""",
    "web/src/legacy.js": """\
import { accounts } from "./lib/api";

/**
 * Reads through {@link accounts}; the word list is prose here.
 * @param {import("./types").Account} account
 * @returns {string}
 */
export function legacy(account) {
  accounts.list();
  return account.display_name;
}
""",
    "web/src/common.cts": """\
import shared = require("./shared.cjs");
shared.twice();
""",
    "web/src/shared.cts": """\
function twice(): void {}
export = { twice };
""",
    "web/src/module.mts": """\
import { accounts } from "./lib/api.js";
export const count = accounts.list().length;
""",
    "web/src/ambient.d.ts": """\
import type { Account } from "./types";
declare global {
  interface Window {
    account: Account;
  }
}
""",
    "web/tests/accounts.test.ts": """\
import { accounts } from "../src/lib/api";

accounts.list();
""",
    "web/tests/mocked.test.ts": """\
import { accounts, twice } from "@/lib/api";

declare const vi: { mock(path: string, factory: () => unknown): void; fn(): () => void };

vi.mock("@/lib/api", () => ({
  accounts: { list: async () => [] },
  twice: vi.fn(),
  other: { list: vi.fn() },
}));

accounts.list();
twice();
""",
    "web/scripts/orphan.ts": """\
import { accounts } from "../src/lib/api";

accounts.list();
""",
    "web/src/widget.vue": "<script setup>\nimport { accounts } from './lib/api'\naccounts.list()\n</script>\n",
    "web/src/widget.svelte": "<script>accounts.list()</script>\n",
    "web/src/page.astro": "---\naccounts.list()\n---\n",
    "web/src/notes.mdx": "Call `accounts.list()` here.\n",
    "web/index.html": "<script>accounts.list()</script>\n",
}

# A one-project frontend at the repository root, for the cases that need files of their own.
SMALL: dict[str, str | bytes] = {
    ".stack-intel/config.toml": '[frontend]\nroot = "."\ntsconfig = "tsconfig.json"\n',
    "tsconfig.json": '{ "compilerOptions": { "strict": true, "module": "esnext", "moduleResolution": "bundler", '
    '"noEmit": true, "target": "es2022", "allowJs": true }, "include": ["src"] }\n',
    "src/def.ts": "export function target(): void {}\n",
    "src/use.ts": "import { target } from './def';\ntarget();\n",
}
IMPORT = "import { target } from './def';\n"


def build(root: Path, files: Mapping[str, str | bytes]) -> Path:
    for rel, content in files.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content if isinstance(content, bytes) else content.encode())
    subprocess.run(["git", "init", "-q"], cwd=root, check=True)
    return root.resolve()


@pytest.fixture(scope="module", autouse=True)
def hermetic(tmp_path_factory: pytest.TempPathFactory) -> Iterator[None]:
    """Hermetic git moves ``HOME``, under which the TypeScript install lives, so the cache is pinned first."""
    cache = ts_bridge.cache_dir()
    with pytest.MonkeyPatch.context() as patch:
        hermetic_git(patch, tmp_path_factory.mktemp("home"))
        patch.setenv(ts_bridge.CACHE_ENV, str(cache))
        yield


def asker(root: Path) -> Callable[..., nav.NavAnswer]:
    return answers(AnalysisRuntime(root, ConfigFile.locate(root), []))


def answers(runtime: AnalysisRuntime) -> Callable[..., nav.NavAnswer]:
    def answer(name: str, view: nav.View = "references", **arguments: Any) -> nav.NavAnswer:
        arguments = {"at": None, "file_hint": None, "side": "both", **arguments}
        return runtime.symbol_refs(name, view=view, **arguments)

    return answer


@pytest.fixture(scope="module")
def repo(tmp_path_factory: pytest.TempPathFactory, typescript_toolchain: ts_bridge.Toolchain) -> Path:
    """The fixture frontend. The tests that take it only read it."""
    return build(tmp_path_factory.mktemp("frontend") / "repo", FILES)


@pytest.fixture(scope="module")
def ask(repo: Path) -> Callable[..., nav.NavAnswer]:
    return asker(repo)


@pytest.fixture
def fresh(tmp_path: Path, typescript_toolchain: ts_bridge.Toolchain) -> Callable[..., Path]:
    """Builds a repository of its own: ``SMALL`` with the given files, or the files given as ``base``."""

    def make(files: Mapping[str, str | bytes] = {}, base: Mapping[str, str | bytes] = SMALL) -> Path:
        return build(tmp_path / "repo", {**base, **files})

    return make


@pytest.fixture(params=[True, False], ids=["kept", "not-kept"])
def facts_kept(
    request: pytest.FixtureRequest, typescript_toolchain: ts_bridge.Toolchain, monkeypatch: pytest.MonkeyPatch
) -> bool:
    """Whether TypeScript facts outlive the process (`FactsCache.keeps`), whichever TypeScript this run found:
    kept, as the helper's own pinned install's are, or not, as those of one `STACK_INTEL_TYPESCRIPT_DIR` names.
    """
    if not request.param:
        monkeypatch.setenv(ts_bridge.TS_DIR_ENV, str(typescript_toolchain.typescript_dir))
        return False
    real = ts_bridge.find_toolchain

    def pinned(*arguments: Any, **keywords: Any) -> ts_bridge.Toolchain:
        found = real(*arguments, **keywords)
        return dataclasses.replace(
            found, typescript_source="helper", lockfile_typescript_version=found.typescript_version
        )

    monkeypatch.setattr(ts_bridge, "find_toolchain", pinned)
    return True


INDEX_FIX = {
    True: "run `stack-intel dump symbols {name} --side frontend` once: it reads the TypeScript files without a "
    "deadline and keeps what it read for every later call",
    False: 'call `symbol_resolve` with name "{name}" and side "frontend" once on this server: it reads the '
    "TypeScript files without a deadline and the server keeps what it read (this toolchain's facts are not kept "
    "between processes)",
}


TARGET = nav.Candidate("src/def.ts", 1, "function", "module", None, "export function target(): void")


def direct(root: Path, toolchain: ts_bridge.Toolchain, name: str = "target", **arguments: Any) -> nav.NavAnswer:
    """``nav_ts.navigate`` over a ``SMALL`` repository, with the toolchain given."""
    visible = set(
        subprocess.run(["git", "ls-files", "-co"], cwd=root, capture_output=True, text=True, check=True).stdout.split()
    )
    arguments = {"toolchain": toolchain, "frontend_root": ".", "tsconfig": "tsconfig.json", **arguments}
    return nav_ts.navigate(root, name, [TARGET], [], visible, **arguments)


def tamper(
    monkeypatch: pytest.MonkeyPatch,
    change: Callable[[dict[str, object]], dict[str, object]] = lambda response: response,
) -> list[dict[str, Any]]:
    """Put ``change`` between the helper's ``nav`` answer and its reader. Returns the requests made."""
    real = ts_bridge.run_helper
    requests: list[dict[str, object]] = []

    def run(
        toolchain: ts_bridge.Toolchain, mode: ts_bridge.HelperMode, request: dict[str, object], **arguments: Any
    ) -> dict[str, object]:
        if mode != "nav":
            return real(toolchain, mode, request, **arguments)
        requests.append({**request, "timeout_s": arguments["timeout_s"]})
        return change(real(toolchain, "nav", request, **arguments))

    monkeypatch.setattr(ts_bridge, "run_helper", run)
    return requests


def lines(sites: tuple[nav.Site, ...]) -> Sites:
    return {(site.file, site.line) for site in sites}


def places(sites: tuple[nav.Site, ...]) -> list[tuple[str, int, int]]:
    return [(site.file, site.line, site.column) for site in sites]


def residual(answer: nav.NavAnswer, status: str, reason: str) -> list[tuple[str, int, int]]:
    return [
        (site.file, site.line, site.column)
        for r in answer.residuals
        if (r.status, r.reason) == (status, reason)
        for site in r.sites
    ]


def reasons(answer: nav.NavAnswer) -> dict[str, int]:
    return {r.reason: len(r.sites) for r in answer.residuals}


def settled(root: Path) -> Path:
    """The repository with every file older than the racy window, so that the fact store keeps
    what is read from it (`code_paths.is_racy`).
    """
    old = time.time() - 60
    for path in root.rglob("*"):
        if path.is_file() and ".git" not in path.relative_to(root).parts:
            os.utime(path, (old, old))
    return root


def text_of(answer: nav.NavAnswer, limit: int | None = nav.DEFAULT_FILES, budget: int | None = None) -> str:
    return presenters.navigation(queries.symbol_refs(answer, limit=limit), budget=budget).text


def complete(answer: nav.NavAnswer) -> bool:
    return queries.symbol_refs(answer, limit=None).analysis["complete"]


def within(seconds: float, call: Callable[[], Any]) -> Any:
    """``call()`` in a daemon thread, so that a call that never returns fails the test after
    ``seconds`` instead of hanging it.
    """
    returned: list[Any] = []
    raised: list[BaseException] = []

    def run() -> None:
        try:
            returned.append(call())
        except BaseException as exc:  # noqa: BLE001 -- raised again in the test's thread
            raised.append(exc)

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    thread.join(seconds)
    assert not thread.is_alive(), f"the call had not returned after {seconds:g} s"
    if raised:
        raise raised[0]
    return returned[0]


def children() -> list[int]:
    listed = subprocess.run(
        ["pgrep", "-P", str(os.getpid())], capture_output=True, text=True, check=False
    ).stdout.split()
    return sorted(int(pid) for pid in listed)


LIST_PROVEN = [
    ("web/src/legacy.js", 9, 12),  # a JavaScript file the project allows
    ("web/src/lib/uses.ts", 6, 21),  # through `export *` and a namespace import
    ("web/src/lib/uses.ts", 7, 9),  # through a re-export under another name
    ("web/src/lib/uses.ts", 16, 22),  # renamed["list"]: a string the compiler lists as the member
    ("web/src/lib/uses.ts", 18, 34),  # inside a template's substitution
    ("web/src/lib/uses.ts", 21, 9),  # const { list } = renamed
    ("web/src/module.mts", 2, 31),
    ("web/src/pages/accounts.tsx", 6, 39),  # through `import { accounts as accountsApi }` and a path alias
    ("web/src/pages/accounts.tsx", 8, 37),
    ("web/tests/accounts.test.ts", 3, 10),  # a file only the test project holds
    ("web/tests/mocked.test.ts", 11, 10),
]
# Every whole word `list` of the fixture: what a failure lists.
LIST_WORDS = 28


def test_a_frontend_without_a_tsconfig_opens_no_project(tmp_path: Path) -> None:
    visible = ["web/tsconfig.json", "web/tsconfig.app.json"]
    assert nav_ts.config_files("web/tsconfig.app.json", visible) == [
        "web/tsconfig.app.json",
        "web/tsconfig.json",
    ]
    assert nav_ts.config_files(None, visible) == []


def test_a_member_through_aliases_re_exports_and_every_kind_of_file(ask: Callable[..., nav.NavAnswer]) -> None:
    answer = ask("accounts.list")
    assert answer.status == "proven"
    assert answer.engine.startswith("typescript 7.")
    assert answer.target is not None
    assert (answer.target.file, answer.target.line, answer.target.column) == ("web/src/lib/api.ts", 4, 3)
    assert (answer.target.name, answer.target.header) == ("accounts.list", "list(): Account[]")
    assert places(answer.sites) == LIST_PROVEN
    assert [site.in_string for site in answer.sites].count(True) == 1
    assert {site.role for site in answer.sites if site.file.startswith("web/tests/")} == {"tests"}
    assert residual(answer, "not_proven", "unknown_receiver") == [("web/src/lib/uses.ts", 20, 7)]
    assert residual(answer, "other_definition", "another_definition") == [
        ("web/src/lib/uses.ts", 22, 1),  # the local `list` the destructuring declares
        ("web/tests/mocked.test.ts", 8, 12),
    ]
    assert answer.identifier_sites == 21
    assert answer.comments == 2
    assert nav.counts_add_up(answer)
    assert not complete(answer)


def test_a_module_mock_is_a_stand_in_and_never_a_reference(ask: Callable[..., nav.NavAnswer]) -> None:
    answer = ask("accounts.list")
    assert residual(answer, "not_proven", "module_mock") == [("web/tests/mocked.test.ts", 6, 15)]
    assert ("web/tests/mocked.test.ts", 6) not in lines(answer.sites)
    text = text_of(answer, limit=None)
    assert "not proven: 1 site in 1 file that replace the module with a mock (stand-ins for `list`):" in text
    # Asked by a use, the stand-in is still the factory's `accounts.list` alone: `other.list` is another member.
    by_use = ask("list", at="web/src/lib/uses.ts:7")
    assert residual(by_use, "not_proven", "module_mock") == [("web/tests/mocked.test.ts", 6, 15)]
    assert ("web/tests/mocked.test.ts", 8, 12) in residual(by_use, "other_definition", "another_definition")
    assert residual(ask("accounts"), "not_proven", "module_mock") == [("web/tests/mocked.test.ts", 6, 3)]


def test_a_member_of_a_mock_factory_is_no_second_definition_of_the_modules_own(
    ask: Callable[..., nav.NavAnswer],
) -> None:
    """The index holds `list: async () => []` of the factory as a definition of `accounts.list`."""
    answer = ask("accounts.list")
    assert answer.status == "proven"
    assert answer.target is not None
    assert answer.target.file == "web/src/lib/api.ts"
    # at= still reaches the stand-in.
    stand_in = ask("accounts.list", at="web/tests/mocked.test.ts:6")
    assert stand_in.target is not None
    assert stand_in.target.file == "web/tests/mocked.test.ts"
    assert stand_in.sites == ()
    assert ("accounts.list web/src/lib/api.ts:4", 10) in stand_in.residuals[1].owners


def test_a_word_in_a_string_a_template_jsx_text_or_a_comment_is_no_identifier(
    ask: Callable[..., nav.NavAnswer],
) -> None:
    answer = ask("accounts.list")
    assert residual(answer, "not_proven", "string") == [
        ("web/src/lib/uses.ts", 17, 15),  # "list"
        ("web/src/lib/uses.ts", 18, 19),  # `list ${…} list`
        ("web/src/lib/uses.ts", 18, 42),
        ("web/src/pages/accounts.tsx", 11, 7),  # JSX text
    ]
    assert "2 comments mention it" in text_of(answer)  # a line comment and JSDoc prose
    header = ask("PageHeader")
    assert residual(header, "not_proven", "string") == [("web/src/pages/accounts.tsx", 16, 47)]  # title="PageHeader"
    # A string literal type and an element access with the property's name are the property; a
    # string that only equals it is a mention.
    member = ask("Account.display_name")
    assert ("web/src/lib/shapes.ts", 35, 10) in places(member.sites)
    assert residual(member, "not_proven", "string") == [("web/src/lib/shapes.ts", 34, 19)]
    # `{@link accounts}` in JSDoc is a reference; `@param {import("./types").Account}` a use of the type.
    assert ("web/src/legacy.js", 4, 25) in places(ask("accounts").sites)
    assert ("web/src/legacy.js", 5, 30) in places(ask("Account").sites)


def test_files_no_project_includes_and_kinds_the_compiler_does_not_read_are_not_checked(
    ask: Callable[..., nav.NavAnswer],
) -> None:
    answer = ask("accounts.list")
    assert residual(answer, "not_checked", "no_project") == [("web/scripts/orphan.ts", 3, 10)]
    assert residual(answer, "not_checked", "unsupported_file") == [
        ("web/index.html", 1, 18),
        ("web/src/notes.mdx", 1, 16),
        ("web/src/page.astro", 2, 10),
        ("web/src/widget.svelte", 1, 18),
        ("web/src/widget.vue", 3, 10),
    ]
    text = text_of(answer, limit=None)
    assert "not checked: 1 site in 1 file no tsconfig project includes:\n    web/scripts/orphan.ts: 3\n" in text
    assert "not checked: 5 sites in 5 files the engine does not read (.vue, .svelte, .astro, .mdx, HTML):" in text
    assert not complete(answer)


def test_an_interface_property_the_index_does_not_hold(ask: Callable[..., nav.NavAnswer]) -> None:
    answer = ask("Account.display_name")
    assert answer.status == "proven"
    assert answer.target is not None
    assert (answer.target.name, answer.target.file, answer.target.line) == (
        "Account.display_name",
        "web/src/types.ts",
        3,
    )
    assert places(answer.sites) == [
        ("web/src/legacy.js", 10, 18),  # typed by JSDoc
        ("web/src/lib/api.ts", 8, 18),  # a property of a returned object literal
        ("web/src/lib/shapes.ts", 27, 21),  # shorthand: { id, display_name }
        ("web/src/lib/shapes.ts", 29, 37),
        ("web/src/lib/shapes.ts", 30, 9),  # const { display_name } = literal
        ("web/src/lib/shapes.ts", 35, 10),
        ("web/src/pages/accounts.tsx", 7, 39),  # rows.map((row) => row.display_name)
    ]
    # Typed `Account | { display_name: number }`: one of two definitions.
    assert residual(answer, "not_proven", "several_definitions") == [("web/src/lib/shapes.ts", 31, 62)]
    assert lines(next(r for r in answer.residuals if r.reason == "another_definition").sites) == {
        ("web/src/lib/shapes.ts", 26),  # a parameter of the same name
        ("web/src/lib/shapes.ts", 31),  # the other member of the union's type
        ("web/src/lib/shapes.ts", 32),  # an untyped object
        ("web/src/lib/shapes.ts", 36),  # the local the destructuring declared
    }
    assert answer.identifier_sites == 12
    assert nav.counts_add_up(answer)
    # at= may name the line of the owner.
    by_owner = ask("Account.display_name", at="web/src/types.ts:1")
    assert by_owner.target == answer.target
    assert by_owner.sites == answer.sites
    # A word some file spells is asked of the checker; a word no file spells starts no helper.
    assert "`Account` has no member `list`" in ask("Account.list", side="frontend").detail
    assert ask("Account.nope").status == "not_found"


def test_a_component_in_jsx(ask: Callable[..., nav.NavAnswer]) -> None:
    answer = ask("PageHeader")
    assert answer.target is not None
    assert answer.target.kind == "component"
    assert places(answer.sites) == [
        ("web/src/pages/accounts.tsx", 3, 10),
        ("web/src/pages/accounts.tsx", 10, 6),
        ("web/src/pages/accounts.tsx", 12, 7),  # the closing tag
        ("web/src/pages/accounts.tsx", 16, 29),
    ]
    assert answer.sites[0].role == "imports"
    assert nav.counts_add_up(answer)
    callers = ask("PageHeader", "callers")
    assert [(c.name, c.file, c.line, c.lines) for c in callers.callers] == [
        ("AccountsPage", "web/src/pages/accounts.tsx", 5, (10,)),
        ("Short", "web/src/pages/accounts.tsx", 16, (16,)),
    ]
    # The import and the closing tag are references and no calls.
    assert callers.not_calls == 2
    assert nav.counts_add_up(callers)
    assert "2 callers, 2 call sites" in text_of(callers)


def test_callers_name_the_enclosing_function_and_keep_the_count(ask: Callable[..., nav.NavAnswer]) -> None:
    answer = ask("accounts.list", "callers")
    assert [(c.name, c.file, c.lines) for c in answer.callers] == [
        ("legacy", "web/src/legacy.js", (9,)),
        ("<module>", "web/src/lib/uses.ts", (6, 7, 16, 18)),
        ("<module>", "web/src/module.mts", (2,)),
        ("AccountsPage", "web/src/pages/accounts.tsx", (6,)),
        ("queryFn", "web/src/pages/accounts.tsx", (8,)),
        ("<module>", "web/tests/accounts.test.ts", (3,)),
        ("<module>", "web/tests/mocked.test.ts", (11,)),
    ]
    assert answer.not_calls == 1  # const { list } = renamed
    assert sum(len(c.lines) for c in answer.callers) + answer.not_calls == len(answer.sites)
    assert answer.identifier_sites == 21
    assert nav.counts_add_up(answer)
    assert not complete(answer)
    text = text_of(answer)
    assert "7 callers, 10 call sites" in text
    assert "11 references in 6 files, 1 of them not calls" in text
    assert "not checked: 1 site in 1 file no tsconfig project includes" in text


def test_members_of_the_same_name_in_subclasses_and_implementers_are_possible_overrides(
    ask: Callable[..., nav.NavAnswer],
) -> None:
    answer = ask("Base.run")
    assert places(answer.sites) == [("web/src/lib/shapes.ts", 20, 6)]
    assert residual(answer, "other_definition", "possible_override") == [
        ("web/src/lib/shapes.ts", 7, 3),  # Derived.run
        ("web/src/lib/shapes.ts", 21, 15),  # new Derived().run()
    ]
    (overrides,) = (r for r in answer.residuals if r.reason == "possible_override")
    assert overrides.owners == (("Derived.run web/src/lib/shapes.ts:7 (overrides or implements it)", 2),)
    assert lines((r for r in answer.residuals if r.reason == "another_definition").__next__().sites) == {
        ("web/src/lib/shapes.ts", 10),
        ("web/src/lib/shapes.ts", 13),
        ("web/src/lib/shapes.ts", 16),
        ("web/src/lib/shapes.ts", 22),
    }
    # Typed `Base | Unrelated`.
    assert residual(answer, "not_proven", "several_definitions") == [("web/src/lib/shapes.ts", 24, 8)]
    assert nav.counts_add_up(answer)
    assert not complete(answer)
    assert "possible overrides: 2 sites of `run` in other classes" in text_of(answer)
    implemented = ask("Runner.run")
    assert residual(implemented, "other_definition", "possible_override") == [("web/src/lib/shapes.ts", 13, 3)]
    assert implemented.sites == ()
    assert nav.counts_add_up(implemented)


@pytest.mark.parametrize(
    ("name", "definition", "sites"),
    [
        # Two overload signatures and the implementation.
        ("load", 16, [("api.ts", 14), ("api.ts", 15), ("uses.ts", 1), ("uses.ts", 8), ("uses.ts", 9)]),
        ("Merged", 6, [("uses.ts", 4), ("uses.ts", 12), ("types.ts", 9)]),
        ("space", 13, [("uses.ts", 4), ("uses.ts", 13), ("uses.ts", 14), ("types.ts", 14)]),
        ("Color", 18, [("uses.ts", 4), ("uses.ts", 15), ("uses.ts", 15), ("types.ts", 21)]),
    ],
)
def test_overloads_and_merged_declarations_are_one_definition(
    ask: Callable[..., nav.NavAnswer], name: str, definition: int, sites: list[tuple[str, int]]
) -> None:
    answer = ask(name)
    assert answer.status == "proven"
    assert answer.target is not None
    assert answer.target.line == definition
    assert sorted((Path(site.file).name, site.line) for site in answer.sites) == sorted(sites)
    assert answer.residuals == ()
    assert nav.counts_add_up(answer)
    assert complete(answer)


def test_two_unrelated_definitions_are_ambiguous_until_at_or_file_hint_picks_one(
    ask: Callable[..., nav.NavAnswer],
) -> None:
    answer = ask("twice")
    assert answer.status == "ambiguous"
    assert answer.sites == ()
    assert {(c.file, c.line) for c in answer.candidates} == {("web/src/shared.cts", 1), ("web/src/lib/api.ts", 20)}
    assert "'twice' has 2 definitions; pass at=" in text_of(answer)
    hinted = ask("twice", file_hint="lib/api.ts")
    assert hinted.target is not None
    assert (hinted.target.file, hinted.target.line) == ("web/src/lib/api.ts", 20)
    assert lines(hinted.sites) == {
        ("web/src/lib/uses.ts", 1),
        ("web/src/lib/uses.ts", 23),
        ("web/tests/mocked.test.ts", 1),
        ("web/tests/mocked.test.ts", 12),
    }
    assert residual(hinted, "not_proven", "module_mock") == [("web/tests/mocked.test.ts", 7, 3)]


def test_export_equals_and_import_require(ask: Callable[..., nav.NavAnswer]) -> None:
    answer = ask("twice", at="web/src/shared.cts:1")
    assert answer.target is not None
    assert (answer.target.file, answer.target.line) == ("web/src/shared.cts", 1)
    assert places(answer.sites) == [("web/src/shared.cts", 2, 12)]  # export = { twice }
    # `shared.twice()` reads the exported object's property, which a rename of the function keeps.
    (others,) = answer.residuals
    assert (others.status, others.reason) == ("other_definition", "another_definition")
    assert ("twice web/src/shared.cts:2", 1) in others.owners
    assert nav.counts_add_up(answer)


def test_a_default_export_and_the_names_it_is_imported_under(ask: Callable[..., nav.NavAnswer]) -> None:
    answer = ask("main")
    assert [(Path(s.file).name, s.line, s.alias) for s in answer.sites] == [
        ("barrel.ts", 3, "default"),
        ("barrel.ts", 3, "entry"),
        ("uses.ts", 1, ""),
        ("uses.ts", 3, "entry"),
        ("uses.ts", 10, ""),
        ("uses.ts", 11, "entry"),
    ]
    # Every identifier of a name the file has it under is counted with the name's own.
    assert answer.identifier_sites == 7 == answer.proven_identifiers
    assert nav.counts_add_up(answer)
    assert "  under another name: 4 sites: entry (3), default (1)" in text_of(answer)
    renamed = ask("accounts")
    assert {site.alias for site in renamed.sites} == {"", "renamed", "accountsApi"}
    assert ("web/src/pages/accounts.tsx", 6, 27) in places(renamed.sites)
    assert nav.counts_add_up(renamed)


def test_a_type_through_type_only_imports_jsdoc_and_a_declaration_file(ask: Callable[..., nav.NavAnswer]) -> None:
    answer = ask("Account")
    assert answer.target is not None
    assert answer.target.kind == "interface"
    assert len(answer.sites) == 13
    assert len({site.file for site in answer.sites}) == 5
    assert {("web/src/ambient.d.ts", 4), ("web/src/legacy.js", 5), ("web/src/lib/api.ts", 1)} <= lines(answer.sites)
    assert answer.residuals == ()
    assert complete(answer)


def test_at_names_the_definition_found_there_before_any_preference(ask: Callable[..., nav.NavAnswer]) -> None:
    by_use = ask("list", at="web/src/lib/uses.ts:7")
    assert by_use.target is not None
    assert by_use.target.name == "accounts.list"
    assert (by_use.target.file, by_use.target.line) == ("web/src/lib/api.ts", 4)
    assert places(by_use.sites) == LIST_PROVEN
    # On line 22 `list` is the local the destructuring declared, and the header says so.
    local = ask("accounts.list", at="web/src/lib/uses.ts:22")
    assert local.target is not None
    assert (local.target.file, local.target.line) == ("web/src/lib/uses.ts", 21)
    assert local.target.header == "const { list } = renamed"
    assert places(local.sites) == [("web/src/lib/uses.ts", 22, 1)]
    # The member's sites are in the compiler's rename set of the local, and are not the local.
    assert len(residual(local, "not_proven", "unconfirmed")) == 10
    assert nav.counts_add_up(local)
    assert "is not path:line" in ask("list", at="web/src/lib/uses.ts").detail


def test_an_at_where_the_name_is_not_written_starts_no_helper(
    ask: Callable[..., nav.NavAnswer], monkeypatch: pytest.MonkeyPatch
) -> None:
    requests = tamper(monkeypatch)
    for place in ("web/src/lib/uses.ts:1", "web/src/widget.vue:1", "web/nowhere.ts:1"):
        nowhere = ask("list", at=place)
        assert nowhere.status == "not_found"
        assert nowhere.detail == f"`list` is not written on {place}"
    # Written there, and in a kind of file no engine reads.
    assert "is a kind of file the engine does not read" in ask("list", at="web/src/widget.vue:3").detail
    assert requests == []


def test_at_wins_over_a_file_hint(ask: Callable[..., nav.NavAnswer]) -> None:
    # at= wins over a file_hint that names another definition.
    both = ask("twice", at="web/src/shared.cts:1", file_hint="lib/api.ts")
    assert both.target is not None
    assert both.target.file == "web/src/shared.cts"


def test_a_name_nothing_defines(ask: Callable[..., nav.NavAnswer]) -> None:
    answer = ask("no_such_name")
    assert answer.status == "not_found"
    assert text_of(answer) == "No definition of 'no_such_name' found."
    assert ask("accounts.list", side="backend").status == "not_found"


@pytest.mark.usefixtures("ctime_follows_mtime")
def test_a_name_python_and_typescript_both_define_is_ambiguous_until_a_side_is_named(
    fresh: Callable[..., Path], facts_kept: bool
) -> None:
    root = settled(fresh({"tool.py": "def target():\n    return 1\n\n\ntarget()\n"}))
    server = runtime_of(root)
    # Python answers, and TypeScript is taken only as far as its index is built: here, not at all.
    cold = refs(server, "target")
    assert cold.status == "proven"
    assert cold.engine.startswith("ty ")
    assert not complete(cold)
    (note,) = cold.unchecked
    assert note == (
        "TypeScript: its index is not built for 2 of the 2 files that spell `target`. Fix: "
        + INDEX_FIX[facts_kept].format(name="target")
    )
    if facts_kept:
        # The command the note names keeps what it reads where the next process finds it.
        assert cli.main(["dump", "symbols", "--repo-root", str(root), "target", "--side", "frontend"]) == 0
        fact_store.close_shared()

        def process() -> Callable[..., nav.NavAnswer]:
            return asker(root)
    else:
        # The call the note names reads into this server alone: the next process starts from nothing.
        server.resolve_symbol("target", side="frontend", kind=None, file_hint=None)
        assert refs(runtime_of(root), "target").unchecked == (note,)

        def process() -> Callable[..., nav.NavAnswer]:
            return answers(server)

    ask = process()
    both = ask("target")
    assert both.status == "ambiguous"
    assert both.unchecked == ()
    # A file the index has not read yet may hold a third definition: the answer says so.
    (root / "src" / "more.ts").write_text("export const more = 'target';\n", encoding="utf-8")
    more = process()("target")
    assert more.status == "ambiguous"
    assert len(more.candidates) == 2
    assert more.unchecked == (note.replace("2 of the 2", "1 of the 3"),)
    assert f"not checked: {note.replace('2 of the 2', '1 of the 3')}" in text_of(more)
    assert {c.file for c in both.candidates} == {"tool.py", "src/def.ts"}
    assert ask("target", side="frontend").engine.startswith("typescript")
    assert ask("target", side="backend").engine.startswith("ty ")
    assert ask("target", at="src/def.ts:1").engine.startswith("typescript")
    assert ask("target", file_hint="tool.py").engine.startswith("ty ")


def test_a_file_that_starts_with_two_byte_order_marks_is_proven(fresh: Callable[..., Path]) -> None:
    root = fresh({"src/marks.ts": b"\xef\xbb\xbf\xef\xbb\xbfexport function marked() {}\nmarked();\n"})
    answer = asker(root)("marked")
    assert answer.status == "proven"
    assert lines(answer.sites) == {("src/marks.ts", 2)}


@pytest.mark.os_dependent
def test_a_file_with_a_syntax_error_unreadable_bytes_or_behind_a_link_is_not_checked(
    fresh: Callable[..., Path],
) -> None:
    root = fresh(
        {
            "src/broken.ts": IMPORT + "function (:\ntarget();\n",
            "src/latin.ts": IMPORT.encode() + b"// caf\xe9\ntarget();\n",
            "src/utf16.ts": (IMPORT + "target();\n").encode("utf-16"),
            "src/locked.ts": IMPORT + "target();\n",
        }
    )
    (root / "src" / "linked.ts").symlink_to("use.ts")
    (root / "src" / "locked.ts").chmod(0)
    try:
        answer = asker(root)("target")
    finally:
        (root / "src" / "locked.ts").chmod(0o644)
    assert answer.status == "proven"
    assert lines(answer.sites) == {("src/use.ts", 1), ("src/use.ts", 2)}
    assert lines(tuple(site for r in answer.residuals if r.reason == "syntax_error" for site in r.sites)) == {
        ("src/broken.ts", 1),
        ("src/broken.ts", 3),
    }
    assert residual(answer, "not_checked", "encoding") == [
        ("src/latin.ts", 1, 10),
        ("src/latin.ts", 3, 1),
        ("src/utf16.ts", 1, 10),
        ("src/utf16.ts", 2, 1),
    ]
    assert residual(answer, "not_checked", "symlink") == [("src/linked.ts", 1, 10), ("src/linked.ts", 2, 1)]
    assert answer.unread == ("src/locked.ts",)
    assert nav.counts_add_up(answer)
    assert not complete(answer)
    text = text_of(answer, limit=None)
    assert "not checked: 1 file could not be read: src/locked.ts" in text
    for reason in ("with a syntax error", "not in UTF-8", "symbolic links"):
        assert reason in text, text


# Each cut-off sequence is counted differently by the compiler's own decoder, so what follows would not fit.
_SHIFTING = b"// " + b"\xe2\x82" * 20 + b"\n"
_BAD = "export function bad() { return s; }\nbad();\n"
_UNPROVEN = {
    "invalid-bytes": (b'const s = "\xc3\x28"; ', "src/bad.ts", "is not in UTF-8"),
    # The compiler counts a cut-off sequence its own way, which moved the definition off its line.
    "cut-off-sequences-above": (b'const s = "\xe2\x82\xe2\x82";\n', "src/bad.ts", "is not in UTF-8"),
    "gbk-above": ("// \u4e2d\u6587\nconst s = 1;\n".encode("gbk"), "src/bad.ts", "is not in UTF-8"),
    "asked-inside": (b'const s = "\xc3\x28";\n', "src/bad.ts:3", "is not in UTF-8"),
    "syntax-error": (b"const s = 1; function (:\n", "src/bad.ts", "has a syntax error"),
}


@pytest.mark.parametrize("name", _UNPROVEN)
def test_a_definition_in_a_file_nothing_is_proven_in_says_why(fresh: Callable[..., Path], name: str) -> None:
    above, asked, why = _UNPROVEN[name]
    root = fresh({"src/bad.ts": above + _BAD.encode()})
    ask = asker(root)
    answer = ask("bad", at=asked) if ":" in asked else ask("bad")
    assert answer.status == "not_proven"
    assert answer.detail == f"src/bad.ts {why}, so nothing in it is proven"


def test_a_line_written_in_a_utf_16_file_is_not_called_unwritten(fresh: Callable[..., Path]) -> None:
    answer = asker(fresh({"src/bad.ts": _BAD.encode("utf-16")}))("bad", at="src/bad.ts:1")
    assert (answer.status, answer.detail) == ("not_proven", "src/bad.ts is not in UTF-8, so nothing in it is proven")


@pytest.mark.parametrize("name", ["src/App.vue", "src/page.html"])
def test_a_line_of_a_file_the_engine_does_not_read_is_not_called_unwritten(
    fresh: Callable[..., Path], name: str
) -> None:
    root = fresh({name: "<script>\nfunction bad() {}\nbad();\n</script>\n"})
    ask = asker(root)
    answer = ask("bad", at=f"{name}:2")
    assert (answer.status, answer.detail) == (
        "not_found",
        (
            f"`bad` on {name}:2 is not searched: {name} is a kind of file the engine does not read; "
            "give at= a line of a Python or TypeScript file"
        ),
    )
    assert ask("bad", at=f"{name}:4").detail == f"`bad` is not written on {name}:4"


@pytest.mark.os_dependent
def test_a_definition_asked_for_through_a_link_says_why(fresh: Callable[..., Path]) -> None:
    root = fresh({"src/bad.ts": _BAD})
    (root / "src" / "linked.ts").symlink_to("bad.ts")
    answer = asker(root)("bad", at="src/linked.ts:1")
    assert answer.status == "not_proven"
    assert answer.detail == "src/linked.ts is a symbolic link, so nothing in it is proven"


# The file that names the owner spells nothing of the method, and the compiler reads it all the same.
_OWNER_UNSPELLED: dict[str, str | bytes] = {
    "src/base.ts": "export class Base { save(): void {} }\n",
    "src/own.ts": _SHIFTING * 3 + b"import { Base } from './base';\nexport class Own extends Base {}\n",
    "src/go.ts": "import { Own } from './own';\nnew Own().save();\n",
}


def test_an_owner_declared_in_another_encoding_that_never_spells_the_method(fresh: Callable[..., Path]) -> None:
    root = fresh(_OWNER_UNSPELLED)
    answer = asker(root)("Own.save")
    assert (answer.status, places(answer.sites)) == ("proven", [("src/go.ts", 2, 11)])
    runtime = AnalysisRuntime(root, ConfigFile.locate(root), [])
    answers = runtime.consumers([nav_ts.Definition("Base.save", "src/base.ts", 1)])
    assert isinstance(answers, list)
    (batched,) = answers
    assert (batched.status, places(batched.sites)) == ("proven", [("src/go.ts", 2, 11)])


def test_another_name_given_in_a_file_in_another_encoding_is_listed_unchecked(fresh: Callable[..., Path]) -> None:
    other = b"// \xe9\nimport { target as made } from './def';\nmade();\n"
    answer = asker(fresh({"src/other.ts": other}))("target")
    assert answer.status == "proven"
    assert places(answer.sites) == [("src/use.ts", 1, 10), ("src/use.ts", 2, 1)]
    assert residual(answer, "not_checked", "encoding") == [
        ("src/other.ts", 2, 10),
        ("src/other.ts", 2, 20),
        ("src/other.ts", 3, 1),
    ]


def test_a_type_from_a_package_is_proven_with_node_modules_and_said_to_be_missing_without(
    fresh: Callable[..., Path],
) -> None:
    files = {
        ".gitignore": "node_modules/\n",
        "package.json": '{ "name": "app", "private": true, "dependencies": { "query": "1.0.0" } }\n',
        "src/def.ts": "export const accounts = { target(): number[] { return []; } };\n",
        "src/use.ts": "import { useQuery } from 'query';\nimport { accounts } from './def';\n"
        "export const total = useQuery(() => accounts).data.target().length;\n",
    }
    root = fresh(files)
    ask = asker(root)
    without = ask("accounts.target")
    assert without.status == "proven"
    assert without.sites == ()
    assert residual(without, "not_proven", "unknown_receiver") == [("src/use.ts", 3, 52)]
    assert len(without.unchecked) == 1
    assert "are not installed (no node_modules)" in without.unchecked[0]
    assert "not checked: the packages package.json names are not installed" in text_of(without)
    assert not complete(without)
    # The note alone makes an answer incomplete.
    whole = ask("accounts")
    assert whole.residuals == ()
    assert len(whole.sites) == 2
    assert whole.unchecked
    assert not complete(whole)

    package = root / "node_modules" / "query"
    package.mkdir(parents=True)
    (package / "package.json").write_text('{ "name": "query", "version": "1.0.0", "types": "index.d.ts" }\n')
    (package / "index.d.ts").write_text("export declare function useQuery<T>(read: () => T): { data: T };\n")
    installed = ask("accounts.target")
    assert places(installed.sites) == [("src/use.ts", 3, 52)]
    assert installed.residuals == ()
    assert installed.unchecked == ()
    assert complete(installed)


def test_references_in_files_git_does_not_list_are_counted_once_and_not_listed(fresh: Callable[..., Path]) -> None:
    generated = "import { target, target as made } from '../def';\ntarget();\nmade();\n"
    root = fresh(
        {
            ".gitignore": "src/generated/\n",
            "src/generated/client.ts": generated,
            # A second project that holds the same files lists the same sites.
            "tsconfig.test.json": SMALL["tsconfig.json"],
        }
    )
    answer = asker(root)("target")
    assert places(answer.sites) == [("src/use.ts", 1, 10), ("src/use.ts", 2, 1)]
    assert answer.unlisted == 5
    assert nav.counts_add_up(answer)
    assert "5 more sites in files git does not list" in text_of(answer)


def test_references_outside_the_repository_are_counted_once(fresh: Callable[..., Path], tmp_path: Path) -> None:
    config = str(SMALL["tsconfig.json"]).replace('["src"]', '["src", "../outside"]')
    root = fresh({"tsconfig.json": config, "tsconfig.test.json": config})
    (tmp_path / "outside").mkdir()
    (tmp_path / "outside" / "far.ts").write_text("import { target } from '../repo/src/def';\ntarget();\n")
    answer = asker(root)("target")
    assert len(answer.sites) == 2
    assert answer.unlisted == 2
    assert nav.counts_add_up(answer)


def test_a_definition_in_an_installed_package_is_outside_the_repository(fresh: Callable[..., Path]) -> None:
    root = fresh({".gitignore": "node_modules/\n", "src/other.ts": "import { target } from 'pkg';\ntarget();\n"})
    package = root / "node_modules" / "pkg"
    package.mkdir(parents=True)
    (package / "package.json").write_text('{ "name": "pkg", "version": "1.0.0", "types": "index.d.ts" }\n')
    (package / "index.d.ts").write_text("export declare function target(): void;\n")
    answer = asker(root)("target")
    (others,) = answer.residuals
    assert (others.reason, others.owners) == ("another_definition", (("outside the repository", 2),))
    assert lines(others.sites) == {("src/other.ts", 1), ("src/other.ts", 2)}
    assert answer.unlisted == 0


def test_an_edit_on_disk_changes_the_next_answer(fresh: Callable[..., Path]) -> None:
    root = fresh()
    ask = asker(root)
    assert len(ask("target").sites) == 2
    (root / "src" / "more.ts").write_text(IMPORT + "target();\ntarget();\n", encoding="utf-8")
    assert len(ask("target").sites) == 5
    (root / "src" / "use.ts").write_text("export {};\n", encoding="utf-8")
    assert lines(ask("target").sites) == {("src/more.ts", 1), ("src/more.ts", 2), ("src/more.ts", 3)}


SEPARATED = "/* a\u2028b */ const s = `\u2028`; target();\n"
ASTRAL = "const s = '\U0001f600'; /* \U0001d4b3 */ target();\n"

POSITIONS: dict[str, tuple[bytes, tuple[int, int]]] = {
    "byte-order-mark": (b"\xef\xbb\xbf" + (IMPORT + "target();\n").encode(), (2, 1)),
    "carriage-returns": ((IMPORT + "// target\ntarget();\n").replace("\n", "\r").encode(), (3, 1)),
    "crlf": ((IMPORT + "const s = 'x';\ntarget();\n").replace("\n", "\r\n").encode(), (3, 1)),
    # Columns count characters, where the compiler counts UTF-16 units.
    "astral": ((IMPORT + ASTRAL).encode(), (2, ASTRAL.index("target") + 1)),
    "escaped": ((IMPORT + "t\\u0061rget();\n").encode(), (2, 1)),
    "no-break-space": ((IMPORT + "\u00a0target();\n").encode(), (2, 2)),
    # U+2028 ends no line for the compiler's line numbers.
    "line-separator": ((IMPORT + SEPARATED).encode(), (2, SEPARATED.index("target") + 1)),
    "form-feed": ((IMPORT + "\x0c\x0b target();\n").encode(), (2, 4)),
}


def test_positions_are_those_of_the_file_as_an_editor_shows_it(fresh: Callable[..., Path]) -> None:
    root = fresh({f"src/{name}.ts": content for name, (content, _) in POSITIONS.items()})
    answer = asker(root)("target")
    assert answer.status == "proven", answer.detail
    found = {Path(site.file).stem: (site.line, site.column) for site in answer.sites if site.line > 1}
    assert found == {"use": (2, 1)} | {name: position for name, (_, position) in POSITIONS.items()}
    # Every import, on line 1.
    assert len(answer.sites) == 2 * (len(POSITIONS) + 1)
    assert nav.counts_add_up(answer)
    assert reasons(answer) == {}
    assert answer.comments == 1


def test_an_identifier_is_compared_as_written_and_never_normalized(fresh: Callable[..., Path]) -> None:
    """JavaScript does not fold a fullwidth letter, a ligature or a decomposed accent into the plain one."""
    composed, decomposed = "caf\u00e9", "cafe\u0301"
    root = fresh(
        {
            "src/def.ts": f"export function target(): void {{}}\nexport const {composed} = 1;\n",
            "src/wide.ts": "const t\uff41rget = 1;\nexport { t\uff41rget };\n",
            "src/accent.ts": f"import {{ {composed} }} from './def';\nconst {decomposed} = 2;\n"
            f"export const both = {composed} + {decomposed};\n",
        }
    )
    ask = asker(root)
    plain = ask("target")
    assert lines(plain.sites) == {("src/use.ts", 1), ("src/use.ts", 2)}
    assert plain.identifier_sites == 3
    accent = ask(composed)
    assert places(accent.sites) == [("src/accent.ts", 1, 10), ("src/accent.ts", 3, 21)]
    assert accent.identifier_sites == 3
    assert accent.residuals == ()


def test_an_escaped_spelling_is_the_name_in_code_in_a_string_and_in_a_comment(fresh: Callable[..., Path]) -> None:
    root = fresh(
        {"src/escaped.ts": IMPORT + "t\\u0061rget();\nconst s = 't\\u{61}rget';\n// t\\u0061rget\nexport { s };\n"}
    )
    answer = asker(root)("target")
    assert ("src/escaped.ts", 2, 1) in places(answer.sites)
    assert residual(answer, "not_proven", "string") == [("src/escaped.ts", 3, 12)]
    assert answer.comments == 1
    assert nav.counts_add_up(answer)
    # A file that only holds the escaped spelling is read as well.
    (root / "src" / "only.ts").write_text("// t\\u0061rget\nexport {};\n", encoding="utf-8")
    assert asker(root)("target").comments == 2


def test_two_escapes_that_write_one_character_are_that_character(fresh: Callable[..., Path]) -> None:
    script = "\U0001d4b3"
    root = fresh(
        {
            "src/def.ts": f"export const {script} = 1;\n",
            "src/use.ts": f"import {{ {script} }} from './def';\nexport const s = '\\ud835\\udcb3' + {script};\n",
        }
    )
    answer = asker(root)(script)
    assert answer.status == "proven", answer.detail
    assert places(answer.sites) == [("src/use.ts", 1, 10), ("src/use.ts", 2, 35)]
    assert residual(answer, "not_proven", "string") == [("src/use.ts", 2, 19)]
    assert nav.counts_add_up(answer)


def test_a_jsdoc_tag_is_a_word_of_the_comment_and_no_identifier(fresh: Callable[..., Path]) -> None:
    root = fresh(
        {
            "src/def.ts": "export function returns(): void {}\n",
            "src/doc.js": "import { returns } from './def';\n/** @returns {void} */\nexport function f() {\n"
            "  returns();\n}\n",
        }
    )
    answer = asker(root)("returns")
    assert places(answer.sites) == [("src/doc.js", 1, 10), ("src/doc.js", 4, 3)]
    assert answer.residuals == ()
    assert answer.identifier_sites == 3
    assert answer.comments == 1


@pytest.mark.parametrize(
    "mock",
    [
        "vi.mock('../src/def', () => ({ target: vi.fn() }));",
        "jest.mock('../src/def', () => ({ target: jest.fn() }));",
        "vi.doMock('../src/def', () => ({ target: vi.fn() }));",
        "jest.unstable_mockModule('../src/def', () => ({ target: jest.fn() }));",
        "vi.mock(import('../src/def'), () => ({ target: vi.fn() }));",
    ],
)
def test_every_way_to_replace_a_module_makes_its_members_stand_ins(fresh: Callable[..., Path], mock: str) -> None:
    files = {
        "tsconfig.json": str(SMALL["tsconfig.json"]).replace('["src"]', '["src", "tests"]'),
        "tests/mocked.test.ts": f"declare const vi: any, jest: any;\n{mock}\nexport {{}};\n",
        "tests/plain.test.ts": "declare const vi: any;\nvi.fn(() => ({ target: 1 }));\nexport {};\n",
    }
    answer = asker(fresh(files))("target")
    assert residual(answer, "not_proven", "module_mock") == [("tests/mocked.test.ts", 2, mock.index("target") + 1)]
    # The same shape in a file that replaces no module is another definition.
    assert residual(answer, "other_definition", "another_definition") == [("tests/plain.test.ts", 2, 16)]


@pytest.mark.parametrize("api", ["vi", "jest"])
def test_a_mocked_module_name_with_a_lone_surrogate_leaves_the_engine_running(
    fresh: Callable[..., Path], api: str
) -> None:
    mocked = (
        f'import {{ target }} from "../src/def";\ndeclare const {api}: any;\n'
        f'{api}.mock("\\ud800", () => ({{ target: 1 }}));\ntarget();\n'
    )
    files = {
        "tsconfig.json": str(SMALL["tsconfig.json"]).replace('["src"]', '["src", "tests"]'),
        "tests/mocked.test.ts": mocked,
    }
    assert asker(fresh(files))("target").status == "proven"


@pytest.mark.parametrize("shimmed", ["tsconfig.test.json", "tsconfig.json"])
def test_a_site_the_projects_disagree_about_is_not_proven(fresh: Callable[..., Path], shimmed: str) -> None:
    """One project maps `@/def` to a shim, so the use is the definition's in the other project only.
    The project with the `extra` files is the wider one, in which the file is judged.
    """
    options = '"strict": true, "module": "esnext", "moduleResolution": "bundler", "noEmit": true, "baseUrl": "."'
    paths = {
        name: '["./shim/*", "./src/*"]' if name == shimmed else '["./src/*"]'
        for name in (shimmed, "tsconfig.json", "tsconfig.test.json")
    }
    files = {
        "tsconfig.json": f'{{ "compilerOptions": {{ {options}, "paths": {{ "@/*": {paths["tsconfig.json"]} }} }}, '
        '"include": ["src"] }\n',
        "tsconfig.test.json": (
            f'{{ "compilerOptions": {{ {options}, "paths": {{ "@/*": '
            f"{paths['tsconfig.test.json']} }} }}, "
            '"include": ["src", "extra"] }\n'
        ),
        "shim/def.ts": "export function target(): void {}\n",
        "extra/a.ts": "export const a = 1;\n",
        "extra/b.ts": "export const b = 2;\n",
        "src/use.ts": "import { target } from '@/def';\ntarget();\nt\\u0061rget();\n",
        "src/same.ts": "import { target } from './def';\ntarget();\n",
    }
    answer = asker(fresh(files))("target", at="src/def.ts:1")
    assert answer.status == "proven", answer.detail
    assert places(answer.sites) == [("src/same.ts", 1, 10), ("src/same.ts", 2, 1)]
    # The escaped spelling, which no references list holds, like the plain one.
    assert residual(answer, "not_proven", "projects_disagree") == [
        ("src/use.ts", 1, 10),
        ("src/use.ts", 2, 1),
        ("src/use.ts", 3, 1),
    ]
    assert residual(answer, "other_definition", "another_definition") == [("shim/def.ts", 1, 17)]
    assert nav.counts_add_up(answer)
    assert not complete(answer)


def assert_not_proven(answer: nav.NavAnswer, cause: str, spelled: int = LIST_WORDS) -> str:
    """The failure answer: nothing proven, every whole word listed. Returns its text."""
    assert (answer.status, answer.cause) == ("not_proven", cause), answer.detail
    assert answer.sites == ()
    assert answer.callers == ()
    assert sum(len(r.sites) for r in answer.residuals if r.reason == "engine") == spelled == answer.identifier_sites
    assert nav.counts_add_up(answer)
    assert not complete(answer)
    text = text_of(answer)
    assert text.startswith(f"not proven: {cause}: ")
    assert " Fix: " in text.splitlines()[0]
    assert "; none is proven:" in text
    assert "Traceback" not in text
    assert "references in" not in text
    return text


def rows(response: dict[str, Any], rel: str) -> dict[str, Any]:
    (entry,) = (found for path, found in response["files"].items() if path.endswith("/" + rel))
    return entry


@pytest.mark.parametrize("kind", ["names", "mentions"])
def test_a_site_where_the_name_is_not_written_fails_the_answer(
    ask: Callable[..., nav.NavAnswer], monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    def phantom(response: dict[str, object]) -> dict[str, object]:
        rows(response, "web/src/lib/uses.ts")[kind].append([1, 1, "proven", -1, 8, 0])
        return response

    tamper(monkeypatch, phantom)
    answer = ask("accounts.list")
    text = assert_not_proven(answer, "engine_inconsistent")
    assert "names a site at web/src/lib/uses.ts:1:1 where `list` is not written" in answer.detail
    assert "again" not in answer.fix.replace("a second run gives the same", "")
    assert "by hand" in text


def test_a_site_the_helper_leaves_out_fails_the_answer(
    ask: Callable[..., nav.NavAnswer], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The words of each file are counted here as well: an identifier the helper drops is missed."""

    def dropped(response: dict[str, object]) -> dict[str, object]:
        names = rows(response, "web/src/lib/uses.ts")["names"]
        names[:] = [row for row in names if row[:2] != [20, 7]]
        return response

    tamper(monkeypatch, dropped)
    answer = ask("accounts.list")
    assert_not_proven(answer, "engine_inconsistent")
    assert "in web/src/lib/uses.ts, where the file holds 11" in answer.detail
    assert ("web/src/lib/uses.ts", 20, 7) in residual(answer, "not_proven", "engine")


@pytest.mark.parametrize(
    "site",
    [("web/src/types.ts", 1, 18), ("web/src/lib/uses.ts", 1, 1)],
    ids=["in-a-file-without-the-name", "beside-the-names-of-a-file"],
)
def test_a_reference_of_the_compiler_where_no_name_was_scanned_fails_the_answer(
    ask: Callable[..., nav.NavAnswer], repo: Path, monkeypatch: pytest.MonkeyPatch, site: tuple[str, int, int]
) -> None:
    def elsewhere(response: dict[str, Any]) -> dict[str, object]:
        response["engine"].append([str(repo / site[0]), site[1], site[2], "list", True])
        return response

    tamper(monkeypatch, elsewhere)
    answer = ask("accounts.list")
    assert_not_proven(answer, "engine_inconsistent", LIST_WORDS + 1)
    # The union of what is spelled and what the compiler named.
    assert site in residual(answer, "not_proven", "engine")
    assert "1 of its references are where the helper named no site" in answer.detail


def in_uses(key: str, value: object) -> Callable[[dict[str, object]], dict[str, object]]:
    return lambda r: rows(r, "web/src/lib/uses.ts").__setitem__(key, value) or r


MALFORMED: dict[str, Callable[[dict[str, Any]], dict[str, object]]] = {
    "status": lambda r: {**r, "status": 7},
    "typescript": lambda r: {**r, "typescript": ["7"]},
    "files": lambda r: {**r, "files": None},
    "a file": lambda r: {**r, "files": {"x": "ok"}},
    "definition": lambda r: {**r, "definition": None},
    "definition.line": lambda r: {**r, "definition": {**r["definition"], "line": "4"}},
    "definition.file": lambda r: {**r, "definition": {**r["definition"], "file": None}},
    "a site": lambda r: rows(r, "web/src/lib/uses.ts")["names"].append([0, "x"]) or r,
    "a site's verdict": lambda r: rows(r, "web/src/lib/uses.ts")["names"][0].__setitem__(2, "maybe") or r,
    "a site's line": lambda r: rows(r, "web/src/lib/uses.ts")["names"][0].__setitem__(0, True) or r,
    "a file's names": in_uses("names", {}),
    "a file's others": in_uses("others", [[1, 1, "proven", -1, 0, -1]]),
    "a file's mentions": in_uses("mentions", "none"),
    "a file's aliases": in_uses("aliases", [["x"]]),
    "a file's comments": in_uses("comments", None),
    "a file's foreign": in_uses("foreign", -1),
    "owners": lambda r: {**r, "owners": {"0": {}}},
    "an owner": lambda r: {**r, "owners": ["nope"]},
    "callers": lambda r: {**r, "callers": [{"name": "f", "file": 3, "line": 1}]},
    "engine": lambda r: {**r, "engine": [["x"]]},
    "outside": lambda r: {**r, "outside": "many"},
    "symbol_batches": lambda r: {**r, "symbol_batches": None},
    "package_files": lambda r: {**r, "package_files": 1.5},
    "groups": lambda r: {**r, "status": "ambiguous", "groups": ["nope"]},
    "a group's candidates": lambda r: {**r, "status": "ambiguous", "groups": [{"candidates": "0", "definition": {}}]},
}


@pytest.mark.parametrize("change", MALFORMED.values(), ids=MALFORMED.keys())
def test_valid_json_of_another_shape_is_a_failed_engine(
    ask: Callable[..., nav.NavAnswer],
    monkeypatch: pytest.MonkeyPatch,
    change: Callable[[dict[str, object]], dict[str, object]],
) -> None:
    tamper(monkeypatch, change)
    answer = ask("accounts.list")
    assert_not_proven(answer, "engine_failed")
    assert "the helper's answer is not one this version reads: " in answer.detail
    assert answer.fix.startswith("none, and a second run gives the same")


@pytest.mark.parametrize(
    ("change", "said"),
    [
        (lambda r: {**r, "status": "sideways"}, "status 'sideways'"),
        (
            lambda r: rows(r, "web/src/lib/api.ts")["names"][0].__setitem__(2, "other") or r,
            "does not prove the definition",
        ),
    ],
    ids=["unknown-status", "definition-unproven"],
)
def test_an_answer_that_is_not_an_answer_proves_nothing(
    ask: Callable[..., nav.NavAnswer],
    monkeypatch: pytest.MonkeyPatch,
    change: Callable[[dict[str, object]], dict[str, object]],
    said: str,
) -> None:
    tamper(monkeypatch, change)
    answer = ask("accounts.list")
    assert answer.status == "not_proven"
    assert answer.cause == "engine_failed"
    assert said in answer.detail
    assert answer.sites == ()
    assert answer.identifier_sites == LIST_WORDS


def test_an_import_merged_with_a_declaration_of_the_file_is_both(fresh: Callable[..., Path]) -> None:
    """`import { Foo }` beside `const Foo`: the checker has one symbol there, the interface and the constant."""
    merged = (
        "import { Foo } from './types';\nconst Foo = 1;\nconsole.log(Foo);\nlet v: Foo = { x: 1 };\nexport { v };\n"
    )
    root = fresh({"src/types.ts": "export interface Foo { x: number }\n", "src/merge.ts": merged})
    ask = asker(root)
    answer = ask("Foo", at="src/types.ts:1")
    assert answer.status == "proven"
    assert answer.sites == ()
    assert residual(answer, "not_proven", "several_definitions") == [
        ("src/merge.ts", 1, 10),
        ("src/merge.ts", 2, 7),
        ("src/merge.ts", 3, 13),
        ("src/merge.ts", 4, 8),
    ]
    assert nav.counts_add_up(answer)
    assert not complete(answer)
    # The interface and the constant are two definitions of the name.
    both = ask("Foo")
    assert both.status == "ambiguous"
    assert [(c.file, c.line) for c in both.candidates] == [
        ("src/merge.ts", 2),
        ("src/types.ts", 1),
    ]
    by_use = ask("Foo", at="src/merge.ts:3")
    assert by_use.status == "not_found"
    assert "may be one of 2 definitions" in by_use.detail
    # The constant's symbol holds the import beside it, which is never the constant; its uses may be either.
    local = ask("Foo", at="src/merge.ts:2")
    assert local.target is not None
    assert local.target.file == "src/merge.ts"
    assert local.sites == ()
    assert residual(local, "not_proven", "several_definitions") == [("src/merge.ts", 3, 13), ("src/merge.ts", 4, 8)]
    assert residual(local, "other_definition", "another_definition") == [("src/merge.ts", 1, 10)]
    assert nav.counts_add_up(local)
    assert not complete(local)


SCRIPTS = {
    "src/page-a.js": "function init() { return 'a'; }\ninit();\n",
    "src/page-b.js": "function init() { return 'b'; }\ninit();\nvar shared = 1;\n",
    "src/page-c.js": "var shared = 2;\nshared;\n",
    "src/loops.js": (
        "export function loops() {\n  for (var i = 0; i < 1; i++) {}\n  for (var i = 0; i < 2; i++) {}\n}\n"
    ),
}


def test_two_bodies_the_checker_merged_are_two_definitions(fresh: Callable[..., Path]) -> None:
    """Script files share the global scope, so the checker has one `init` with two declarations."""
    ask = asker(fresh(SCRIPTS))
    both = ask("init")
    assert both.status == "ambiguous"
    assert [c.file for c in both.candidates] == ["src/page-a.js", "src/page-b.js"]
    answer = ask("init", view="callers", at="src/page-a.js:1")
    assert answer.status == "proven"
    assert answer.sites == ()
    assert answer.callers == ()
    # The other script's function is a declaration of the one global binding, which either may hold.
    assert residual(answer, "not_proven", "several_definitions") == [
        ("src/page-a.js", 2, 1),
        ("src/page-b.js", 1, 10),
        ("src/page-b.js", 2, 1),
    ]
    assert answer.residuals[0].owners == ()
    assert nav.counts_add_up(answer)
    by_use = ask("init", at="src/page-b.js:2")
    assert by_use.status == "not_found"
    assert "may be one of 2 definitions" in by_use.detail
    # `var` of two files: two definitions. `var` twice in one function: one binding, as the language has it.
    assert ask("shared").status == "ambiguous"
    loop = ask("i", at="src/loops.js:2")
    assert loop.status == "proven"
    assert len(loop.sites) == 5
    assert loop.residuals == ()


def test_declarations_that_merge_by_meaning_are_one_definition(ask: Callable[..., nav.NavAnswer]) -> None:
    for name, declarations in (("load", 3), ("Merged", 2), ("space", 2), ("Color", 2)):
        answer = ask(name)
        assert answer.status == "proven", name
        in_file = [site for site in answer.sites if site.file == (answer.target.file if answer.target else "")]
        assert len(in_file) == declarations - 1, name
        assert "several_definitions" not in reasons(answer), name


def test_names_a_var_destructures_in_two_scripts_are_two_definitions(fresh: Callable[..., Path]) -> None:
    pages = {
        "src/page-a.js": "var { init } = { init() { return 'a'; } };\ninit();\n",
        "src/page-b.js": "var { init } = { init() { return 'b'; } };\ninit();\n",
    }
    ask = asker(fresh(pages))
    assert ask("init").status == "ambiguous"
    answer = ask("init", at="src/page-a.js:1")
    assert answer.status == "proven"
    assert answer.sites == ()
    assert residual(answer, "not_proven", "several_definitions") == [
        ("src/page-a.js", 2, 1),
        ("src/page-b.js", 1, 7),
        ("src/page-b.js", 2, 1),
    ]
    assert nav.counts_add_up(answer)


GLOBALS = {
    "var": ("var init = 1;\n", "var init = 2;\n"),
    "function": ("function init() { return 1; }\n", "function init() { return 2; }\n"),
    "const": ("const init = () => 1;\n", "const init = () => 2;\n"),
    "let": ("let init = 1;\n", "let init = 2;\n"),
    "class": ("class init {}\n", "class init {}\n"),
}


@pytest.mark.parametrize("kind", GLOBALS)
@pytest.mark.parametrize("suffix", [".js", ".ts"])
def test_a_name_two_scripts_declare_at_top_level_is_proven_nowhere(
    fresh: Callable[..., Path], kind: str, suffix: str
) -> None:
    """Script files share one global scope: which declaration a use reads depends on the order they run in."""
    first, second = GLOBALS[kind]
    files = {
        f"src/page-a{suffix}": first + "init;\n",
        f"src/page-b{suffix}": second + "init;\n",
        f"src/reader{suffix}": "export const read = () => init;\n",
        f"src/own{suffix}": "const init = 3;\nexport const mine = init;\n",
    }
    ask = asker(fresh(files))
    assert ask("init", file_hint="page").status == "ambiguous"
    answer = ask("init", at=f"src/page-a{suffix}:1")
    assert answer.status == "proven", (kind, answer.engine, answer.cause, answer.detail)
    assert answer.sites == (), (kind, answer.engine, answer.cause, answer.detail)
    assert answer.target is not None
    assert (answer.target.file, answer.target.line) == (f"src/page-a{suffix}", 1)
    # Every other site of the global, in the scripts and in a module that reads it, may be either.
    assert residual(answer, "not_proven", "several_definitions") == [
        (f"src/page-a{suffix}", 2, 1),
        (f"src/page-b{suffix}", 1, second.index("init") + 1),
        (f"src/page-b{suffix}", 2, 1),
        (f"src/reader{suffix}", 1, 27),
    ], kind
    # A module's own `init` is another binding.
    assert ("src/own" + suffix, 1, 7) in residual(answer, "other_definition", "another_definition")
    assert nav.counts_add_up(answer)
    assert not complete(answer)


def test_a_script_declaration_no_other_script_repeats_is_proven(fresh: Callable[..., Path]) -> None:
    """A `const` in a block or a function, and a module's own top-level `const`, are no globals."""
    files = {
        "src/page-a.js": "const init = () => 1;\ninit();\n",
        "src/page-b.js": (
            "init();\nfunction other() { const init = 2; return init; }\nif (other()) { const init = 3; }\n"
        ),
        "src/mod.js": "export const init = 3;\ninit;\n",
    }
    ask = asker(fresh(files))
    answer = ask("init", at="src/page-a.js:1")
    assert places(answer.sites) == [("src/page-a.js", 2, 1), ("src/page-b.js", 1, 1)]
    assert residual(answer, "not_proven", "several_definitions") == []
    # Asked of the module, the scripts' global is another binding.
    module = ask("init", at="src/mod.js:1")
    assert places(module.sites) == [("src/mod.js", 2, 1)]
    assert residual(module, "not_proven", "several_definitions") == []


def test_a_var_and_a_function_of_one_name_in_one_scope_are_one_binding(fresh: Callable[..., Path]) -> None:
    """The checker gives the two symbols of their own; the language one binding, whose value depends on order."""
    files = {
        "src/vars.js": "var W = 1; function W() {}\nW;\n",
        "src/inner.js": "export function f() {\n  var Q = 1;\n  function Q() {}\n  return Q;\n}\n",
    }
    ask = asker(fresh(files))
    for name, at, several in (
        ("W", "src/vars.js:1", [("src/vars.js", 1, 21), ("src/vars.js", 2, 1)]),
        ("Q", "src/inner.js:2", [("src/inner.js", 3, 12), ("src/inner.js", 4, 10)]),
    ):
        answer = ask(name, at=at)
        assert answer.sites == (), name
        assert residual(answer, "not_proven", "several_definitions") == several, name
        assert residual(answer, "other_definition", "another_definition") == []
        assert nav.counts_add_up(answer)


JSDOC = {
    "tsconfig.json": SMALL["tsconfig.json"].replace('"allowJs": true', '"allowJs": true, "checkJs": true')
    if isinstance(SMALL["tsconfig.json"], str)
    else "",
    "src/user.js": "/** @typedef {{ id: string }} User */\nexport const User = { parse(x) { return x; } };\n"
    "/** @type {User} */\nexport const one = { id: '1' };\nUser.parse(1);\n",
    "src/user-use.js": "import { User } from './user.js';\n/** @param {User} u */\n"
    "export function f(u) { return User.parse(u); }\n",
    "src/cb.js": "/** @callback Done @param {string} x @returns {void} */\nexport const Done = (x) => x;\n"
    "/** @type {Done} */\nexport const d = Done;\n",
    "src/kinds.js": "/** @enum {string} */\nexport const Kind = { A: 'a' };\n/** @type {Kind} */\n"
    "export const k = Kind.A;\n",
    "src/imported.js": "/** @import { User } from './user.js' */\nconst User = 1;\n/** @type {User} */\n"
    "export const u = { id: String(User) };\n",
}


def test_a_jsdoc_type_merged_with_a_value_of_its_name_proves_only_what_the_asked_ones_references_list(
    fresh: Callable[..., Path],
) -> None:
    ask = asker(fresh(JSDOC))
    value = ask("User", at="src/user.js:2")
    assert value.status == "proven", value.detail
    assert places(value.sites) == [("src/user-use.js", 1, 10), ("src/user-use.js", 3, 31), ("src/user.js", 5, 1)]
    # The type uses, the typedef, and the file where an `@import` of it meets a local of its name.
    assert residual(value, "not_proven", "several_definitions") == [
        ("src/imported.js", 1, 15),
        ("src/imported.js", 2, 7),
        ("src/imported.js", 3, 12),
        ("src/imported.js", 4, 31),
        ("src/user-use.js", 2, 13),
        ("src/user.js", 1, 31),
        ("src/user.js", 3, 12),
    ]
    typedef = ask("User", at="src/user.js:1")
    assert places(typedef.sites) == [("src/user-use.js", 1, 10), ("src/user-use.js", 2, 13), ("src/user.js", 3, 12)]
    assert ("src/user.js", 5, 1) in residual(typedef, "not_proven", "several_definitions")
    callback = ask("Done", at="src/cb.js:2")
    assert places(callback.sites) == [("src/cb.js", 4, 18)]
    assert residual(callback, "not_proven", "several_definitions") == [("src/cb.js", 1, 15), ("src/cb.js", 3, 12)]
    # `@enum` makes one declaration both a value and a type: nothing else shares the name.
    kind = ask("Kind", at="src/kinds.js:2")
    assert places(kind.sites) == [("src/kinds.js", 4, 18)]
    assert reasons(kind) == {"unresolved": 1}
    # An `@import` merged with a local of its name is a definition apart, as an import specifier is.
    local = ask("User", at="src/imported.js:2")
    assert local.sites == ()
    assert residual(local, "other_definition", "another_definition") == [("src/imported.js", 1, 15)]
    assert residual(local, "not_proven", "several_definitions") == [
        ("src/imported.js", 3, 12),
        ("src/imported.js", 4, 31),
    ]
    assert nav.counts_add_up(local)


@pytest.mark.parametrize("type_first", [True, False])
def test_without_at_a_value_and_a_type_of_one_name_is_asked_as_the_value(
    fresh: Callable[..., Path], type_first: bool
) -> None:
    kind, value = (
        "export type Rev = { id: string };\n",
        "export const Rev = { parse(x: unknown) { return x as Rev; } };\n",
    )
    files = {
        "src/rev.ts": kind + value if type_first else value + kind,
        "src/rev-use.ts": "import { Rev } from './rev';\nconst r: Rev = Rev.parse(1);\nexport { r };\n",
    }
    ask = asker(fresh(files))
    answer = ask("Rev")
    assert answer.target is not None
    assert answer.target.kind == "const"
    assert answer == ask("Rev", at=f"src/rev.ts:{2 if type_first else 1}")
    assert ("src/rev-use.ts", 2, 16) in places(answer.sites)


ZOD = {
    "src/zod.ts": "export function object<T>(shape: T): { parse(x: unknown): T; shape: T } {\n"
    "  return { parse: (x) => x as T, shape };\n}\n"
    'export type infer<S extends { shape: unknown }> = S["shape"];\n',
    "src/user.ts": 'import * as z from "./zod";\nexport const User = z.object({ id: "" });\n'
    "export type User = z.infer<typeof User>;\n",
    "src/use-user.ts": 'import { User } from "./user";\nconst u: User = User.parse({});\nexport { u };\n',
    "src/pair.ts": "export function pair(a: number) { return a; }\nexport interface pair { x: number }\n"
    "const p: pair = { x: pair(1) };\nexport { p };\n",
}


def test_a_value_and_a_type_of_one_name_prove_only_what_the_asked_ones_references_list(
    fresh: Callable[..., Path],
) -> None:
    """The checker merges `const User` and `type User` into one symbol, which may be two unrelated things."""
    ask = asker(fresh(ZOD))
    value = ask("User", at="src/user.ts:2")
    assert value.status == "proven", value.detail
    assert places(value.sites) == [("src/use-user.ts", 1, 10), ("src/use-user.ts", 2, 17), ("src/user.ts", 3, 35)]
    assert residual(value, "not_proven", "several_definitions") == [("src/use-user.ts", 2, 10), ("src/user.ts", 3, 13)]
    assert nav.counts_add_up(value)
    assert not complete(value)
    kind = ask("User", at="src/user.ts:3")
    assert places(kind.sites) == [("src/use-user.ts", 1, 10), ("src/use-user.ts", 2, 10)]
    assert residual(kind, "not_proven", "several_definitions") == [
        ("src/use-user.ts", 2, 17),
        ("src/user.ts", 2, 14),
        ("src/user.ts", 3, 35),
    ]
    # Without `at`, the two declarations are one definition, read as the value.
    assert ask("User") == value
    function = ask("pair", at="src/pair.ts:1")
    assert places(function.sites) == [("src/pair.ts", 3, 22)]
    assert residual(function, "not_proven", "several_definitions") == [("src/pair.ts", 2, 18), ("src/pair.ts", 3, 10)]


ALIASED = '"strict": true, "module": "esnext", "moduleResolution": "bundler", "noEmit": true, "baseUrl": "."'
TWO_APIS = {
    ".stack-intel/config.toml": '[frontend]\nroot = "."\ntsconfig = "tsconfig.app.json"\n',
    "tsconfig.json": None,
    "tsconfig.app.json": f'{{ "compilerOptions": {{ {ALIASED}, "paths": {{ "@api": ["./src/api.ts"] }} }}, '
    '"include": ["src", "shared"] }\n',
    "tsconfig.worker.json": f'{{ "compilerOptions": {{ {ALIASED}, "paths": {{ "@api": ["./worker/api.ts"] }} }}, '
    '"include": ["worker", "shared"] }\n',
    "src/api.ts": "export function list(): number { return 1; }\n",
    "src/app.ts": "import { list } from '@api';\nlist();\n",
    "worker/api.ts": "export function list(): string { return 'w'; }\n",
    "worker/main.ts": "import { list } from '@api';\nlist();\n",
    "shared/util.ts": "import { list } from '@api';\nexport const v = list();\nl\\u0069st();\n",
}


@pytest.mark.parametrize(("mine", "theirs"), [("src", "worker"), ("worker", "src")])
def test_a_project_that_does_not_hold_the_definition_is_asked_too(
    fresh: Callable[..., Path], mine: str, theirs: str
) -> None:
    """Two projects map `@api` to two files and share `shared/`: its call is one's in each."""
    files = {rel: content for rel, content in {**SMALL, **TWO_APIS}.items() if content is not None}
    answer = asker(fresh(files, base={}))("list", view="callers", at=f"{mine}/api.ts:1")
    assert answer.status == "proven", answer.detail
    used = "app.ts" if mine == "src" else "main.ts"
    assert places(answer.sites) == [(f"{mine}/{used}", 1, 10), (f"{mine}/{used}", 2, 1)]
    # The plain spelling and the escaped one, which no references list holds, alike.
    assert residual(answer, "not_proven", "projects_disagree") == [
        ("shared/util.ts", 1, 10),
        ("shared/util.ts", 2, 18),
        ("shared/util.ts", 3, 1),
    ]
    assert [caller.file for caller in answer.callers] == [f"{mine}/{used}"]
    assert f"{theirs}/api.ts" in {site.file for site in answer.residuals[-1].sites}
    assert not complete(answer)
    text = text_of(answer, limit=None)
    assert "not proven: 3 sites the tsconfig projects that hold the file do not agree on:" in text


def test_a_character_the_compiler_reads_as_space_ends_the_name(fresh: Callable[..., Path]) -> None:
    """A no-break space, an ideographic space and U+FEFF are ECMAScript white space, and no ASCII punctuation."""
    used = IMPORT + "target\u00a0();\nconst c = target\u3000();\nconst d = target\ufeff();\nexport { c, d };\n"
    answer = asker(fresh({"src/zw.ts": used}))("target", view="callers")
    assert answer.status == "proven", answer.detail
    assert [(site.line, site.column) for site in answer.sites if site.file == "src/zw.ts"] == [
        (1, 10),
        (2, 1),
        (3, 11),
        (4, 11),
    ]
    assert answer.identifier_sites == 7
    assert nav.counts_add_up(answer)
    assert complete(answer)
    assert answer.callers[-1].lines == (2, 3, 4)


def test_a_character_in_no_identifier_ends_the_name_whatever_the_compiler_makes_of_it(
    fresh: Callable[..., Path],
) -> None:
    """A zero-width space and U+0085 are neither identifier characters nor white space. TypeScript
    before microsoft/TypeScript#65764 (7.2) skips them as white space; from it on, they are a syntax
    error. The branch is the compiler's own reading of the file: it either proves the four sites or
    lists them all as unread.
    """
    used = IMPORT + "target\u200b();\nconst c = target\u0085();\nconst d = target\u200b();\nexport { c, d };\n"
    root = fresh({"src/zw.ts": used})
    server = runtime_of(root)
    problems: list[Problem] = []
    files = code_paths.iter_source_files(root, code_paths.TS_SUFFIXES, root, problems)
    facts = server.facts_cache().facts_for(files)["src/zw.ts"]
    assert problems == []
    assert facts.status == "ok"
    answer = answers(server)("target", view="callers")
    assert answer.status == "proven", answer.detail
    assert answer.identifier_sites == 7
    assert nav.counts_add_up(answer)
    expected = [("src/zw.ts", 1, 10), ("src/zw.ts", 2, 1), ("src/zw.ts", 3, 11), ("src/zw.ts", 4, 11)]
    if facts.syntax_errors == 0:
        assert places(tuple(site for site in answer.sites if site.file == "src/zw.ts")) == expected
        assert residual(answer, "not_checked", "syntax_error") == []
        assert complete(answer)
        assert answer.callers[-1].lines == (2, 3, 4)
    else:
        line, text = next((n, t) for n, t in enumerate(used.split("\n"), 1) if "\u200b" in t)
        assert facts.first_syntax_error is not None
        assert (facts.first_syntax_error["line"], facts.first_syntax_error["column"]) == (
            line,
            text.index("\u200b") + 1,
        )
        assert residual(answer, "not_checked", "syntax_error") == expected
        assert [site for site in answer.sites if site.file == "src/zw.ts"] == []


def test_a_character_of_an_identifier_makes_another_name(fresh: Callable[..., Path]) -> None:
    """A combining mark, a middle dot and a zero-width joiner continue an identifier."""
    others = "".join(f"const target{mark} = 1;\n" for mark in ("\u0301", "\u00b7", "\u200d", "\u30fb", "\U0001d4b3"))
    answer = asker(fresh({"src/marks.ts": others + "// target\u0301 target\u200b\nexport {};\n"}))("target")
    assert answer.status == "proven"
    assert answer.identifier_sites == 3
    assert answer.comments == 1


def test_a_private_name_is_another_identifier_and_no_comment(fresh: Callable[..., Path]) -> None:
    private = "class P {\n  #target = 1;\n  m() {\n    return this.#target; // target\n  }\n}\nexport { P };\n"
    answer = asker(fresh({"src/private.ts": private}))("target")
    assert answer.status == "proven"
    assert answer.identifier_sites == 3
    assert answer.comments == 1
    assert nav.counts_add_up(answer)
    assert "1 comment mentions it" in text_of(answer)


def test_an_identifier_the_word_rule_does_not_read_fails_the_answer(
    fresh: Callable[..., Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The identifiers are the compiler's: where this module's word rule reads another word, nothing is proven."""
    root = fresh({"src/zw.ts": IMPORT + "target\u00a0();\n"})
    monkeypatch.setattr(nav_ts, "_ID_ADDED", nav_ts._ID_ADDED | {"\u00a0"})
    nav_ts._in_word.cache_clear()
    try:
        answer = asker(root)("target")
    finally:
        monkeypatch.undo()
        nav_ts._in_word.cache_clear()
    assert (answer.status, answer.cause) == ("not_proven", "engine_inconsistent")
    assert "names a site at src/zw.ts:2:1 where `target` is not written" in answer.detail


SCHEMA = {
    "src/schema.ts": "export const User = { parse(x: unknown): { id: string } { return x as { id: string }; } };\n"
    "export type User = { id: string };\n",
    "src/schema-use.ts": 'import { User as S } from "./schema";\nconst a: S = S.parse(1);\n'
    "// S in a comment\nexport const s = 'S';\nexport { a };\n",
    "src/unrelated.ts": 'import { target as S } from "./def";\nS();\n',
}


def test_every_identifier_of_another_name_the_file_has_it_under_is_a_site(fresh: Callable[..., Path]) -> None:
    """The references list holds the value use of `S` and not the type use: both are asked."""
    answer = asker(fresh(SCHEMA))("User", at="src/schema.ts:1")
    assert answer.status == "proven", answer.detail
    assert [(s.line, s.column, s.alias) for s in answer.sites if s.file == "src/schema-use.ts"] == [
        (1, 10, ""),
        (1, 18, "S"),
        (2, 14, "S"),
    ]
    # The type, and the type use of `S`, may be the constant's twin and not the constant.
    several = [(s.file, s.line, s.column, s.alias) for r in answer.residuals for s in r.sites]
    assert several == [("src/schema-use.ts", 2, 10, "S"), ("src/schema.ts", 2, 13, "")]
    assert reasons(answer) == {"several_definitions": 2}
    # `S` in the other file is another thing.
    assert answer.identifier_sites == 6
    assert answer.proven_identifiers == 4
    assert nav.counts_add_up(answer)
    assert "src/unrelated.ts" not in {site.file for site in answer.sites}
    assert "under another name: 2 sites: S (2)" in text_of(answer)


def test_a_site_under_another_name_that_is_not_proven_is_listed(fresh: Callable[..., Path]) -> None:
    files = {rel: content for rel, content in {**SMALL, **TWO_APIS}.items() if content is not None}
    files["shared/util.ts"] = "import { list as rows } from '@api';\nrows();\nrows();\n"
    answer = asker(fresh(files, base={}))("list", at="src/api.ts:1")
    assert [(s.line, s.column, s.alias) for s in answer.residuals[0].sites] == [
        (1, 10, ""),
        (1, 18, "rows"),
        (2, 1, "rows"),
        (3, 1, "rows"),
    ]
    assert answer.residuals[0].reason == "projects_disagree"
    assert nav.counts_add_up(answer)
    assert not complete(answer)


@pytest.mark.parametrize(
    ("change", "said"),
    [
        (lambda found: found["others"].pop(), "2 identifiers and strings and 2 other words that spell `S`"),
        (lambda found: found["others"][0].__setitem__(1, 1), "names a site at src/schema-use.ts:1:1 where `S` is not"),
        (
            lambda found: found["others"].append(list(found["others"][0])),
            "names the site at src/schema-use.ts:1:18 twice",
        ),
        (lambda found: found["others"][0].__setitem__(6, "nobody"), "under 'nobody' and no such name"),
    ],
    ids=["dropped", "elsewhere", "twice", "unknown-name"],
)
def test_the_words_of_another_name_are_counted_too(
    fresh: Callable[..., Path],
    monkeypatch: pytest.MonkeyPatch,
    change: Callable[[dict[str, object]], object],
    said: str,
) -> None:
    root = fresh(SCHEMA)
    tamper(monkeypatch, lambda response: (change(rows(response, "src/schema-use.ts")) and response) or response)
    answer = asker(root)("User", at="src/schema.ts:1")
    assert answer.status == "not_proven"
    assert answer.sites == ()
    assert said in answer.detail


def test_a_reference_under_a_name_the_helper_gave_no_site_for_fails_the_answer(
    fresh: Callable[..., Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    root = fresh(SCHEMA)

    def listed(response: dict[str, Any]) -> dict[str, object]:
        response["engine"].append([str(root / "src/unrelated.ts"), 2, 1, "S", True])
        return response

    tamper(monkeypatch, listed)
    answer = asker(root)("User", at="src/schema.ts:1")
    assert (answer.status, answer.cause) == ("not_proven", "engine_inconsistent")
    assert ("src/unrelated.ts", 2, 1) in residual(answer, "not_proven", "engine")


MOCKS = {
    "tsconfig.json": SMALL["tsconfig.json"].replace('["src"]', '["src", "tests"]')
    if isinstance(SMALL["tsconfig.json"], str)
    else "",
    "src/api.ts": "export const accounts = {\n  list(): number[] { return []; },\n};\n"
    "export function list(): string[] { return []; }\n",
    "src/other.ts": "export const accounts = { list(): string { return ''; } };\n",
    "tests/vi.ts": "export declare const vi: { mock(path: string, factory?: () => unknown): void; fn(): any; "
    "hoisted<T>(f: () => T): T };\n",
    "tests/inline.test.ts": 'import { vi } from "./vi";\nimport { accounts } from "../src/api";\n'
    'vi.mock("../src/api", () => ({ accounts: { list: vi.fn() }, list: vi.fn() }));\n'
    'vi.mock("../src/other", () => ({ accounts: { list: vi.fn() } }));\n'
    "accounts.list();\nconst local = { list: 1 };\nfunction helper(list: number[]) { return list.length; }\n"
    "export { local, helper };\n",
    "tests/whole.test.ts": 'import { vi } from "./vi";\n'
    "const api = vi.hoisted(() => ({ accounts: { list: vi.fn() } }));\n"
    'vi.mock("../src/api", () => api);\napi.accounts.list.mockResolvedValue([]);\n',
    "tests/part.test.ts": 'import { vi } from "./vi";\n'
    "const api = vi.hoisted(() => ({ accounts: { list: vi.fn() }, spare: { list: vi.fn() } }));\n"
    "const loose = vi.hoisted(() => ({ list: vi.fn() }));\n"
    'vi.mock("../src/api", () => ({ accounts: api.accounts, list: loose.list }));\napi.accounts.list();\n',
    "tests/body.test.ts": 'import { vi } from "./vi";\nimport { accounts } from "../src/api";\n'
    'vi.mock("../src/api", () => {\n  const cfg = { accounts: { list: 2 } };\n'
    "  function list() { return cfg.accounts.list; }\n  return { accounts: { list } };\n});\naccounts.list();\n",
}


def test_a_stand_in_is_a_member_of_the_object_a_mock_gives_as_the_module(fresh: Callable[..., Path]) -> None:
    ask = asker(fresh(MOCKS))
    member = ask("accounts.list", file_hint="src/api.ts")
    assert member.status == "proven", member.detail
    assert residual(member, "not_proven", "module_mock") == [
        ("tests/body.test.ts", 6, 24),  # in the object the factory's body returns
        ("tests/inline.test.ts", 3, 44),  # written in the factory
        ("tests/part.test.ts", 2, 45),  # given under its name: `accounts: api.accounts`
        ("tests/part.test.ts", 5, 14),  # and a use of that member
        ("tests/whole.test.ts", 2, 45),  # in the object the factory gives whole
        ("tests/whole.test.ts", 4, 14),
    ]
    others = residual(member, "other_definition", "another_definition")
    # The factory of another module, a local object, a parameter, and a member under another name.
    for site in [("tests/inline.test.ts", 4, 46), ("tests/inline.test.ts", 6, 17), ("tests/inline.test.ts", 7, 17)]:
        assert site in others
    assert ("tests/part.test.ts", 2, 71) in others
    assert ("tests/part.test.ts", 3, 35) in others
    assert ("tests/inline.test.ts", 5, 10) in places(member.sites)
    # An object the factory's body builds is not what it gives, even when shaped like the module.
    assert ("tests/body.test.ts", 4, 29) in others
    assert ("tests/body.test.ts", 5, 41) in others
    assert ("tests/body.test.ts", 8, 10) in places(member.sites)
    # The module's own `list` has the factory's `list` as its stand-in, and no member of `accounts`.
    plain = ask("list", at="src/api.ts:4")
    assert residual(plain, "not_proven", "module_mock") == [
        ("tests/inline.test.ts", 3, 61),
        ("tests/part.test.ts", 4, 56),
    ]


UNION = {
    "src/t.ts": 'export interface A { name: string; kind: "a" }\nexport interface B { name: string; kind: "b" }\n'
    "export type U = A | B;\nexport type I = A & { extra: number };\nexport type J = A & { name: string };\n",
    "src/u.ts": 'import type { A, U } from "./t";\ndeclare const u: U; u.name;\ndeclare const a: A; a.name;\n',
}


def test_a_member_of_a_union_or_an_intersection_is_each_parts_member(fresh: Callable[..., Path]) -> None:
    ask = asker(fresh(UNION))
    for owner, second in (("U", (2, "B")), ("J", (5, "J"))):
        answer = ask(f"{owner}.name")
        assert answer.status == "ambiguous", owner
        assert [(c.file, c.line, c.container) for c in answer.candidates] == [
            ("src/t.ts", 1, "A"),
            ("src/t.ts", *second),
        ]
    # One part has it: that part's member.
    one = ask("I.name")
    assert one.target is not None
    assert one.target.name == "A.name"
    assert places(one.sites) == [("src/u.ts", 3, 23)]
    assert residual(one, "not_proven", "several_definitions") == [("src/u.ts", 2, 23)]


def test_a_definition_in_a_file_no_project_includes(fresh: Callable[..., Path]) -> None:
    root = fresh({"scripts/tool.ts": "export function lonely(): void {}\nlonely();\n"})
    answer = asker(root)("lonely")
    assert_not_proven(answer, "engine_failed", 2)
    assert answer.detail == "no tsconfig project includes scripts/tool.ts"
    assert answer.fix.startswith("add the file to the `include` of a tsconfig")


def test_a_definition_that_is_no_longer_on_its_line(
    fresh: Callable[..., Path], typescript_toolchain: ts_bridge.Toolchain
) -> None:
    moved = dataclasses.replace(TARGET, line=2)
    root = fresh({"src/def.ts": "export function target(): void {}\ntarget();\n"})
    visible = {"src/def.ts", "src/use.ts", "tsconfig.json"}
    answer = nav_ts.navigate(
        root,
        "target",
        [moved],
        [],
        visible,
        toolchain=typescript_toolchain,
        frontend_root=".",
        tsconfig="tsconfig.json",
    )
    assert_not_proven(answer, "engine_failed", 4)
    assert answer.detail == "src/def.ts line 2 does not define `target`"
    assert answer.fix.startswith("run it again")


@pytest.mark.parametrize(
    ("cause", "fix"),
    [
        ("declaration", "none, and a second run gives the same"),
        ("changed", "run it again"),
        ("no_project", "add the file"),
    ],
)
def test_the_fix_of_a_failure_says_whether_a_second_run_can_differ(
    fresh: Callable[..., Path], monkeypatch: pytest.MonkeyPatch, cause: str, fix: str
) -> None:
    tamper(monkeypatch, lambda r: {"status": "failed", "cause": cause, "detail": "the detail"})
    answer = asker(fresh())("target")
    assert_not_proven(answer, "engine_failed", 3)
    assert answer.detail == "the detail"
    assert answer.fix.startswith(fix)


def test_a_site_named_twice_fails_the_answer(
    ask: Callable[..., nav.NavAnswer], monkeypatch: pytest.MonkeyPatch
) -> None:
    def doubled(response: dict[str, object]) -> dict[str, object]:
        names = rows(response, "web/src/module.mts")["names"]
        names.append(list(names[0]))
        return response

    tamper(monkeypatch, doubled)
    answer = ask("accounts.list")
    assert_not_proven(answer, "engine_inconsistent")
    assert "names the site at web/src/module.mts:2:31 twice" in answer.detail


def test_counts_that_do_not_add_up_are_refused_with_every_site_listed(
    ask: Callable[..., nav.NavAnswer], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(nav, "counts_add_up", lambda answer: answer.status != "proven")
    answer = ask("accounts.list")
    assert (answer.status, answer.cause) == ("not_proven", "engine_inconsistent")
    assert "do not add up: 11 proven + 2 of other definitions + 2 not proven + 6 not checked" in answer.detail
    # The identifiers and the string the compiler listed; without a check nothing tells the rest apart.
    assert answer.sites == ()
    assert len(residual(answer, "not_proven", "engine")) == LIST_WORDS


def test_a_caller_outside_the_repository_fails_the_answer(
    ask: Callable[..., nav.NavAnswer], monkeypatch: pytest.MonkeyPatch
) -> None:
    def outside(response: dict[str, Any]) -> dict[str, object]:
        response["callers"][0]["file"] = "/elsewhere/caller.ts"
        return response

    tamper(monkeypatch, outside)
    answer = ask("accounts.list", "callers")
    assert_not_proven(answer, "engine_failed")
    assert answer.detail == "the helper named a caller outside the repository"


_NO_REFERENCES_CALL = """
import * as real from "__REAL__";
export * from "__REAL__";
delete real.LanguageService.prototype.getReferencedSymbolsForNode;
"""


def test_a_typescript_package_without_the_references_call_is_refused_at_load(
    fresh: Callable[..., Path], typescript_toolchain: ts_bridge.Toolchain, tmp_path: Path
) -> None:
    assert typescript_toolchain.typescript_dir is not None
    fake = _wrapped_typescript(tmp_path, typescript_toolchain.typescript_dir, None, module=_NO_REFERENCES_CALL)
    before = children()
    answer = direct(fresh(), dataclasses.replace(typescript_toolchain, typescript_dir=fake))
    assert_not_proven(answer, "engine_capability", 3)
    assert "has no LanguageService.getReferencedSymbolsForNode, which navigation relies on" in answer.detail
    assert children() == before


def test_a_file_the_helper_does_not_answer_for_is_not_checked(
    ask: Callable[..., nav.NavAnswer], monkeypatch: pytest.MonkeyPatch
) -> None:
    def forgotten(response: dict[str, Any]) -> dict[str, object]:
        response["files"] = {path: found for path, found in response["files"].items() if not path.endswith(".mts")}
        return response

    tamper(monkeypatch, forgotten)
    answer = ask("accounts.list")
    assert answer.status == "proven"
    assert ("web/src/module.mts", 2) not in lines(answer.sites)
    assert residual(answer, "not_checked", "engine_error") == [("web/src/module.mts", 2, 31)]
    assert nav.counts_add_up(answer)


def test_a_file_that_changes_while_it_is_read_is_no_inconsistency(
    fresh: Callable[..., Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    root = fresh()

    def edited(response: dict[str, object]) -> dict[str, object]:
        (root / "src" / "use.ts").write_text("// moved\n" + IMPORT + "target();\n", encoding="utf-8")
        rows(response, "src/use.ts")["names"].append([3, 1, "proven", -1, 12, 0])
        return response

    tamper(monkeypatch, edited)
    answer = asker(root)("target")
    assert (answer.status, answer.cause) == ("not_proven", "engine_failed")
    assert answer.detail == "src/use.ts changed while it was read"
    assert answer.fix.startswith("run it again")


def test_a_typescript_without_the_calls_the_helper_needs_is_refused(
    fresh: Callable[..., Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    tamper(monkeypatch, lambda r: {"status": "unsupported", "detail": "TypeScript 9.9.9 has no `resolve`"})
    answer = asker(fresh())("target")
    assert_not_proven(answer, "engine_capability", 3)
    assert answer.detail == "TypeScript 9.9.9 has no `resolve`"
    assert 'run "stack-intel setup"' in answer.fix


def test_no_toolchain_gives_the_spelled_sites_and_the_command_that_installs_one(
    fresh: Callable[..., Path],
    typescript_toolchain: ts_bridge.Toolchain,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    root = fresh()
    monkeypatch.setenv(ts_bridge.CACHE_ENV, str(tmp_path / "no-cache"))
    monkeypatch.delenv(ts_bridge.TS_DIR_ENV, raising=False)
    before = children()
    answer = asker(root)("target", side="frontend")
    assert_not_proven(answer, "engine_unavailable", 3)
    assert "stack-intel setup" in answer.fix
    assert children() == before


def test_one_helper_per_call_and_one_batch_of_symbols_per_file(
    ask: Callable[..., nav.NavAnswer], repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    requests = tamper(monkeypatch)
    before = children()
    answer = ask("accounts.list")
    assert len(requests) == 1
    assert children() == before
    (request,) = requests
    # The configured tsconfig first, then the ones beside it.
    assert [Path(config).name for config in request["configs"]] == [
        "tsconfig.app.json",
        "tsconfig.json",
        "tsconfig.test.json",
    ]
    asked = {Path(file).relative_to(repo).as_posix() for file in request["files"]}
    assert "web/scripts/orphan.ts" in asked
    assert not any(file.endswith((".vue", ".html")) for file in asked)
    # One batch for each file with an identifier to classify, and one more for each other project
    # that holds a file with a proven site: the app's and the tests' project share five such files.
    assert answer.requests == 12 <= 2 * len(asked)


def test_the_deadline_covers_the_scan_and_a_scan_it_stops_starts_no_helper(
    ask: Callable[..., nav.NavAnswer], monkeypatch: pytest.MonkeyPatch
) -> None:
    def refuse(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("a helper was started after the deadline")

    # The index is built with a real helper, which no busy machine may stop.
    monkeypatch.setattr(nav_python, "DEADLINE_S", 600.0)
    index_ready = ask("accounts.list")
    assert index_ready.status == "proven"
    now = [0.0]
    read = nav_ts._read

    listing = AnalysisRuntime._repo_files

    # Listing the repository and reading a file take 100 s each, and nothing else moves the clock: other code reads it
    # too, and more on a busy machine. The listing is inside the deadline, which begins with the call.
    def list_slowly(self: AnalysisRuntime, *args: Any, **kwargs: Any) -> Any:
        now[0] += 100.0
        return listing(self, *args, **kwargs)

    def read_slowly(root: Path, rel: str, needle: bytes | None = None) -> object:
        now[0] += 100.0
        return read(root, rel, needle)

    monkeypatch.setattr(nav_python.time, "monotonic", lambda: now[0])
    monkeypatch.setattr(nav_ts, "_read", read_slowly)
    monkeypatch.setattr(AnalysisRuntime, "_repo_files", list_slowly)
    monkeypatch.setattr(nav_python, "DEADLINE_S", 350.0)
    monkeypatch.setattr(ts_bridge, "run_helper", refuse)
    answer = ask("accounts.list")
    assert (answer.status, answer.cause) == ("not_proven", "scan_timeout")
    assert "the 350 s ran out while reading the files: scanned 3 of 20 files" in answer.detail
    assert "again" not in answer.fix
    assert answer.sites == ()
    assert not complete(answer)
    assert "more sites that spell the name are not listed" in answer.detail


def test_a_scan_stops_inside_a_long_file_and_leaves_it_unscanned(fresh: Callable[..., Path]) -> None:
    lines = nav_ts.LINES_PER_CHECK + 10
    root = fresh({"src/a.ts": "target();\n", "src/b.ts": "target();\n" * lines, "src/c.ts": "target();\n"})
    asked = iter([False, False, True])
    scanned = nav_ts.scan(root, ["src/a.ts", "src/b.ts", "src/c.ts"], "target", lambda: next(asked))
    assert (list(scanned.files), scanned.stopped_after) == (["src/a.ts"], 1)


def test_the_helper_gets_the_time_the_scan_left_and_stops_itself_before_it(
    ask: Callable[..., nav.NavAnswer], monkeypatch: pytest.MonkeyPatch
) -> None:
    real_scan = nav_ts.scan

    def slow_scan(*args: Any, **kwargs: Any) -> Any:
        time.sleep(0.3)
        return real_scan(*args, **kwargs)

    requests = tamper(monkeypatch)
    monkeypatch.setattr(nav_ts, "scan", slow_scan)
    assert ask("PageHeader").status == "proven"
    (request,) = requests
    assert 0 < request["timeout_s"] <= nav_python.DEADLINE_S - 0.3
    # A moment of the wall clock, so the helper's own start counts against it.
    stops_in = request["deadline_at_ms"] / 1000 - time.time()
    assert stops_in <= request["timeout_s"] - nav_ts.HELPER_MARGIN_S + 0.01


def test_a_helper_that_reaches_its_deadline_says_what_it_had_left(
    ask: Callable[..., nav.NavAnswer], monkeypatch: pytest.MonkeyPatch
) -> None:
    # No time is the helper's: it stops at its first look at the clock.
    monkeypatch.setattr(nav_ts, "HELPER_MARGIN_S", nav_python.DEADLINE_S)
    before = children()
    answer = ask("accounts.list")
    assert_not_proven(answer, "engine_timeout")
    assert answer.detail.startswith("the helper stopped at the 10 s deadline while ")
    assert "again" not in answer.fix
    assert children() == before


def test_the_deadline_is_checked_in_the_work_after_the_helpers_answer(
    ask: Callable[..., nav.NavAnswer], monkeypatch: pytest.MonkeyPatch
) -> None:
    real_clock = time.monotonic
    late = [0.0]

    def answered_then_the_deadline_passes(response: dict[str, object]) -> dict[str, object]:
        late[0] = 100.0
        return response

    tamper(monkeypatch, answered_then_the_deadline_passes)
    monkeypatch.setattr(nav_python.time, "monotonic", lambda: real_clock() + late[0])
    answer = ask("accounts.list")
    assert (answer.status, answer.cause) == ("not_proven", "engine_timeout")
    assert answer.sites == ()
    assert not complete(answer)


def test_a_call_that_waits_out_its_deadline_for_a_helper_is_busy_and_starts_none(
    ask: Callable[..., nav.NavAnswer], monkeypatch: pytest.MonkeyPatch
) -> None:
    assert ask("accounts.list").status == "proven"
    held = threading.BoundedSemaphore(1)
    monkeypatch.setattr(ts_bridge, "_slots", held)
    # Long enough for the scan, which the deadline also covers, on a loaded runner.
    monkeypatch.setattr(nav_python, "DEADLINE_S", 2.0)
    before = children()
    assert held.acquire()
    began = time.monotonic()
    answer = within(5, lambda: ask("accounts.list"))
    took = time.monotonic() - began
    assert_not_proven(answer, "engine_busy")
    # The wait that happened, not the deadline's length: never more than the call itself (plus the
    # rounding to one decimal).
    waited = re.fullmatch(r"busy: waited (\d+\.\d) s for one of the 2 helpers that run at once", answer.detail)
    assert waited is not None
    assert float(waited.group(1)) <= took + 0.05
    assert children() == before
    held.release()
    monkeypatch.setattr(nav_python, "DEADLINE_S", 10.0)
    assert ask("accounts.list").status == "proven"
    # The slot is given back after an answer and after a failure.
    assert held.acquire(blocking=False)


@pytest.mark.os_dependent
def test_helpers_of_every_mode_share_the_slots(
    typescript_toolchain: ts_bridge.Toolchain, monkeypatch: pytest.MonkeyPatch
) -> None:
    running, most = [0], [0]
    lock = threading.Lock()
    release = threading.Event()

    def run(command: list[str], **_arguments: Any) -> subprocess.CompletedProcess[bytes]:
        with lock:
            running[0] += 1
            most[0] = max(most[0], running[0])
        release.wait(5)
        with lock:
            running[0] -= 1
        return subprocess.CompletedProcess(command, 0, b"{}", b"")

    def helper(mode: ts_bridge.HelperMode, done: list[str]) -> None:
        with pytest.raises(ts_bridge.HelperError) as failed:
            ts_bridge.run_helper(typescript_toolchain, mode, {}, timeout_s=5, run=run)
        done.append(failed.value.step)

    done: list[str] = []
    modes: tuple[ts_bridge.HelperMode, ...] = ("facts", "routes", "nav", "facts", "routes")
    threads = [threading.Thread(target=helper, args=(mode, done), daemon=True) for mode in modes]
    for thread in threads:
        thread.start()
    time.sleep(0.2)

    def busy() -> tuple[ts_bridge.HelperError, float]:
        start = time.monotonic()
        with ts_bridge.helper_deadline(start + 0.2), pytest.raises(ts_bridge.HelperError) as failed:
            ts_bridge.run_helper(typescript_toolchain, "nav", {}, timeout_s=5, run=run)
        return failed.value, time.monotonic() - start

    # A `nav` helper gives up at its deadline, saying how long it waited; the others wait on.
    error, took = within(3, busy)
    # The wait is timed from when the request is ready, so a slow machine prints it above or below
    # the 0.2 s deadline; it can never exceed the call itself (plus the rounding to one decimal).
    waited = re.search(r"waited (\d+\.\d) s for one of the 2 helpers", error.detail)
    assert error.step == "busy"
    assert waited is not None
    assert float(waited.group(1)) <= took + 0.05
    assert most[0] == ts_bridge.MAX_HELPERS == running[0]
    assert done == []
    release.set()
    for thread in threads:
        thread.join()
    assert most[0] == ts_bridge.MAX_HELPERS
    assert len(done) == 5
    assert "busy" not in done
    # A run that ends in an error gives its slot back.
    for _ in range(ts_bridge.MAX_HELPERS + 1):
        within(3, lambda: helper("nav", done))


BOTH = {
    "app/store.py": (
        "class Store:\n    def call(self):\n        return 1\n\n\ndef helper():\n    return Store().call()\n"
    ),
    "src/store.ts": "export interface Store { items: string[] }\n",
    "src/words.ts": "// helper is a word here\nexport const words = 1;\n",
}


def broken_index(
    runtime: AnalysisRuntime, step: ts_bridge.HelperStep = "exit", *, stopped: str = ""
) -> list[float | None]:
    """Make the helper run that reads the TypeScript definitions fail. Returns the deadline of each try."""
    deadlines: list[float | None] = []

    def run(
        _toolchain: ts_bridge.Toolchain, mode: ts_bridge.HelperMode, _request: dict[str, object], **_arguments: Any
    ) -> dict[str, object]:
        deadlines.append(ts_bridge._deadline.get())
        raise ts_bridge.HelperError(mode, step, "boom", stopped=stopped)

    runtime.facts_cache()._run_helper = run
    return deadlines


def runtime_of(root: Path) -> AnalysisRuntime:
    return AnalysisRuntime(root, ConfigFile.locate(root), [])


def built(runtime: AnalysisRuntime) -> AnalysisRuntime:
    """The runtime with its TypeScript index read, as `symbol_resolve` reads it: without a deadline."""
    runtime.resolve_symbol("anything", side="frontend", kind=None, file_hint=None)
    return runtime


def refs(runtime: AnalysisRuntime, name: str, side: str = "both", at: str | None = None) -> nav.NavAnswer:
    return runtime.symbol_refs(name, view="references", at=at, file_hint=None, side=side)


def test_a_name_no_typescript_file_spells_starts_no_helper(fresh: Callable[..., Path]) -> None:
    runtime = runtime_of(fresh(BOTH))
    tries = broken_index(runtime)
    answer = refs(runtime, "Store.call")
    assert answer.status == "proven"
    assert answer.engine.startswith("ty ")
    assert answer.unchecked == ()
    assert places(answer.sites) == [("app/store.py", 7, 20)]
    assert tries == []
    # Asked of TypeScript alone, there is nothing to ask about.
    alone = refs(runtime, "Store.call", side="frontend")
    assert alone.status == "not_found"
    assert alone.detail == "`call` is not written in a TypeScript or JavaScript file"
    assert refs(runtime, "call", at="src/store.ts:1").detail == "`call` is not written on src/store.ts:1"
    assert tries == []


def test_an_owner_of_the_same_name_without_the_member_is_no_second_definition(fresh: Callable[..., Path]) -> None:
    """Python has `Store.call`, TypeScript an `interface Store` and, elsewhere, the word `call`."""
    root = fresh({**BOTH, "src/calls.ts": "declare const phone: { call(): void };\nphone.call();\n"})
    runtime = built(runtime_of(root))
    answer = refs(runtime, "Store.call")
    assert answer.status == "proven"
    assert places(answer.sites) == [("app/store.py", 7, 20)]
    assert answer.unchecked == ()
    assert complete(answer)
    # With the member, the name is two definitions.
    (root / "src" / "store.ts").write_text("export interface Store { call(): void }\n", encoding="utf-8")
    both = refs(built(runtime), "Store.call")
    assert both.status == "ambiguous"
    assert [(c.file, c.line, c.container) for c in both.candidates] == [
        ("app/store.py", 2, "Store"),
        ("src/store.ts", 1, "Store"),
    ]


def test_definitions_that_cannot_be_read_keep_what_python_proves(fresh: Callable[..., Path]) -> None:
    runtime = runtime_of(fresh(BOTH))
    tries = broken_index(runtime)
    # Python defines it, and a TypeScript file spells it: Python's answer, and what was not looked at.
    # No helper is started for TypeScript's index then: only what is built is read.
    answer = refs(runtime, "helper")
    assert answer.status == "proven"
    assert answer.engine.startswith("ty ")
    assert answer.sites == ()
    (note,) = answer.unchecked
    assert note.startswith("TypeScript: its index is not built for 1 of the 1 files that spell `helper`. Fix: ")
    assert not complete(answer)
    assert f"not checked: {note}" in text_of(answer)
    assert tries == []
    began = time.monotonic()
    # Asked of TypeScript: the failure answer, with every place the name is spelled.
    asked = refs(runtime, "target", side="frontend")
    text = assert_not_proven(asked, "engine_failed", 3)
    assert asked.detail == "the helper did not answer: boom (step 'exit')"
    assert "Fix: " in text
    assert places(asked.residuals[0].sites) == [("src/def.ts", 1, 17), ("src/use.ts", 1, 10), ("src/use.ts", 2, 1)]
    assert refs(runtime, "target", at="src/def.ts:1").cause == "engine_failed"
    # No definition in Python, and TypeScript unknown.
    nowhere = refs(runtime, "target")
    assert_not_proven(nowhere, "engine_failed", 3)
    assert nowhere.detail.startswith("no definition in Python; TypeScript not checked: the helper did not answer")
    # Each helper ran inside its call's deadline.
    assert len(tries) == 3
    assert all(t is not None and 0 < t - began <= nav_python.DEADLINE_S + 1 for t in tries)


def test_definitions_not_read_by_the_deadline_name_the_command_that_reads_them(
    fresh: Callable[..., Path], facts_kept: bool
) -> None:
    runtime = runtime_of(fresh(BOTH))
    broken_index(runtime, "timeout")
    answer = refs(runtime, "target", side="frontend")
    assert_not_proven(answer, "engine_timeout", 3)
    assert answer.detail == "the TypeScript definitions were not read within the 10 s deadline"
    assert answer.fix == INDEX_FIX[facts_kept].format(name="target")
    broken_index(runtime, "timeout", stopped="while answering the facts request (for 9.8 s)")
    told = refs(runtime, "target", side="frontend")
    assert told.detail == f"{answer.detail}: the helper was stopped while answering the facts request (for 9.8 s)"
    broken_index(runtime, "busy")
    busy = refs(runtime, "target", side="frontend")
    assert busy.cause == "engine_busy"
    assert busy.fix == answer.fix


@pytest.mark.usefixtures("ctime_follows_mtime")
def test_a_name_python_defines_is_answered_whatever_the_state_of_typescripts_index(
    fresh: Callable[..., Path], monkeypatch: pytest.MonkeyPatch, facts_kept: bool
) -> None:
    """A TypeScript file spells the name, every helper slot is taken, and the index is not built:
    the answer is Python's, at once, with what was not looked at.
    """
    root = settled(
        fresh({"tool.py": "def pyonly():\n    return 1\n\n\npyonly()\n", "src/note.ts": "// pyonly\nexport {};\n"})
    )
    held = threading.BoundedSemaphore(1)
    monkeypatch.setattr(ts_bridge, "_slots", held)
    assert held.acquire()
    runtime = runtime_of(root)
    began = time.monotonic()
    answer = within(5, lambda: refs(runtime, "pyonly"))
    assert time.monotonic() - began < 3
    assert answer.status == "proven"
    assert places(answer.sites) == [("tool.py", 5, 1)]
    assert not complete(answer)
    (note,) = answer.unchecked
    assert note == (
        "TypeScript: its index is not built for 1 of the 1 files that spell `pyonly`. Fix: "
        + INDEX_FIX[facts_kept].format(name="pyonly")
    )
    # Built, the index is read without a helper, so the slots being taken changes nothing.
    held.release()
    if facts_kept:
        assert cli.main(["dump", "symbols", "--repo-root", str(root), "pyonly", "--side", "frontend"]) == 0
        fact_store.close_shared()
        runtime = runtime_of(root)
    else:
        runtime.resolve_symbol("pyonly", side="frontend", kind=None, file_hint=None)
    assert held.acquire()
    warm = within(5, lambda: refs(runtime, "pyonly"))
    assert warm.status == "proven"
    assert warm.unchecked == ()
    assert complete(warm)
    held.release()


def test_python_definitions_keep_the_note_when_typescripts_runtime_cannot_start(
    fresh: Callable[..., Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    shop = "class Shop:\n    def call(self):\n        return 2\n"
    root = fresh({**BOTH, "app/shop.py": shop, "src/klass.ts": "export class Shop { call() { return 1; } }\n"})
    monkeypatch.setenv(ts_bridge.NODE_ENV, str(root / "no-such-node"))
    answer = refs(runtime_of(root), "call")
    assert answer.status == "ambiguous"
    assert [c.file for c in answer.candidates] == ["app/shop.py", "app/store.py"]
    (note,) = answer.unchecked
    assert note.startswith(f"TypeScript: {ts_bridge.NODE_ENV}=")
    assert f"not checked: {note}" in text_of(answer)


def test_the_command_installs_no_typescript_and_names_the_command_that_does(
    fresh: Callable[..., Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A first-use install runs past the deadline, so `refs` answers without it, Python's question included."""
    root = fresh({"tool.py": "def pyonly():\n    return 1\n\n\npyonly()\n", "src/note.ts": "// pyonly\nexport {};\n"})
    monkeypatch.setenv(ts_bridge.CACHE_ENV, str(tmp_path / "no-install-yet"))
    monkeypatch.delenv(ts_bridge.TS_DIR_ENV, raising=False)
    monkeypatch.delenv(provision.NO_AUTO_ENV, raising=False)
    monkeypatch.setattr(provision, "_install", lambda *_arguments: pytest.fail("refs started an install"))
    assert cli.main(["refs", "--repo-root", str(root), "pyonly", "--json"]) == 0
    python = json.loads(capsys.readouterr().out)
    assert python["status"] == "proven"
    assert python["reference_count"] == 1
    (note,) = python["unchecked"]
    assert note.startswith("TypeScript: ")
    assert "stack-intel setup" in note
    assert cli.main(["refs", "--repo-root", str(root), "target", "--side", "frontend", "--json"]) == 0
    typescript = json.loads(capsys.readouterr().out)
    assert (typescript["status"], typescript["cause"]) == ("not_proven", "engine_unavailable")
    assert "stack-intel setup" in typescript["fix"]


def test_a_call_waits_for_another_analysis_no_longer_than_its_deadline(
    fresh: Callable[..., Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    runtime = runtime_of(fresh({"tool.py": "print(target)\n"}))
    assert refs(runtime, "target").status == "proven"
    holding, done = threading.Event(), threading.Event()

    def hold() -> None:
        with runtime._lock:
            holding.set()
            done.wait(10)

    other = threading.Thread(target=hold)
    other.start()
    assert holding.wait(5)
    # Long enough for the repository listing and the scans, which the deadline also covers, on a loaded runner.
    monkeypatch.setattr(nav_python, "DEADLINE_S", 2.0)
    began = time.monotonic()
    answer = refs(runtime, "target")
    waited = time.monotonic() - began
    done.set()
    other.join()
    assert (answer.status, answer.cause) == ("not_proven", "engine_busy")
    assert 2.0 <= waited < 5
    assert answer.detail == "busy: another analysis of this repository ran for the whole 2 s; no engine was asked"
    assert not complete(answer)
    assert "again" in answer.fix
    # The files were read while it waited, so the places that spell the name are listed.
    spelled = [("tool.py", 1, 7), ("src/def.ts", 1, 17), ("src/use.ts", 1, 10), ("src/use.ts", 2, 1)]
    assert places(answer.residuals[0].sites) == spelled
    assert nav.counts_add_up(answer)
    monkeypatch.setattr(nav_python, "DEADLINE_S", 10.0)
    assert refs(runtime, "target").status == "proven"


def test_the_toolchain_is_found_whatever_options_the_caller_runs_node_with(
    fresh: Callable[..., Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    root = fresh()
    monkeypatch.setenv("NODE_OPTIONS", "--require /nonexistent/preload.cjs")
    monkeypatch.setenv("BUN_OPTIONS", "--preload /nonexistent/preload.cjs")
    assert ts_bridge.find_toolchain(root).available
    assert refs(runtime_of(root), "target").status == "proven"


_NEVER_ANSWERS_AND_STAYS_BUSY = r"""
  createSnapshot() {
    process.kill(this.client.process.pid, "SIGSTOP");
    return new Promise(() => {});
  }
"""

# The compiler dies holding the request, cut off from the client first so that no answer arrives.
_DIES_OPENING_THE_PROJECTS = r"""
  async createSnapshot(...args) {
    const child = this.client.process;
    child.stdout.removeAllListeners("data");
    const request = super.createSnapshot(...args);
    setTimeout(() => child.kill("SIGKILL"), 25);
    return request;
  }
"""

# The compiler does nothing with the request for the snapshot until more arrives on its stdin, as
# when a garbage collection of its Go runtime misses the thread that reads stdin (golang/go#81759).
# The request's bytes, and those of every message after it, stay in the helper: for good, or
# until the helper sends a next message.
_WAITS_FOR_ITS_STDIN = r"""
  createSnapshot(...args) {
    const connection = this.client.connection;
    const stdin = this.client.process.stdin;
    const write = stdin.write;
    const send = connection.sendRequest;
    const kept = [];
    let asked = false;
    stdin.write = (...call) => kept.push(call);
    connection.sendRequest = (type, ...rest) => {
      const answer = send.call(connection, type, ...rest);
      if (!asked) asked = type.method === "createSnapshot";
      else if (__A_MESSAGE_WAKES_IT__) {
        connection.sendRequest = send;
        stdin.write = write;
        for (const call of kept) stdin.write(...call);
      }
      return answer;
    };
    return super.createSnapshot(...args);
  }
"""


@pytest.fixture
def pid_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    path = tmp_path / "compiler-pids.txt"
    monkeypatch.setenv(PIDS_ENV, str(path))
    yield path
    for pid in _compiler_pids(path):
        with contextlib.suppress(OSError):
            os.kill(pid, signal.SIGKILL)


def wrapped(tmp_path: Path, toolchain: ts_bridge.Toolchain, body: str) -> ts_bridge.Toolchain:
    assert toolchain.typescript_dir is not None
    return dataclasses.replace(toolchain, typescript_dir=_wrapped_typescript(tmp_path, toolchain.typescript_dir, body))


@pytest.mark.os_dependent
def test_a_helper_that_never_answers_is_stopped_at_the_deadline_with_its_compiler(
    fresh: Callable[..., Path], typescript_toolchain: ts_bridge.Toolchain, tmp_path: Path, pid_file: Path
) -> None:
    root = fresh()
    toolchain = wrapped(tmp_path, typescript_toolchain, _NEVER_ANSWERS_AND_STAYS_BUSY)
    before = children()
    started = time.monotonic()
    answer = direct(root, toolchain, deadline_s=2.0)
    assert time.monotonic() - started < 2.0 + 1.0
    assert_not_proven(answer, "engine_timeout", 3)
    assert answer.detail.startswith("the helper was stopped at the 2 s deadline ")
    assert "again" not in answer.fix
    assert children() == before
    _assert_compilers_gone(pid_file, started=1)


@pytest.mark.os_dependent
def test_a_compiler_that_waits_for_its_stdin_gets_a_message_and_answers(
    fresh: Callable[..., Path], typescript_toolchain: ts_bridge.Toolchain, tmp_path: Path, pid_file: Path
) -> None:
    """While the helper waits for an answer it has no request to send, so only its pings reach
    a compiler that waits for one.
    """
    root = fresh()
    body = _WAITS_FOR_ITS_STDIN.replace("__A_MESSAGE_WAKES_IT__", "true")
    answer = direct(root, wrapped(tmp_path, typescript_toolchain, body))
    assert answer.status == "proven", (answer.cause, answer.detail)
    assert answer == direct(root, typescript_toolchain)


@pytest.mark.os_dependent
def test_a_stopped_helper_says_what_it_was_doing_and_what_its_compiler_owed(
    fresh: Callable[..., Path], typescript_toolchain: ts_bridge.Toolchain, tmp_path: Path, pid_file: Path
) -> None:
    """The deadline leaves a helper on a busy machine the second a ping must go unanswered to be named."""
    root = fresh()
    body = _WAITS_FOR_ITS_STDIN.replace("__A_MESSAGE_WAKES_IT__", "false")
    answer = direct(root, wrapped(tmp_path, typescript_toolchain, body), deadline_s=8.0)
    assert_not_proven(answer, "engine_timeout", 3)
    seconds = r"\d\.\d s"
    assert re.match(
        rf"the helper was stopped at the 8 s deadline while opening the projects \(for {seconds}\); "
        rf"the compiler had not answered createSnapshot for {seconds}, nor a ping for {seconds}",
        answer.detail,
    ), answer.detail


@pytest.mark.os_dependent
def test_a_compiler_that_dies_gives_the_not_proven_answer_and_leaves_no_process(
    fresh: Callable[..., Path], typescript_toolchain: ts_bridge.Toolchain, tmp_path: Path, pid_file: Path
) -> None:
    root = fresh()
    toolchain = wrapped(tmp_path, typescript_toolchain, _DIES_OPENING_THE_PROJECTS)
    before = children()
    answer = direct(root, toolchain)
    assert_not_proven(answer, "engine_failed", 3)
    assert "the compiler process exited (SIGKILL)" in answer.detail
    assert children() == before
    _assert_compilers_gone(pid_file, started=1)


_CALLER = """
import pickle, sys
from pathlib import Path
from stack_intel import nav_ts

with open(sys.argv[1], "rb") as stream:
    root, toolchain, candidate = pickle.load(stream)
nav_ts.navigate(root, "target", [candidate], [], {"src/def.ts", "src/use.ts", "tsconfig.json"},
                toolchain=toolchain, frontend_root=".", tsconfig="tsconfig.json", deadline_s=60.0)
"""


@pytest.mark.os_dependent
def test_a_killed_caller_leaves_neither_helper_nor_compiler(
    fresh: Callable[..., Path], typescript_toolchain: ts_bridge.Toolchain, tmp_path: Path, pid_file: Path
) -> None:
    """The helper waits on a compiler that is stopped, and the process that asked is killed with its group."""
    root = fresh()
    toolchain = wrapped(tmp_path, typescript_toolchain, _NEVER_ANSWERS_AND_STAYS_BUSY)
    call = tmp_path / "call.pickle"
    call.write_bytes(pickle.dumps((root, toolchain, TARGET)))
    errors = tmp_path / "caller-stderr.txt"
    with errors.open("wb") as stderr:
        caller = subprocess.Popen(
            [sys.executable, "-c", _CALLER, str(call)], stdout=subprocess.DEVNULL, stderr=stderr, start_new_session=True
        )
    try:
        deadline = time.monotonic() + 30
        while not _compiler_pids(pid_file) and caller.poll() is None and time.monotonic() < deadline:
            time.sleep(0.02)
        assert caller.poll() is None, errors.read_text(encoding="utf-8")
        (compiler,) = _compiler_pids(pid_file)
        helper = int(
            subprocess.run(
                ["ps", "-o", "ppid=", "-p", str(compiler)], capture_output=True, text=True, check=True
            ).stdout
        )
    finally:
        os.killpg(caller.pid, signal.SIGKILL)
        caller.wait()
    killed = time.monotonic()
    while (alive(helper) or alive(compiler)) and time.monotonic() - killed < 2.0:
        time.sleep(0.02)
    assert (alive(helper), alive(compiler)) == (False, False)


def test_the_answer_does_not_depend_on_the_environment_or_the_directory_it_is_asked_from(
    fresh: Callable[..., Path],
    typescript_toolchain: ts_bridge.Toolchain,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = fresh()
    plain = direct(root, typescript_toolchain)
    assert plain.status == "proven"
    assert len(plain.sites) == 2
    elsewhere = tmp_path / "elsewhere"
    write_bun_traps(elsewhere)
    preload = elsewhere / "preload.cjs"
    monkeypatch.chdir(elsewhere)
    monkeypatch.setenv("NODE_OPTIONS", f"--require {preload}")
    monkeypatch.setenv("NODE_PATH", str(elsewhere / "node_modules"))
    monkeypatch.setenv("BUN_OPTIONS", f"--preload {preload}")
    monkeypatch.setenv("BUN_CONFIG_FILE", str(elsewhere / "bunfig.toml"))
    monkeypatch.setenv("TS_NODE_PROJECT", str(elsewhere / "tsconfig.json"))
    monkeypatch.setenv("TS_NODE_COMPILER_OPTIONS", '{"paths": {"*": ["./hijack.cjs"]}}')
    assert direct(root, typescript_toolchain) == plain
    assert sprung(elsewhere) == []


def test_the_helper_runs_nothing_the_repository_holds(
    fresh: Callable[..., Path], typescript_toolchain: ts_bridge.Toolchain
) -> None:
    root = fresh()
    plain = direct(root, typescript_toolchain)
    write_bun_traps(root, paths=None)
    write_bun_traps(root / "src", paths=None)
    trapped = direct(root, typescript_toolchain)
    assert sprung(root) == []
    assert sprung(root / "src") == []
    assert (trapped.status, trapped.sites) == ("proven", plain.sites)


def test_node_and_bun_give_the_same_answers(repo: Path, typescript_toolchain: ts_bridge.Toolchain) -> None:
    bun = dataclasses.replace(typescript_toolchain, runtime=bun_binary(), runtime_kind="bun")
    node = ts_bridge.find_toolchain(repo, env={k: v for k, v in os.environ.items() if k != ts_bridge.NODE_ENV})
    if node.runtime_kind != "node":
        pytest.skip("this job has no Node.js")
    visible = set(
        subprocess.run(["git", "ls-files", "-co"], cwd=repo, capture_output=True, text=True, check=True).stdout.split()
    )

    def answers(toolchain: ts_bridge.Toolchain) -> list[nav.NavAnswer]:
        asked = []
        questions: list[tuple[str, str, int, nav.View]] = [
            ("accounts.list", "web/src/lib/api.ts", 4, "references"),
            ("accounts.list", "web/src/lib/api.ts", 4, "callers"),
            ("PageHeader", "web/src/components/page-header.tsx", 1, "callers"),
            ("Base.run", "web/src/lib/shapes.ts", 4, "references"),
        ]
        for name, file, line, view in questions:
            candidate = nav.Candidate(file, line, "function", "member", None, "")
            asked.append(
                nav_ts.navigate(
                    repo,
                    name,
                    [candidate],
                    [],
                    visible,
                    toolchain=toolchain,
                    frontend_root="web",
                    tsconfig="web/tsconfig.app.json",
                    view=view,
                    at=f"{file}:{line}",
                )
            )
        return asked

    under_node, under_bun = answers(node), answers(bun)
    assert [answer.status for answer in under_node] == ["proven"] * 4
    assert under_node == under_bun


def test_the_text_of_an_answer(ask: Callable[..., nav.NavAnswer]) -> None:
    text = text_of(ask("accounts.list"), limit=None)
    assert text.startswith(
        "accounts.list  web/src/lib/api.ts:4\n"
        "  list(): Account[]\n"
        "11 references in 6 files (whole project, from disk; typescript 7."
    )
    assert "    web/src/lib/uses.ts: 6,7,16,18,21\n" in text
    assert "not proven: 1 site where the receiver has no known type:\n    web/src/lib/uses.ts: 20\n" in text
    assert "other definitions: 2 sites of another `list`: " in text
    assert "not proven: 4 strings mention `list` (rename by hand):" in text
    payload = presenters.navigation(queries.symbol_refs(ask("accounts.list"), limit=None)).payload
    assert payload["counts"]["identifier_sites"] == sum(
        payload["counts"][key] for key in ("proven", "other_definition", "not_proven", "not_checked")
    )


def test_a_name_used_everywhere_fits_the_default_budgets(fresh: Callable[..., Path]) -> None:
    uses = "".join(f"  target(); // {line}\n" for line in range(40))
    files = {
        f"src/bulk_{number:02}.ts": f"{IMPORT}declare const loose: any;\nexport function many(): void {{\n{uses}"
        "  loose.target();\n}\n"
        for number in range(60)
    }
    root = fresh(files)
    ask = asker(root)
    answer = ask("target")
    assert len(answer.sites) == 2 + 60 * 41
    assert nav.counts_add_up(answer)
    references = text_of(answer, budget=nav.TEXT_BUDGET["references"])
    assert len(references) <= nav.TEXT_BUDGET["references"]
    assert "more files" in references
    callers = text_of(ask("target", "callers"), budget=nav.TEXT_BUDGET["callers"])
    assert len(callers) <= nav.TEXT_BUDGET["callers"]
    assert "more callers" in callers


def test_sites_past_the_cap_are_not_checked(fresh: Callable[..., Path], monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(nav_ts, "MAX_RESIDUAL", 3)
    lines_ = "".join(f"loose.target(); // {n}\n" for n in range(8))
    root = fresh({"src/loose.ts": "declare const loose: any;\n" + lines_ + "export {};\n"})
    answer = asker(root)("target")
    assert reasons(answer) == {"unknown_receiver": 3, "too_common": 5}
    assert nav.counts_add_up(answer)
    assert not complete(answer)


def test_the_tool_and_the_command_answer_for_typescript(
    repo: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(tool_answers, "runtime", AnalysisRuntime(repo, ConfigFile.locate(repo), []))
    text = mcp_server.symbol_refs("accounts.list")
    assert text.startswith("accounts.list  web/src/lib/api.ts:4\n")
    assert "11 references in 6 files" in text
    payload = json.loads(mcp_server.symbol_refs("PageHeader", view="callers", output_format="json"))
    assert payload["status"] == "proven"
    assert payload["caller_count"] == 2
    code = cli.main(["refs", "--repo-root", str(repo), "Account.display_name", "--json"])
    printed = json.loads(capsys.readouterr().out)
    assert code == 0
    assert printed["reference_count"] == 7
    assert printed["complete"] is False
    assert cli.main(["refs", "--repo-root", str(repo), "twice"]) == 1


def test_the_card_sends_references_and_callers_to_stack_intel_and_rename_impact_to_lsp() -> None:
    assert agent_card.PROVIDES["nav.references"]["typescript"] == "stack-intel"
    assert agent_card.PROVIDES["nav.callers"]["typescript"] == "stack-intel"
    for key in ("nav.rename_impact", "nav.rename_edits", "nav.type", "nav.diagnostics"):
        assert agent_card.PROVIDES[key]["typescript"] == "lsp"


@pytest.mark.budget
@pytest.mark.parametrize(
    ("files", "uses", "cause"),
    [(90, 200_000, "scan_timeout"), (12, 60_000, "engine_timeout")],
    ids=["the-scan-is-stopped", "the-helper-is-stopped"],
)
def test_a_call_on_a_large_tree_ends_within_half_a_second_of_its_deadline(
    fresh: Callable[..., Path], typescript_toolchain: ts_bridge.Toolchain, files: int, uses: int, cause: str
) -> None:
    body = IMPORT + "target();\n" * uses
    root = fresh({f"src/m{number:03}.ts": body for number in range(files)})
    started = time.perf_counter()
    answer = direct(root, typescript_toolchain, deadline_s=2.0)
    seconds = time.perf_counter() - started
    print(f"\n{seconds:.2f}s for a 2 s deadline on {len(body) * files >> 20} MB")
    assert seconds <= 2.5
    assert (answer.status, answer.cause) == ("not_proven", cause)
    assert answer.sites == ()
    assert not complete(answer)


@pytest.mark.budget
def test_a_call_with_a_warm_index_meets_the_time_budget(ask: Callable[..., nav.NavAnswer]) -> None:
    ask("accounts.list")
    seconds = []
    for _ in range(20):
        started = time.perf_counter()
        assert ask("accounts.list").status == "proven"
        seconds.append(time.perf_counter() - started)
    p50, p95 = statistics.median(seconds), sorted(seconds)[18]
    print(f"\np50 {p50:.3f}s p95 {p95:.3f}s")
    assert p50 <= 0.6
    assert p95 <= 1.5
