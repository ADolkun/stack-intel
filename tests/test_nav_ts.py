"""`symbol_refs` for TypeScript and JavaScript against the installed TypeScript: what is proven, what
is listed as not proven, and that every helper failure gives the not-proven answer.

The whole file runs under the runtime ``STACK_INTEL_NODE`` names (Node.js or Bun). With
``STACK_INTEL_TEST_BUN`` set, one test also compares the two runtimes' answers.
"""

from __future__ import annotations

import dataclasses
import json
import os
import pickle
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

from stack_intel import agent_card, cli, nav, nav_python, nav_ts, presenters, queries, ts_bridge
from stack_intel import server as mcp_server
from stack_intel.analysis_runtime import AnalysisRuntime
from stack_intel.config import ConfigFile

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
    runtime = AnalysisRuntime(root, ConfigFile.locate(root), [])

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


TARGET = nav.Candidate("src/def.ts", 1, "function", "module", None, "export function target(): void")


def direct(root: Path, toolchain: ts_bridge.Toolchain, name: str = "target", **arguments: Any) -> nav.NavAnswer:
    """``nav_ts.navigate`` over a ``SMALL`` repository, with the toolchain given."""
    visible = set(subprocess.run(["git", "ls-files", "-co"], cwd=root, capture_output=True, text=True).stdout.split())
    arguments = {"toolchain": toolchain, "frontend_root": ".", "tsconfig": "tsconfig.json", **arguments}
    return nav_ts.navigate(root, name, [TARGET], [], visible, **arguments)


def tamper(monkeypatch: pytest.MonkeyPatch, change: Callable[[dict], dict] = lambda response: response) -> list[dict]:
    """Put ``change`` between the helper's ``nav`` answer and its reader. Returns the requests made."""
    real = ts_bridge.run_helper
    requests: list[dict] = []

    def run(toolchain: ts_bridge.Toolchain, mode: ts_bridge.HelperMode, request: dict, **arguments: Any) -> dict:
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


def text_of(answer: nav.NavAnswer, limit: int | None = nav.DEFAULT_FILES, budget: int | None = None) -> str:
    return presenters.navigation(queries.symbol_refs(answer, limit=limit), budget=budget).text


def complete(answer: nav.NavAnswer) -> bool:
    return queries.symbol_refs(answer, limit=None).analysis["complete"]


def children() -> list[int]:
    listed = subprocess.run(["pgrep", "-P", str(os.getpid())], capture_output=True, text=True).stdout.split()
    return sorted(int(pid) for pid in listed)


# ── What is proven, case by case ─────────────────────────────────────────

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


def test_a_member_through_aliases_re_exports_and_every_kind_of_file(ask: Callable[..., nav.NavAnswer]) -> None:
    answer = ask("accounts.list")
    assert answer.status == "proven" and answer.engine.startswith("typescript 7.")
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
    assert answer.identifier_sites == 21 and answer.comments == 2 and nav.counts_add_up(answer)
    assert not complete(answer)


def test_a_module_mock_is_a_stand_in_and_never_a_reference(ask: Callable[..., nav.NavAnswer]) -> None:
    answer = ask("accounts.list")
    assert residual(answer, "not_proven", "module_mock") == [("web/tests/mocked.test.ts", 6, 15)]
    assert ("web/tests/mocked.test.ts", 6) not in lines(answer.sites)
    text = text_of(answer, limit=None)
    assert "not proven: 1 site in 1 file that replace the module with a mock (stand-ins for `list`):" in text
    # Under the name alone, every `list` of the factory may stand in for it.
    by_use = ask("list", at="web/src/lib/uses.ts:7")
    assert residual(by_use, "not_proven", "module_mock") == [
        ("web/tests/mocked.test.ts", 6, 15),
        ("web/tests/mocked.test.ts", 8, 12),
    ]
    assert residual(ask("accounts"), "not_proven", "module_mock") == [("web/tests/mocked.test.ts", 6, 3)]


