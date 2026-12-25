"""The route scanner gives the same reply whatever order it reads the files in: each tree is scanned with its files
as listed, reversed and shuffled, and the calls, problems, wrappers and refused wrappers must be equal.

``MIXED`` holds, one directory each, the shapes where one file's reading meets another's; the oracles' trees are the
broad check beside them.
"""

from __future__ import annotations

import json
import random
from collections import Counter
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, replace
from pathlib import Path

import pytest
import test_load_oracle
import test_value_oracle
from test_route_map import (
    ALIAS_REQUEST_JSON,
    DEPS_TS,
    FETCH_SPEC,
    INJECTED_API,
    JS_FRONTEND,
    ClientSpec,
    write_tree,
)

from stack_intel import route_map, ts_bridge
from stack_intel.code_paths import TS_SUFFIXES, SourceFile, iter_source_files

pytestmark = pytest.mark.usefixtures("module_git")

API = """\
export function api(url: string, init?: any) {
  return fetch(url, init);
}
export const rootPath = (x: string) => `/api/root/${x}`;
export const joinPath = (p: string) => `/api/join?next=${p}`;
"""
MIXED_CLIENTS = (
    FETCH_SPEC,
    ClientSpec(kind="call", module="frontend/lib/api.ts", export="api", url_arg=0, init_arg=1),
    ClientSpec(kind="call", module="frontend/lib/request-json.js", export="requestJson", url_arg=0, init_arg=1),
)


def _sites(prefix: str, name: str) -> str:
    """Twelve components that each pass one literal to the hook."""
    calls = "\n".join(f'export const {name}{n} = () => useThing("/api/{prefix}{n}");' for n in range(12))
    return f'import {{ useThing }} from "./hook";\n{calls}\n'


def _fetching_class(name: str) -> str:
    return (
        f"export class {name} {{\n  readonly send: typeof fetch;\n"
        "  constructor(deps: any) { this.send = deps.fetch ?? fetch; }\n"
        f"  load{name}(path: string) {{ return this.send(path); }}\n}}\n"
    )


