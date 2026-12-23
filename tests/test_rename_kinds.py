"""The route scan reads rename edges only from nodes of the kinds it lists (``RENAMING_KINDS`` in ``routes.cjs``):
no node of another kind may give one, over the sources of the value oracle and of the route map's tests, and a file
with every kind that gives one.
"""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path

import pytest
import test_route_map
from test_value_oracle import CLIENTS, cases, tree

from stack_intel import route_map, ts_bridge

pytestmark = pytest.mark.usefixtures("module_git")

# Each kind gives an edge somewhere here, so a kind taken off the list fails the test.
EVERY_KIND = {
    "other.ts": "export const a = 1;\nexport default a;\n",
    "imports.ts": """\
import def from "./other";
import { a as b } from "./other";
import r = require("./other");
export { b as c };
""",
    "values.ts": """\
declare const given: any;
namespace N {
  export const f = fetch;
}
import g = N.f;
const v = fetch;
const { default: d } = given;
let z;
z = fetch;
export const object = { fetch };
export const named = { send: fetch };
export class Holds {
  kept = fetch;
  constructor(private taken: typeof fetch) {}
}
export function given_fetch(x = fetch) {}
""",
    "default_function.ts": "export default function send() {}\n",
    "default_class.ts": "export default class Sender {}\n",
    "common.js": """\
const client = require("./other");
module.exports.assigned = client;
Object.defineProperty(exports, "defined", { value: client });
""",
    "literal.js": """\
const client = require("./other");
module.exports = { named: client, get got() { return client; } };
""",
}


def _route_map_sources() -> dict[str, str]:
    """The sources the route map's tests keep in a constant, as a file or a tree of files each."""
    files = {}
    for name, value in vars(test_route_map).items():
        if not name.isupper():
            continue
        if isinstance(value, str) and "\n" in value:
            files[f"constants/{name}.{'tsx' if '</' in value else 'ts'}"] = value
        elif isinstance(value, dict):
            for path, text in value.items():
                if isinstance(path, str) and isinstance(text, str) and path.endswith((".ts", ".tsx", ".js")):
                    files[f"trees/{name}/{path}"] = text
    return files


def test_no_node_of_an_unlisted_kind_gives_a_rename_edge(
    typescript_toolchain: ts_bridge.Toolchain, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(ts_bridge, "HELPER", Path(__file__).with_name("rename_kinds_check.cjs"))
    sources = {f"kinds/{name}": text for name, text in EVERY_KIND.items()}
    test_route_map.write_tree(tmp_path, {**tree(cases()), **_route_map_sources(), **sources})
    frontend = replace(test_route_map.JS_FRONTEND, clients=CLIENTS)
    scan = route_map.scan_frontend(tmp_path, frontend, typescript_toolchain)
    assert isinstance(scan, route_map.FrontendScan), scan
    [report] = [p.message for p in scan.problems if "rename edges from unlisted kinds" in p.message]
    assert report.endswith("unlisted kinds: [])"), report