def test_a_member_of_a_mock_factory_is_no_second_definition_of_the_modules_own(
    ask: Callable[..., nav.NavAnswer],
) -> None:
    """The index holds `list: async () => []` of the factory as a definition of `accounts.list`."""
    answer = ask("accounts.list")
    assert answer.status == "proven" and answer.target is not None and answer.target.file == "web/src/lib/api.ts"
    # at= still reaches the stand-in.
    stand_in = ask("accounts.list", at="web/tests/mocked.test.ts:6")
    assert stand_in.target is not None and stand_in.target.file == "web/tests/mocked.test.ts"
    assert stand_in.sites == () and ("accounts.list web/src/lib/api.ts:4", 10) in stand_in.residuals[1].owners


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
    assert answer.status == "proven" and answer.target is not None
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
    assert lines(tuple(r for r in answer.residuals if r.reason == "another_definition")[0].sites) == {
        ("web/src/lib/shapes.ts", 26),  # a parameter of the same name
        ("web/src/lib/shapes.ts", 31),  # the other member of the union's type
        ("web/src/lib/shapes.ts", 32),  # an untyped object
        ("web/src/lib/shapes.ts", 36),  # the local the destructuring declared
    }
    assert answer.identifier_sites == 12 and nav.counts_add_up(answer)
    # at= may name the line of the owner.
    by_owner = ask("Account.display_name", at="web/src/types.ts:1")
    assert by_owner.target == answer.target and by_owner.sites == answer.sites
    assert ask("Account.nope").status == "not_found"
    assert "has no member `nope`" in ask("Account.nope").detail


def test_a_component_in_jsx(ask: Callable[..., nav.NavAnswer]) -> None:
    answer = ask("PageHeader")
    assert answer.target is not None and answer.target.kind == "component"
    assert places(answer.sites) == [
        ("web/src/pages/accounts.tsx", 3, 10),
        ("web/src/pages/accounts.tsx", 10, 6),
        ("web/src/pages/accounts.tsx", 12, 7),  # the closing tag
        ("web/src/pages/accounts.tsx", 16, 29),
    ]
    assert answer.sites[0].role == "imports" and nav.counts_add_up(answer)
    callers = ask("PageHeader", "callers")
    assert [(c.name, c.file, c.line, c.lines) for c in callers.callers] == [
        ("AccountsPage", "web/src/pages/accounts.tsx", 5, (10,)),
        ("Short", "web/src/pages/accounts.tsx", 16, (16,)),
    ]
    # The import and the closing tag are references and no calls.
    assert callers.not_calls == 2 and nav.counts_add_up(callers)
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
    assert answer.identifier_sites == 21 and nav.counts_add_up(answer) and not complete(answer)
    text = text_of(answer)
    assert "7 callers, 10 call sites" in text and "11 references in 6 files, 1 of them not calls" in text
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
    assert nav.counts_add_up(answer) and not complete(answer)
    assert "possible overrides: 2 sites of `run` in other classes" in text_of(answer)
    implemented = ask("Runner.run")
    assert residual(implemented, "other_definition", "possible_override") == [("web/src/lib/shapes.ts", 13, 3)]
    assert implemented.sites == () and nav.counts_add_up(implemented)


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
    assert answer.status == "proven" and answer.target is not None and answer.target.line == definition
    assert sorted((Path(site.file).name, site.line) for site in answer.sites) == sorted(sites)
    assert answer.residuals == () and nav.counts_add_up(answer) and complete(answer)


def test_two_unrelated_definitions_are_ambiguous_until_at_or_file_hint_picks_one(
    ask: Callable[..., nav.NavAnswer],
) -> None:
    answer = ask("twice")
    assert answer.status == "ambiguous" and answer.sites == ()
    assert {(c.file, c.line) for c in answer.candidates} == {("web/src/shared.cts", 1), ("web/src/lib/api.ts", 20)}
    assert "'twice' has 2 definitions; pass at=" in text_of(answer)
    hinted = ask("twice", file_hint="lib/api.ts")
    assert hinted.target is not None and (hinted.target.file, hinted.target.line) == ("web/src/lib/api.ts", 20)
    assert lines(hinted.sites) == {
        ("web/src/lib/uses.ts", 1),
        ("web/src/lib/uses.ts", 23),
        ("web/tests/mocked.test.ts", 1),
        ("web/tests/mocked.test.ts", 12),
    }
    assert residual(hinted, "not_proven", "module_mock") == [("web/tests/mocked.test.ts", 7, 3)]


def test_export_equals_and_import_require(ask: Callable[..., nav.NavAnswer]) -> None:
    answer = ask("twice", at="web/src/shared.cts:1")
    assert answer.target is not None and (answer.target.file, answer.target.line) == ("web/src/shared.cts", 1)
    assert places(answer.sites) == [("web/src/shared.cts", 2, 12)]  # export = { twice }
    # `shared.twice()` reads the exported object's property, which a rename of the function keeps.
    (others,) = answer.residuals
    assert (others.status, others.reason) == ("other_definition", "another_definition")
    assert ("twice web/src/shared.cts:2", 1) in others.owners and nav.counts_add_up(answer)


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
    # A site under another name is no place the name is written, so it is outside the count.
    assert answer.identifier_sites == 3 == answer.proven_identifiers and nav.counts_add_up(answer)
    assert "  under another name: 4 sites: entry (3), default (1)" in text_of(answer)
    renamed = ask("accounts")
    assert {site.alias for site in renamed.sites} == {"", "renamed", "accountsApi"}
    assert ("web/src/pages/accounts.tsx", 6, 27) in places(renamed.sites)
    assert nav.counts_add_up(renamed)