MIXED = {
    "lib/api.ts": API,
    "lib/request-json.js": ALIAS_REQUEST_JSON + "module.exports = { requestJson };\n",
    # A builder call a const holds, read by a builder call of another file, in both directions of the names.
    "builders/a.ts": 'import { joinPath } from "../lib/api";\nimport { Z_ROOT } from "./z";\n'
    "export const link = joinPath(Z_ROOT);\nexport const A_ROOT = joinPath('a');\n",
    "builders/z.ts": 'import { joinPath, rootPath } from "../lib/api";\nimport { A_ROOT } from "./a";\n'
    'export const Z_ROOT = rootPath("1");\nexport const back = joinPath(A_ROOT);\n'
    'export const inside = joinPath(rootPath("2"));\nexport const later = () => joinPath(HELD);\n'
    'const HELD = rootPath("3");\n',
    "builders/called.ts": 'import { api } from "../lib/api";\nimport { Z_ROOT } from "./z";\n'
    "export const get = () => api(Z_ROOT);\n",
    # More literals flow into one URL than are kept.
    "props/hook.ts": (
        'import { api } from "../lib/api";\nexport function useThing(url: string) {\n  return api(url);\n}\n'
    ),
    "props/a.ts": _sites("t", "u"),
    "props/z.ts": _sites("z", "v"),
    # Clients and wrappers, ES and CommonJS, across files.
    "wrappers/es.ts": 'import { api } from "../lib/api";\n'
    "export function getJson(path: string) {\n  return api(path);\n}\n",
    "wrappers/again.ts": 'export * from "./es";\n',
    "wrappers/cjs.js": 'const { requestJson } = require("../lib/request-json.js");\n'
    "function sendJson(url, init) {\n  return requestJson(url, init);\n}\nmodule.exports = { sendJson };\n",
    "wrappers/use.ts": 'import { getJson } from "./again";\nconst { sendJson } = require("./cjs.js");\n'
    'export const a = () => getJson("/api/w1");\nexport const b = () => sendJson("/api/w2", { method: "PUT" });\n',
    # Writes from other files, and objects assigned over each other.
    "writes/values.js": 'export const E = { a: "/api/e" };\nexport const opts = {};\nexport const a = {};\n'
    "export const b = {};\nObject.assign(a, b);\nObject.assign(b, a);\n",
    "writes/write.js": (
        'import { E, opts, b } from "./values";\nE.a = "/api/f";\nopts.method = "PUT";\nb.method = "PUT";\n'
    ),
    "writes/write_too.js": 'import { E, opts } from "./values";\nE.a = "/api/g";\nopts.method = "DELETE";\n',
    "writes/read.js": 'import { E, opts, a, b } from "./values";\nfetch(E.a);\nfetch("/api/o", opts);\n'
    'fetch("/api/a", a);\nfetch("/api/b", b);\n',
    # One object handed to functions of several files, each of which writes its method, by name and as an argument of
    # a function that another file hands on.
    "handed/a.js": 'export const o = { url: "/api/h" };\nexport const fa = (p) => {\n  p.method = "PUT";\n};\n'
    'export const second = { method: "GET" };\n',
    "handed/b.js": 'import { o, second } from "./a.js";\nimport { fz } from "./z.js";\n'
    'const fb = (p) => {\n  p.method = "POST";\n};\nfb(o);\nfz(second);\n',
    "handed/c.js": 'import { o, fa, second } from "./a.js";\nimport { fz } from "./z.js";\nfa(o);\nfa(second);\n'
    'fetch("/api/x", o);\nfetch("/api/y", second);\n',
    "handed/z.js": 'export function fz(p) {\n  p.method = "DELETE";\n}\n',
    # Computed keys that read each other.
    "circle/a.js": 'import { b } from "./b";\nexport const a = { [b.name]: "GET", name: "/api/a", method: b.method };\n'
    "fetch(a.name, a);\n",
    "circle/b.js": 'import { a } from "./a";\nexport const b = { [a.name]: "GET", name: "/api/b", method: "PUT" };\n'
    "fetch(b.name, b);\n",
    "union/a.ts": 'export const A = { url: "/api/a" };\n',
    "union/z.ts": 'export const Z = { url: "/api/z" };\n',
    "union/use.ts": 'import { Z } from "./z";\nimport { A } from "./a";\nimport { api } from "../lib/api";\n'
    "export const go = (flag: boolean) => api((flag ? A : Z).url);\n",
    # Script files share one global scope, where a name may be declared twice.
    "scripts/a.js": 'var SCRIPT_BASE = "/api/a";\nfunction scriptSend(p) {\n  return fetch(p, { method: "PUT" });\n}\n',
    "scripts/use.js": 'fetch(SCRIPT_BASE);\nscriptSend("/api/s");\n',
    "scripts/z.js": (
        'var SCRIPT_BASE = "/api/z";\nfunction scriptSend(p) {\n  return fetch(p, { method: "DELETE" });\n}\n'
    ),
    # A refused wrapper names one of the places that refuse it.
    "subclass/client.ts": _fetching_class("Subclassed"),
    "subclass/a.ts": 'import { Subclassed } from "./client";\nexport class Alpha extends Subclassed {}\n',
    "subclass/z.ts": 'import { Subclassed } from "./client";\nexport class Zulu extends Subclassed {}\n',
    "built/client.ts": _fetching_class("Built"),
    "built/a.ts": 'import { Built } from "./client";\nexport const a = new Built({ fetch: proxyA });\n',
    "built/z.ts": 'import { Built } from "./client";\nexport const z = new Built({ fetch: proxyZ });\n',
    "injected/deps.ts": DEPS_TS,
    "injected/api.ts": INJECTED_API,
    "injected/a.ts": 'import { apiJson } from "./api";\nexport const a = () => apiJson("/a", {}, { fetch: proxyA });\n',
    "injected/z.ts": 'import { apiJson } from "./api";\nexport const z = () => apiJson("/z", {}, { fetch: proxyZ });\n',
    "extra/post.ts": 'export function postJson(path: string) {\n  return fetch(path, { method: "POST" });\n}\n',
    "extra/a.ts": 'import { postJson } from "./post";\nexport const a = () => postJson("/api/a", 1);\n',
    "extra/z.ts": 'import { postJson } from "./post";\nexport const z = () => postJson("/api/z", 2);\n',
}


# One object that two writes of two files reach only as an entry picked by a key: which write a message names.
ENTRIES = {
    "cfg.js": (
        "export const s = {};\nexport const t = { a: s, b: {} };\n"
        "export const u = { a: t.b, g: { a: {}, b: s }, ...{} };\nexport const l = [s, {}];\n"
        "export const kept = u[m][n];\n"
    ),
    "m1.js": 'import { kept, l, t } from "./cfg.js";\npatch(kept);\nfor (const k of ["a"]) t[k].method = "PUT";\n'
    "export const m1f = (url, z) => fetch(url, { ...l[0], ...z });\n",
    "u.js": 'import { kept, t } from "./cfg.js";\nkept.method = 1;\nfetch("/u0", { ...t.a });\n',
}


def _chain() -> dict[str, str]:
    """A chain of wrappers deeper than the limit, one a file."""
    return {
        f"chain/w{n:02}.js": (f'import {{ w{n - 1} }} from "./w{n - 1:02}";\n' if n else "")
        + f"export function w{n}(p) {{\n  return {f'w{n - 1}' if n else 'fetch'}(p);\n}}\n"
        for n in range(40)
    }


TREES: dict[str, Callable[[], tuple[dict[str, str], tuple[ClientSpec, ...]]]] = {
    "mixed": lambda: (MIXED, MIXED_CLIENTS),
    "deep-chain": lambda: (_chain(), (FETCH_SPEC,)),
    "entries": lambda: (ENTRIES, (FETCH_SPEC,)),
    "value-oracle": lambda: (test_value_oracle.tree(test_value_oracle.cases()), test_value_oracle.CLIENTS),
    "load-oracle": lambda: (test_load_oracle.tree(test_load_oracle.cases()), test_load_oracle.CLIENTS),
}


def _reply(scan: route_map.FrontendScan | route_map.FrontendUnavailable) -> Counter[str]:
    assert isinstance(scan, route_map.FrontendScan), scan
    return Counter(
        [f"call {json.dumps(call, sort_keys=True)}" for call in scan.calls]
        + [f"problem {p.file}:{p.line} {p.kind} {p.message}" for p in scan.problems]
        + [f"wrapper {json.dumps(asdict(w), sort_keys=True)}" for w in scan.wrappers]
        + [f"refused {json.dumps(asdict(r), sort_keys=True)}" for r in scan.refused_wrappers]
    )


@pytest.mark.parametrize("name", TREES)
def test_the_reply_does_not_depend_on_the_order_of_the_files(
    name: str, typescript_toolchain: ts_bridge.Toolchain, tmp_path: Path
) -> None:
    files, clients = TREES[name]()
    repo = tmp_path / "repo"
    write_tree(repo, files)
    listed = list(iter_source_files(repo / "frontend", TS_SUFFIXES, repo, []))
    frontend = replace(JS_FRONTEND, clients=clients)

    def scan(order: list[SourceFile]) -> Counter[str]:
        return _reply(route_map.scan_frontend(repo, frontend, typescript_toolchain, order, propose_wrappers=True))

    orders = (listed, listed[::-1], random.Random(0).sample(listed, len(listed)))
    # A scan mostly waits for its own Node helper, and this many may run at once.
    with ThreadPoolExecutor(ts_bridge.MAX_HELPERS) as pool:
        replies = pool.map(scan, orders)
        first = next(replies)
        assert first
        # Each is compared as it arrives, so a later scan that fails cannot hide an earlier difference.
        for label, other in zip(("reversed", "shuffled"), replies, strict=True):
            gone, new = sorted(first - other), sorted(other - first)
            assert not gone, "\n".join(
                [f"{label}: {len(gone)} only as listed, {len(new)} only {label}"]
                + [f"- {line[:400]}" for line in gone[:12]]
                + [f"+ {line[:400]}" for line in new[:12]]
            )
            assert not new, "\n".join(
                [f"{label}: {len(gone)} only as listed, {len(new)} only {label}"]
                + [f"- {line[:400]}" for line in gone[:12]]
                + [f"+ {line[:400]}" for line in new[:12]]
            )


def test_the_patches_of_fetch_are_listed_by_path_whatever_order_the_files_are_read_in(
    typescript_toolchain: ts_bridge.Toolchain, tmp_path: Path
) -> None:
    patch = "window.fetch = (u, i) => window.next(u, i);\n"
    repo = tmp_path / "repo"
    write_tree(repo, {"a.js": patch, "z.js": patch, "api.js": 'export const items = () => fetch("/items");\n'})
    listed = list(iter_source_files(repo / "frontend", TS_SUFFIXES, repo, []))
    frontend = replace(JS_FRONTEND, clients=(FETCH_SPEC,))
    for order in (listed, listed[::-1]):
        scan = route_map.scan_frontend(repo, frontend, typescript_toolchain, order, propose_wrappers=True)
        assert isinstance(scan, route_map.FrontendScan), scan
        assert scan.unproven_patches == (("frontend/a.js", 1), ("frontend/z.js", 1))


def test_a_builder_call_another_file_reads_keeps_its_row(
    typescript_toolchain: ts_bridge.Toolchain, tmp_path: Path
) -> None:
    repo = tmp_path / "repo"
    write_tree(repo, MIXED)
    scan = route_map.scan_frontend(repo, replace(JS_FRONTEND, clients=MIXED_CLIENTS), typescript_toolchain)
    assert isinstance(scan, route_map.FrontendScan), scan
    rows = sorted(
        (call["file"].removeprefix("frontend/builders/"), call["line"], call["builder"])
        for call in scan.calls
        if call["kind"] == "builder" and call["file"].startswith("frontend/builders/")
    )
    # `api` reads `Z_ROOT`, so that builder call is the client call's URL and no row of its own; the inner call of
    # `inside` is part of the outer one.
    assert rows == [
        ("a.ts", 3, "joinPath"),
        ("a.ts", 4, "joinPath"),
        ("z.ts", 4, "joinPath"),
        ("z.ts", 5, "joinPath"),
        ("z.ts", 6, "joinPath"),
        ("z.ts", 7, "rootPath"),
    ]