def test_a_type_through_type_only_imports_jsdoc_and_a_declaration_file(ask: Callable[..., nav.NavAnswer]) -> None:
    answer = ask("Account")
    assert answer.target is not None and answer.target.kind == "interface"
    assert len(answer.sites) == 13 and len({site.file for site in answer.sites}) == 5
    assert {("web/src/ambient.d.ts", 4), ("web/src/legacy.js", 5), ("web/src/lib/api.ts", 1)} <= lines(answer.sites)
    assert answer.residuals == () and complete(answer)


def test_at_names_the_definition_found_there_before_any_preference(ask: Callable[..., nav.NavAnswer]) -> None:
    by_use = ask("list", at="web/src/lib/uses.ts:7")
    assert by_use.target is not None and by_use.target.name == "accounts.list"
    assert (by_use.target.file, by_use.target.line) == ("web/src/lib/api.ts", 4)
    assert places(by_use.sites) == LIST_PROVEN
    # On line 22 `list` is the local the destructuring declared, and the header says so.
    local = ask("accounts.list", at="web/src/lib/uses.ts:22")
    assert local.target is not None and (local.target.file, local.target.line) == ("web/src/lib/uses.ts", 21)
    assert local.target.header == "const { list } = renamed"
    assert places(local.sites) == [("web/src/lib/uses.ts", 22, 1)]
    # The member's sites are in the compiler's rename set of the local, and are not the local.
    assert len(residual(local, "not_proven", "unconfirmed")) == 10 and nav.counts_add_up(local)
    assert "is not path:line" in ask("list", at="web/src/lib/uses.ts").detail


def test_an_at_where_the_name_is_not_written_starts_no_helper(
    ask: Callable[..., nav.NavAnswer], monkeypatch: pytest.MonkeyPatch
) -> None:
    requests = tamper(monkeypatch)
    for place in ("web/src/lib/uses.ts:1", "web/src/widget.vue:1", "web/src/widget.vue:3", "web/nowhere.ts:1"):
        nowhere = ask("list", at=place)
        assert nowhere.status == "not_found" and nowhere.detail == f"`list` is not written on {place}"
    assert requests == []


def test_at_wins_over_a_file_hint(ask: Callable[..., nav.NavAnswer]) -> None:
    # at= wins over a file_hint that names another definition.
    both = ask("twice", at="web/src/shared.cts:1", file_hint="lib/api.ts")
    assert both.target is not None and both.target.file == "web/src/shared.cts"


def test_a_name_nothing_defines(ask: Callable[..., nav.NavAnswer]) -> None:
    answer = ask("no_such_name")
    assert answer.status == "not_found" and text_of(answer) == "No definition of 'no_such_name' found."
    assert ask("accounts.list", side="backend").status == "not_found"


def test_a_name_python_and_typescript_both_define_is_ambiguous_until_a_side_is_named(
    fresh: Callable[..., Path],
) -> None:
    root = fresh({"tool.py": "def target():\n    return 1\n\n\ntarget()\n"})
    ask = asker(root)
    both = ask("target")
    assert both.status == "ambiguous"
    assert {c.file for c in both.candidates} == {"tool.py", "src/def.ts"}
    assert ask("target", side="frontend").engine.startswith("typescript")
    assert ask("target", side="backend").engine.startswith("ty ")
    assert ask("target", at="src/def.ts:1").engine.startswith("typescript")
    assert ask("target", file_hint="tool.py").engine.startswith("ty ")


# ── Files ────────────────────────────────────────────────────────────────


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
    assert answer.status == "proven" and lines(answer.sites) == {("src/use.ts", 1), ("src/use.ts", 2)}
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
    assert nav.counts_add_up(answer) and not complete(answer)
    text = text_of(answer, limit=None)
    assert "not checked: 1 file could not be read: src/locked.ts" in text
    for reason in ("with a syntax error", "not in UTF-8", "symbolic links"):
        assert reason in text, text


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
    assert without.status == "proven" and without.sites == ()
    assert residual(without, "not_proven", "unknown_receiver") == [("src/use.ts", 3, 52)]
    assert len(without.unchecked) == 1 and "are not installed (no node_modules)" in without.unchecked[0]
    assert "not checked: the packages package.json names are not installed" in text_of(without)
    assert not complete(without)
    # The note alone makes an answer incomplete.
    whole = ask("accounts")
    assert whole.residuals == () and len(whole.sites) == 2 and whole.unchecked and not complete(whole)

    package = root / "node_modules" / "query"
    package.mkdir(parents=True)
    (package / "package.json").write_text('{ "name": "query", "version": "1.0.0", "types": "index.d.ts" }\n')
    (package / "index.d.ts").write_text("export declare function useQuery<T>(read: () => T): { data: T };\n")
    installed = ask("accounts.target")
    assert places(installed.sites) == [("src/use.ts", 3, 52)]
    assert installed.residuals == () and installed.unchecked == () and complete(installed)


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
    assert answer.unlisted == 5 and nav.counts_add_up(answer)
    assert "5 more sites in files git does not list" in text_of(answer)


def test_references_outside_the_repository_are_counted_once(fresh: Callable[..., Path], tmp_path: Path) -> None:
    config = str(SMALL["tsconfig.json"]).replace('["src"]', '["src", "../outside"]')
    root = fresh({"tsconfig.json": config, "tsconfig.test.json": config})
    (tmp_path / "outside").mkdir()
    (tmp_path / "outside" / "far.ts").write_text("import { target } from '../repo/src/def';\ntarget();\n")
    answer = asker(root)("target")
    assert len(answer.sites) == 2 and answer.unlisted == 2 and nav.counts_add_up(answer)


def test_a_definition_in_an_installed_package_is_outside_the_repository(fresh: Callable[..., Path]) -> None:
    root = fresh({".gitignore": "node_modules/\n", "src/other.ts": "import { target } from 'pkg';\ntarget();\n"})
    package = root / "node_modules" / "pkg"
    package.mkdir(parents=True)
    (package / "package.json").write_text('{ "name": "pkg", "version": "1.0.0", "types": "index.d.ts" }\n')
    (package / "index.d.ts").write_text("export declare function target(): void;\n")
    answer = asker(root)("target")
    (others,) = answer.residuals
    assert (others.reason, others.owners) == ("another_definition", (("outside the repository", 2),))
    assert lines(others.sites) == {("src/other.ts", 1), ("src/other.ts", 2)} and answer.unlisted == 0


def test_an_edit_on_disk_changes_the_next_answer(fresh: Callable[..., Path]) -> None:
    root = fresh()
    ask = asker(root)
    assert len(ask("target").sites) == 2
    (root / "src" / "more.ts").write_text(IMPORT + "target();\ntarget();\n", encoding="utf-8")
    assert len(ask("target").sites) == 5
    (root / "src" / "use.ts").write_text("export {};\n", encoding="utf-8")
    assert lines(ask("target").sites) == {("src/more.ts", 1), ("src/more.ts", 2), ("src/more.ts", 3)}


# ── Positions ────────────────────────────────────────────────────────────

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
    assert len(answer.sites) == 2 * (len(POSITIONS) + 1) and nav.counts_add_up(answer)
    assert reasons(answer) == {} and answer.comments == 1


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
    assert lines(plain.sites) == {("src/use.ts", 1), ("src/use.ts", 2)} and plain.identifier_sites == 3
    accent = ask(composed)
    assert places(accent.sites) == [("src/accent.ts", 1, 10), ("src/accent.ts", 3, 21)]
    assert accent.identifier_sites == 3 and accent.residuals == ()


def test_an_escaped_spelling_is_the_name_in_code_in_a_string_and_in_a_comment(fresh: Callable[..., Path]) -> None:
    root = fresh(
        {"src/escaped.ts": IMPORT + "t\\u0061rget();\nconst s = 't\\u{61}rget';\n// t\\u0061rget\nexport { s };\n"}
    )
    answer = asker(root)("target")
    assert ("src/escaped.ts", 2, 1) in places(answer.sites)
    assert residual(answer, "not_proven", "string") == [("src/escaped.ts", 3, 12)]
    assert answer.comments == 1 and nav.counts_add_up(answer)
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
    assert residual(answer, "not_proven", "string") == [("src/use.ts", 2, 19)] and nav.counts_add_up(answer)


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
    assert answer.residuals == () and answer.identifier_sites == 3 and answer.comments == 1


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


@pytest.mark.parametrize("shimmed", ["tsconfig.test.json", "tsconfig.json"])
def test_a_site_the_projects_disagree_about_is_not_proven(fresh: Callable[..., Path], shimmed: str) -> None:
    """One project maps `@/def` to a shim, so the use is the definition's in the other project only.
    The project with the `extra` files is the wider one, in which the file is judged."""
    options = '"strict": true, "module": "esnext", "moduleResolution": "bundler", "noEmit": true, "baseUrl": "."'
    paths = {
        name: '["./shim/*", "./src/*"]' if name == shimmed else '["./src/*"]'
        for name in (shimmed, "tsconfig.json", "tsconfig.test.json")
    }
    files = {
        "tsconfig.json": f'{{ "compilerOptions": {{ {options}, "paths": {{ "@/*": {paths["tsconfig.json"]} }} }}, '
        '"include": ["src"] }\n',
        "tsconfig.test.json": f'{{ "compilerOptions": {{ {options}, "paths": {{ "@/*": {paths["tsconfig.test.json"]} }} }}, '
        '"include": ["src", "extra"] }\n',
        "shim/def.ts": "export function target(): void {}\n",
        "extra/a.ts": "export const a = 1;\n",
        "extra/b.ts": "export const b = 2;\n",
        "src/use.ts": "import { target } from '@/def';\ntarget();\n",
        "src/same.ts": "import { target } from './def';\ntarget();\n",
    }
    answer = asker(fresh(files))("target", at="src/def.ts:1")
    assert answer.status == "proven", answer.detail
    assert places(answer.sites) == [("src/same.ts", 1, 10), ("src/same.ts", 2, 1)]
    assert residual(answer, "not_proven", "unconfirmed") == [("src/use.ts", 1, 10), ("src/use.ts", 2, 1)]
    assert residual(answer, "other_definition", "another_definition") == [("shim/def.ts", 1, 17)]
    assert nav.counts_add_up(answer) and not complete(answer)


# ── The helper's answer is checked ───────────────────────────────────────


def assert_not_proven(answer: nav.NavAnswer, cause: str, spelled: int = LIST_WORDS) -> str:
    """The failure answer: nothing proven, every whole word listed. Returns its text."""
    assert (answer.status, answer.cause) == ("not_proven", cause), answer.detail
    assert answer.sites == () and answer.callers == ()
    assert sum(len(r.sites) for r in answer.residuals if r.reason == "engine") == spelled == answer.identifier_sites
    assert nav.counts_add_up(answer) and not complete(answer)
    text = text_of(answer)
    assert text.startswith(f"not proven: {cause}: ") and " Fix: " in text.splitlines()[0]
    assert "; none is proven:" in text and "Traceback" not in text and "references in" not in text
    return text


def rows(response: dict, rel: str) -> dict:
    (entry,) = (found for path, found in response["files"].items() if path.endswith("/" + rel))
    return entry


@pytest.mark.parametrize("kind", ["names", "mentions"])
def test_a_site_where_the_name_is_not_written_fails_the_answer(
    ask: Callable[..., nav.NavAnswer], monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    def phantom(response: dict) -> dict:
        rows(response, "web/src/lib/uses.ts")[kind].append([1, 1, "proven", -1, 8, 0])
        return response

    tamper(monkeypatch, phantom)
    answer = ask("accounts.list")
    text = assert_not_proven(answer, "engine_inconsistent")
    assert "names a site at web/src/lib/uses.ts:1:1 where `list` is not written" in answer.detail
    assert "again" not in answer.fix.replace("a second run gives the same", "") and "by hand" in text


def test_a_site_the_helper_leaves_out_fails_the_answer(
    ask: Callable[..., nav.NavAnswer], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The words of each file are counted here as well: an identifier the helper drops is missed."""

    def dropped(response: dict) -> dict:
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
    def elsewhere(response: dict) -> dict:
        response["engine"].append([str(repo / site[0]), site[1], site[2], "list"])
        return response

    tamper(monkeypatch, elsewhere)
    answer = ask("accounts.list")
    assert_not_proven(answer, "engine_inconsistent", LIST_WORDS + 1)
    # The union of what is spelled and what the compiler named.
    assert site in residual(answer, "not_proven", "engine")
    assert "1 of its references are where the scan found no such name" in answer.detail


@pytest.mark.parametrize(
    ("change", "said"),
    [
        (lambda r: {**r, "files": None}, "has no files"),
        (lambda r: {**r, "status": "sideways"}, "status 'sideways'"),
        (lambda r: {**r, "definition": None}, "status 'ok'"),
        (lambda r: rows(r, "web/src/lib/uses.ts")["names"].append([0, "x"]) or r, "what is not a site"),
        (lambda r: rows(r, "web/src/lib/uses.ts")["names"][0].__setitem__(2, "maybe") or r, "the verdict 'maybe'"),
        (
            lambda r: rows(r, "web/src/lib/api.ts")["names"][0].__setitem__(2, "other") or r,
            "does not prove the definition",
        ),
        (lambda r: rows(r, "web/src/lib/uses.ts").__setitem__("comments", None) or r, "None comment words"),
    ],
    ids=[
        "no-files",
        "unknown-status",
        "no-definition",
        "no-site",
        "unknown-verdict",
        "definition-unproven",
        "no-count",
    ],
)
def test_an_answer_that_is_not_an_answer_proves_nothing(
    ask: Callable[..., nav.NavAnswer], monkeypatch: pytest.MonkeyPatch, change: Callable[[dict], dict], said: str
) -> None:
    tamper(monkeypatch, change)
    answer = ask("accounts.list")
    assert answer.status == "not_proven" and answer.cause in ("engine_failed", "engine_inconsistent")
    assert said in answer.detail and answer.sites == () and answer.identifier_sites == LIST_WORDS
    assert answer.fix.startswith("none, and a second run gives the same")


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
    assert answer.detail == "src/def.ts line 2 does not define `target`" and answer.fix.startswith("run it again")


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
    assert answer.detail == "the detail" and answer.fix.startswith(fix)


def test_a_site_named_twice_fails_the_answer(
    ask: Callable[..., nav.NavAnswer], monkeypatch: pytest.MonkeyPatch
) -> None:
    def doubled(response: dict) -> dict:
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
    assert answer.sites == () and len(residual(answer, "not_proven", "engine")) == LIST_WORDS


def test_a_caller_outside_the_repository_fails_the_answer(
    ask: Callable[..., nav.NavAnswer], monkeypatch: pytest.MonkeyPatch
) -> None:
    def outside(response: dict) -> dict:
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
    def forgotten(response: dict) -> dict:
        response["files"] = {path: found for path, found in response["files"].items() if not path.endswith(".mts")}
        return response

    tamper(monkeypatch, forgotten)
    answer = ask("accounts.list")
    assert answer.status == "proven" and ("web/src/module.mts", 2) not in lines(answer.sites)
    assert residual(answer, "not_checked", "engine_error") == [("web/src/module.mts", 2, 31)]
    assert nav.counts_add_up(answer)


def test_a_file_that_changes_while_it_is_read_is_no_inconsistency(
    fresh: Callable[..., Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    root = fresh()

    def edited(response: dict) -> dict:
        (root / "src" / "use.ts").write_text("// moved\n" + IMPORT + "target();\n", encoding="utf-8")
        rows(response, "src/use.ts")["names"].append([3, 1, "proven", -1, 12, 0])
        return response

    tamper(monkeypatch, edited)
    answer = asker(root)("target")
    assert (answer.status, answer.cause) == ("not_proven", "engine_failed")
    assert answer.detail == "src/use.ts changed while it was read" and answer.fix.startswith("run it again")


def test_a_typescript_without_the_calls_the_helper_needs_is_refused(
    fresh: Callable[..., Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    tamper(monkeypatch, lambda r: {"status": "unsupported", "detail": "TypeScript 9.9.9 has no `resolve`"})
    answer = asker(fresh())("target")
    assert_not_proven(answer, "engine_capability", 3)
    assert answer.detail == "TypeScript 9.9.9 has no `resolve`" and 'run "stack-intel setup"' in answer.fix


def test_no_toolchain_gives_the_spelled_sites_and_the_command_that_installs_one(
    fresh: Callable[..., Path],
    typescript_toolchain: ts_bridge.Toolchain,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    root = fresh()
    monkeypatch.setenv(ts_bridge.CACHE_ENV, str(tmp_path / "no-cache"))
    before = children()
    answer = asker(root)("target", side="frontend")
    assert_not_proven(answer, "engine_unavailable", 3)
    assert "stack-intel setup" in answer.fix and children() == before


# ── One deadline, one process ────────────────────────────────────────────


def test_one_helper_per_call_and_one_batch_of_symbols_per_file(
    ask: Callable[..., nav.NavAnswer], repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    requests = tamper(monkeypatch)
    before = children()
    answer = ask("accounts.list")
    assert len(requests) == 1 and children() == before
    (request,) = requests
    # The configured tsconfig first, then the ones beside it.
    assert [Path(config).name for config in request["configs"]] == [
        "tsconfig.app.json",
        "tsconfig.json",
        "tsconfig.test.json",
    ]
    asked = {Path(file).relative_to(repo).as_posix() for file in request["files"]}
    assert "web/scripts/orphan.ts" in asked and not any(file.endswith((".vue", ".html")) for file in asked)
    # One batch for each file with an identifier to classify.
    assert answer.requests == 7 <= len(asked)


def test_the_deadline_covers_the_scan_and_a_scan_it_stops_starts_no_helper(
    ask: Callable[..., nav.NavAnswer], monkeypatch: pytest.MonkeyPatch
) -> None:
    def refuse(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("a helper was started after the deadline")

    index_ready = ask("accounts.list")
    assert index_ready.status == "proven"
    ticks = iter(range(10_000))
    # Each look at the clock is one second later: the deadline falls while the files are read.
    monkeypatch.setattr(nav_python.time, "monotonic", lambda: float(next(ticks)))
    monkeypatch.setattr(nav_ts, "DEADLINE_S", 5.0)
    monkeypatch.setattr(ts_bridge, "run_helper", refuse)
    answer = ask("accounts.list")
    assert (answer.status, answer.cause) == ("not_proven", "scan_timeout")
    assert "scanned 4 of " in answer.detail and "again" not in answer.fix
    assert answer.sites == () and not complete(answer)
    assert "more sites that spell the name are not listed" in answer.detail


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
    assert 0 < request["timeout_s"] <= nav_ts.DEADLINE_S - 0.3
    assert request["deadline_ms"] <= (request["timeout_s"] - nav_ts.HELPER_MARGIN_S) * 1000 + 1


def test_a_helper_that_reaches_its_deadline_says_what_it_had_left(
    ask: Callable[..., nav.NavAnswer], monkeypatch: pytest.MonkeyPatch
) -> None:
    # No time is the helper's: it stops at its first look at the clock.
    monkeypatch.setattr(nav_ts, "HELPER_MARGIN_S", nav_ts.DEADLINE_S)
    before = children()
    answer = ask("accounts.list")
    assert_not_proven(answer, "engine_timeout")
    assert answer.detail.startswith("the helper stopped at the 10 s deadline while ")
    assert "again" not in answer.fix and children() == before


def test_the_deadline_is_checked_in_the_work_after_the_helpers_answer(
    ask: Callable[..., nav.NavAnswer], monkeypatch: pytest.MonkeyPatch
) -> None:
    real_clock = time.monotonic
    late = [0.0]

    def answered_then_the_deadline_passes(response: dict) -> dict:
        late[0] = 100.0
        return response

    tamper(monkeypatch, answered_then_the_deadline_passes)
    monkeypatch.setattr(nav_python.time, "monotonic", lambda: real_clock() + late[0])
    answer = ask("accounts.list")
    assert (answer.status, answer.cause) == ("not_proven", "engine_timeout")
    assert answer.sites == () and not complete(answer)


def test_a_call_that_waits_out_its_deadline_for_a_helper_is_busy_and_starts_none(
    ask: Callable[..., nav.NavAnswer], monkeypatch: pytest.MonkeyPatch
) -> None:
    held = threading.BoundedSemaphore(1)
    monkeypatch.setattr(nav_ts, "_helpers", held)
    monkeypatch.setattr(nav_ts, "DEADLINE_S", 0.3)
    requests = tamper(monkeypatch)
    assert held.acquire()
    answer = ask("accounts.list")
    assert_not_proven(answer, "engine_busy")
    assert answer.detail.startswith("busy: ") and requests == []
    held.release()
    monkeypatch.setattr(nav_ts, "DEADLINE_S", 10.0)
    assert ask("accounts.list").status == "proven"
    # The slot is given back after an answer and after a failure.
    assert held.acquire(blocking=False)


def test_no_more_helpers_run_at_once_than_the_cap(
    ask: Callable[..., nav.NavAnswer], monkeypatch: pytest.MonkeyPatch
) -> None:
    real = ts_bridge.run_helper
    running, most = [0], [0]
    lock = threading.Lock()

    def counted(toolchain: ts_bridge.Toolchain, mode: ts_bridge.HelperMode, request: dict, **arguments: Any) -> dict:
        with lock:
            running[0] += 1
            most[0] = max(most[0], running[0])
        try:
            time.sleep(0.2)
            return real(toolchain, mode, request, **arguments)
        finally:
            with lock:
                running[0] -= 1

    assert ask("PageHeader").status == "proven"
    monkeypatch.setattr(ts_bridge, "run_helper", counted)
    answers: list[nav.NavAnswer] = []
    threads = [threading.Thread(target=lambda: answers.append(ask("PageHeader"))) for _ in range(5)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert [answer.status for answer in answers] == ["proven"] * 5
    assert most[0] == nav_ts.MAX_HELPERS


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


@pytest.fixture
def pid_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    path = tmp_path / "compiler-pids.txt"
    monkeypatch.setenv(PIDS_ENV, str(path))
    yield path
    for pid in _compiler_pids(path):
        try:
            os.kill(pid, signal.SIGKILL)
        except OSError:
            pass


def wrapped(tmp_path: Path, toolchain: ts_bridge.Toolchain, body: str) -> ts_bridge.Toolchain:
    assert toolchain.typescript_dir is not None
    return dataclasses.replace(toolchain, typescript_dir=_wrapped_typescript(tmp_path, toolchain.typescript_dir, body))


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
    assert answer.detail == "the helper was stopped at the 2 s deadline" and "again" not in answer.fix
    assert children() == before
    _assert_compilers_gone(pid_file, started=1)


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
        helper = int(subprocess.run(["ps", "-o", "ppid=", "-p", str(compiler)], capture_output=True, text=True).stdout)
    finally:
        os.killpg(caller.pid, signal.SIGKILL)
        caller.wait()
    killed = time.monotonic()
    while (alive(helper) or alive(compiler)) and time.monotonic() - killed < 2.0:
        time.sleep(0.02)
    assert (alive(helper), alive(compiler)) == (False, False)


# ── The answer does not depend on where it was asked ─────────────────────


def test_the_answer_does_not_depend_on_the_environment_or_the_directory_it_is_asked_from(
    fresh: Callable[..., Path],
    typescript_toolchain: ts_bridge.Toolchain,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = fresh()
    plain = direct(root, typescript_toolchain)
    assert plain.status == "proven" and len(plain.sites) == 2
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
    assert sprung(root) == [] and sprung(root / "src") == []
    assert (trapped.status, trapped.sites) == ("proven", plain.sites)


def test_node_and_bun_give_the_same_answers(repo: Path, typescript_toolchain: ts_bridge.Toolchain) -> None:
    bun = dataclasses.replace(typescript_toolchain, runtime=bun_binary(), runtime_kind="bun")
    node = ts_bridge.find_toolchain(repo, env={k: v for k, v in os.environ.items() if k != ts_bridge.NODE_ENV})
    if node.runtime_kind != "node":
        pytest.skip("this job has no Node.js")
    visible = set(subprocess.run(["git", "ls-files", "-co"], cwd=repo, capture_output=True, text=True).stdout.split())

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


# ── Text, the tool and the card ──────────────────────────────────────────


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
    assert len(answer.sites) == 2 + 60 * 41 and nav.counts_add_up(answer)
    references = text_of(answer, budget=nav.TEXT_BUDGET["references"])
    assert len(references) <= nav.TEXT_BUDGET["references"] and "more files" in references
    callers = text_of(ask("target", "callers"), budget=nav.TEXT_BUDGET["callers"])
    assert len(callers) <= nav.TEXT_BUDGET["callers"] and "more callers" in callers


def test_sites_past_the_cap_are_not_checked(fresh: Callable[..., Path], monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(nav_ts, "MAX_RESIDUAL", 3)
    lines_ = "".join(f"loose.target(); // {n}\n" for n in range(8))
    root = fresh({"src/loose.ts": "declare const loose: any;\n" + lines_ + "export {};\n"})
    answer = asker(root)("target")
    assert reasons(answer) == {"unknown_receiver": 3, "too_common": 5}
    assert nav.counts_add_up(answer) and not complete(answer)


def test_the_tool_and_the_command_answer_for_typescript(
    repo: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(mcp_server, "runtime", AnalysisRuntime(repo, ConfigFile.locate(repo), []))
    text = mcp_server.symbol_refs("accounts.list")
    assert text.startswith("accounts.list  web/src/lib/api.ts:4\n") and "11 references in 6 files" in text
    payload = json.loads(mcp_server.symbol_refs("PageHeader", view="callers", output_format="json"))
    assert payload["status"] == "proven" and payload["caller_count"] == 2
    code = cli.main(["refs", "--repo-root", str(repo), "Account.display_name", "--json"])
    printed = json.loads(capsys.readouterr().out)
    assert code == 0 and printed["reference_count"] == 7 and printed["complete"] is False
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
    assert (answer.status, answer.cause) == ("not_proven", cause) and answer.sites == () and not complete(answer)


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
    assert p50 <= 0.6 and p95 <= 1.5
