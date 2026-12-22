"""Route rows for loaded modules against the runtime: every case of a table of load, export, use and write forms
is a directory of one repository, the frontend analysis reads it once and the JavaScript runtime runs it once.

For each case that loads, a row means the runtime fetched that URL, and a fetch means a row or a diagnostic at
the call or at the load. ``expected_violations`` names the cases where that does not hold, and why.
"""

from __future__ import annotations

import json
import re
import subprocess
from dataclasses import dataclass, replace
from itertools import product
from pathlib import Path

import pytest
from fixture_repo import git_init
from test_route_map import ALIAS_CLIENTS, ALIAS_REQUEST_JSON, JS_FRONTEND, Scan, write_tree

from stack_intel import route_map, ts_bridge

pytestmark = pytest.mark.usefixtures("module_git")

LIBRARY = {
    "package.json": "{}\n",
    "lib/request-json.js": ALIAS_REQUEST_JSON,
    "lib/both.js": 'import { requestJson } from "./request-json.js";\nexport { requestJson };\nexport default requestJson;\n',
}

# Every `api.js` below offers the client as `requestJson` and as `default`; `other` fetches nothing.
CLIENT = 'const { requestJson } = require("../../lib/request-json.js");\n'
OTHER_FN = "const other = (u) => u;\n"
LITERAL = "{ requestJson, default: requestJson }"
OTHER = "{ requestJson: other, default: other }"
BOTH = 'require("../../lib/both.js")'
EXPORTS = {
    name: CLIENT + OTHER_FN + body
    for name, body in {
        "literal": f"module.exports = {LITERAL};",
        "whole": f"module.exports = {BOTH};",
        "iife": f"(function () {{\n  module.exports = {LITERAL};\n}})();",
        "else-branch": f"if (globalThis.nothing) {{\n  module.exports = {OTHER};\n}} else {{\n  module.exports = {LITERAL};\n}}",
        "then-branch": f"if (!globalThis.nothing) {{\n  module.exports = {OTHER};\n}} else {{\n  module.exports = {LITERAL};\n}}",
        "spread": f"module.exports = {{ ...{BOTH} }};",
        "const": f"const api = {LITERAL};\nmodule.exports = api;",
        "const-rewritten": f"const api = {LITERAL};\napi.requestJson = other;\napi.default = other;\nmodule.exports = api;",
        "assign-copy": f"module.exports = Object.assign({{}}, {BOTH});",
        "exports-chain": f"exports = module.exports = {LITERAL};",
        "const-chain": f"const api = module.exports = {LITERAL};",
        "freeze": f"module.exports = Object.freeze({LITERAL});",
        "spread-over": f"module.exports = {{ requestJson, default: requestJson, ...{OTHER} }};",
        "spread-beside": "module.exports = { ...{ extra: 1 }, requestJson, default: requestJson };",
        "repeated-key": "module.exports = { requestJson, default: requestJson, requestJson: other, default: other };",
        "computed-key": 'module.exports = { requestJson, default: requestJson, ["requestJson"]: other, ["default"]: other };',
        "module-bracket": f'module.exports = {LITERAL};\nmodule["exports"].requestJson = other;\nmodule["exports"].default = other;',
        "exports-bracket": f'exports = module.exports = {LITERAL};\nexports["requestJson"] = other;\nexports["default"] = other;',
        "module-alias": f"module.exports = {LITERAL};\nconst m = module;\nm.exports.requestJson = other;\nm.exports.default = other;",
        "assigned-later": f"module.exports = {OTHER};\nmodule.exports.requestJson = requestJson;\nmodule.exports.default = requestJson;",
        "conditional-value": "module.exports = { requestJson: globalThis.nothing ? other : requestJson, default: globalThis.nothing ? other : requestJson };",
        "getter": "module.exports = { get requestJson() { return requestJson; }, get default() { return requestJson; } };",
        "exports-members": "exports.requestJson = requestJson;\nexports.default = requestJson;",
        "exports-overwritten": "exports.requestJson = requestJson;\nexports.default = requestJson;\nexports.requestJson = other;\nexports.default = other;",
        "bare-function": "module.exports = requestJson;",
    }.items()
}
EXPORTS["let-rewritten"] = (
    'let { requestJson } = require("../../lib/request-json.js");\n'
    + OTHER_FN
    + f"requestJson = other;\nmodule.exports = {LITERAL};"
)
EXPORTS["esm"] = LIBRARY["lib/both.js"].replace('"./', '"../../lib/')
EXPORTS["esm-default"] = 'import { requestJson } from "../../lib/request-json.js";\nexport default requestJson;\n'


@dataclass(frozen=True)
class Load:
    """``expr`` evaluates to the module of ``./api.js``; ``before`` and ``after`` enclose the case's statements."""

    expr: str
    before: str = ""
    after: str = ""
    esm: bool = False


REQUIRE = 'require("./api.js")'
ALIASED = 'r("./api.js")'
CREATE = 'import { createRequire } from "node:module";\n'
AMD = "globalThis.define = (factory) => factory({loader});\ndefine(function (require) {{"
LOADS = {
    "require": Load(REQUIRE),
    "alias": Load(ALIASED, "const r = require;"),
    "alias-second": Load(ALIASED, "const a = 1, r = require;"),
    "alias-comment": Load(ALIASED, "const r = /* c */ require;"),
    "let-fake": Load(ALIASED, "let r = require;\nr = () => fakeModule;"),
    "let-same": Load(ALIASED, "let r = require;\nr = require;"),
    "parameter": Load(REQUIRE, "(function (require) {", "})(require);"),
    "parameter-fake": Load(REQUIRE, "(function (require) {", "})(() => fakeModule);"),
    "parameter-named": Load('load("./api.js")', "(function (load) {", "})(require);"),
    "block": Load(REQUIRE, "{\n  const require = module.require.bind(module);", "}"),
    "block-fake": Load(REQUIRE, "{\n  const require = () => fakeModule;", "}"),
    "amd": Load(REQUIRE, AMD.format(loader="require"), "});"),
    "amd-fake": Load(REQUIRE, AMD.format(loader="() => fakeModule"), "});"),
    "create": Load(REQUIRE, CREATE + "const require = createRequire(import.meta.url);", esm=True),
    "create-renamed": Load(
        REQUIRE,
        'import { createRequire as make } from "node:module";\nconst require = make(import.meta.url);',
        esm=True,
    ),
    "create-let": Load(REQUIRE, CREATE + "let require = createRequire(import.meta.url);", esm=True),
    "create-var": Load(REQUIRE, CREATE + "var require = createRequire(import.meta.url);", esm=True),
    "create-let-fake": Load(
        REQUIRE, CREATE + "let require = createRequire(import.meta.url);\nrequire = () => fakeModule;", esm=True
    ),
    "create-other-name": Load('load("./api.js")', CREATE + "const load = createRequire(import.meta.url);", esm=True),
    "passed-on": Load("load(require)", 'const load = require("./helper.js");'),
    "import": Load('(await import("./api.js"))', esm=True),
    "namespace": Load("ns", 'import * as ns from "./api.js";', esm=True),
}
HELPER = 'module.exports = (r) => r("./api.js");\n'

USES = {
    "member": "{mark}\n{x}.requestJson({url});",
    "default": "{mark}\n{x}.default({url});",
    "destructured": "const {{ requestJson }} = {x};\n{mark}\nrequestJson({url});",
    "destructured-default": "const {{ default: rj }} = {x};\n{mark}\nrj({url});",
    "held": "const held = {x};\n{mark}\nheld.requestJson({url});",
    "held-default": "const held = {x};\n{mark}\nheld.default({url});",
    "let-rewritten": "let {{ requestJson }} = {x};\nrequestJson = fake;\n{mark}\nrequestJson({url});",
}

# Each runs on `const c = <load>`, before the call.
WRITES = {
    "assigned": "c.requestJson = fake;",
    "bracket-assigned": 'c["requestJson"] = fake;',
    "compound": "c.requestJson += 1;",
    "destructure-assigned": "[c.requestJson] = [fake];",
    "delete": "delete c.requestJson;",
    "delete-wrapped": "delete (c.requestJson);",
    "delete-reflect": 'Reflect.deleteProperty(c, "requestJson");',
    "assign": "Object.assign(c, {{ requestJson: fake }});",
    "assign-shorthand": "{{\n  const requestJson = fake;\n  Object.assign(c, {{ requestJson }});\n}}",
    "assign-unrelated": "Object.assign(c, {{ unrelated: fake }});",
    "assign-unread": "Object.assign(c, {{ ...fakeModule }});",
    "assign-variable": "Object.assign(c, fakeModule);",
    "define": 'Object.defineProperty(c, "requestJson", {{ value: fake }});',
    "define-unrelated": 'Object.defineProperty(c, "__esModule", {{ value: true }});',
    "define-many": "Object.defineProperties(c, {{ requestJson: {{ value: fake }} }});",
    "reflect-set": 'Reflect.set(c, "requestJson", fake);',
    "reflect-define": 'Reflect.defineProperty(c, "requestJson", {{ value: fake }});',
    "prototype": "Object.setPrototypeOf(c, null);",
    "property-of-client": 'c.requestJson.displayName = "x";',
    "receiver": "c = fakeModule;",
}
# These call the client from a closure the write stores.
CLOSURE_WRITES = {
    "assign-closure": "Object.assign(c, {{ requestJson: fake, run: () => c.requestJson({url}) }});\n{mark}\nc.run();",
    "assign-closure-unrelated": "Object.assign(c, {{ run: () => c.requestJson({url}) }});\n{mark}\nc.run();",
}
# Writes the analysis does not follow: through another name of the object, an indirect `Object.assign`, a
# function that is handed the object, `eval`, and another file.
UNFOLLOWED_WRITES = {
    "other-name": "const d = c;\nd.requestJson = fake;",
    "indirect-assign": 'Object["assign"](c, {{ requestJson: fake }});',
    "patched": "const patch = (module) => {{\n  module.requestJson = fake;\n}};\npatch(c);",
    "eval": 'eval("c.requestJson = fake");',
    "other-file": 'require("./patch.js");',
}
PATCH = 'require("./api.js").requestJson = () => {};\n'


@dataclass(frozen=True)
class Case:
    export: str
    load: str
    use: str
    write: str = ""

    @property
    def name(self) -> str:
        return f"{self.export} {self.load} {self.use}" + (f" {self.write}" if self.write else "")

    def files(self, number: int) -> dict[str, str]:
        load = LOADS[self.load]
        url = f'"/api/c{number}"'
        mark = f'globalThis.reached("c{number}");'
        x = load.expr
        writes = ""
        if self.write:
            template = {**WRITES, **CLOSURE_WRITES, **UNFOLLOWED_WRITES}[self.write]
            holder = "let" if self.write == "receiver" else "const"
            writes = f"{holder} c = {x};\n" + template.format(url=url, mark=mark)
            x = "c"
        use = "" if self.write in CLOSURE_WRITES else USES[self.use].format(x=x, url=url, mark=mark)
        # Without module syntax TypeScript reads a file as a global script, whose names collide across cases.
        head, foot = ("export {};\n", "") if load.esm else ("", "module.exports = {};\n")
        fakes = "const fake = () => {};\nconst fakeModule = { requestJson: fake, default: fake };"
        parts = (load.before, writes, use, load.after)
        files = {
            "use.js": head + fakes + "\n" + "\n".join(p for p in parts if p) + "\n" + foot,
            "api.js": EXPORTS[self.export] + "\n",
        }
        if self.load == "passed-on":
            files["helper.js"] = HELPER
        if self.write == "other-file":
            files["patch.js"] = PATCH
        return files


def cases() -> list[Case]:
    narrow = ("literal", "esm", "whole")
    held = ("member", "destructured")
    table = [
        *(Case(e, load, use) for e, load, use in product(narrow, LOADS, USES)),
        *(Case(e, load, use) for e, load, use in product(EXPORTS, ("require", "alias", "import", "namespace"), USES)),
        *(
            Case(e, load, use, write)
            for e, load, use, write in product(
                (*narrow, "exports-members"), ("require", "create", "import"), held, WRITES
            )
        ),
        *(
            Case(e, load, "member", write)
            for e, load, write in product((*narrow, "exports-members"), ("require", "create", "import"), CLOSURE_WRITES)
        ),
        *(
            Case(e, "require", "member", write)
            for e, write in product(("literal", "exports-members"), UNFOLLOWED_WRITES)
        ),
    ]
    return list(dict.fromkeys(table))


# Loads that are not proven and still give the module when the case runs.
UNPROVEN = (
    "alias",
    "alias-second",
    "alias-comment",
    "let-same",
    "parameter",
    "parameter-named",
    "block",
    "amd",
    "create-let",
    "create-var",
    "create-other-name",
    "passed-on",
)
DEFAULT_USES = ("default", "held-default", "destructured-default")
# Exports whose `default` member is a property of a CommonJS value, which the checker lists as no export.
OBJECT_EXPORTS = (
    "assign-copy",
    "assigned-later",
    "conditional-value",
    "getter",
    "const",
    "const-chain",
    "else-branch",
    "exports-chain",
    "freeze",
    "iife",
    "spread",
    "spread-beside",
)


def expected_violations() -> dict[str, str]:
    """The cases that break the two rules, each with why."""
    unproven = "a load that is not proven is reported only where the checker lists a default export"
    groups = [
        (
            "a write the analysis does not follow",
            (("literal", "exports-members"), ("require",), ("member",), UNFOLLOWED_WRITES),
        ),
        (unproven, (("literal", "whole"), UNPROVEN, DEFAULT_USES)),
        (unproven, (OBJECT_EXPORTS, ("alias",), DEFAULT_USES)),
        (
            "the checker takes `exports.default` for the default export; an import of the CommonJS file gets `exports`",
            (("exports-members",), ("import", "namespace"), DEFAULT_USES),
        ),
        (
            "the checker gives `const { default: f } = require(m)` of `module.exports = fn` the function",
            (("bare-function",), ("require",), ("destructured-default",)),
        ),
    ]
    return {Case(*case).name: why for why, dimensions in groups for case in product(*dimensions)}


DRIVER = """\
const { pathToFileURL } = require("node:url");
let input = "";
process.stdin.on("data", (chunk) => (input += chunk));
process.stdin.on("end", async () => {
  const fetched = [];
  const reached = [];
  const hidden = [];
  const errors = {};
  globalThis.fetch = async (url) => {
    fetched.push(String(url));
    return { json: async () => ({}) };
  };
  globalThis.reached = (id) => reached.push(id);
  for (const [id, file, imported] of JSON.parse(input)) {
    try {
      await import(pathToFileURL(file).href);
    } catch (error) {
      errors[id] = String(error);
    }
    if (imported && require(imported).requestJson && !(await import(pathToFileURL(imported).href)).requestJson) {
      hidden.push(id);
    }
  }
  process.stdout.write(JSON.stringify({ fetched, reached, errors, hidden }));
});
"""


@dataclass
class Result:
    cases: list[Case]
    skipped: dict[str, str]
    violations: dict[str, str]
    files: dict[str, str]


def run_oracle(root: Path, toolchain: ts_bridge.Toolchain) -> Result:
    table = cases()
    tree = dict(LIBRARY)
    for number, case in enumerate(table):
        tree.update({f"cases/c{number}/{name}": text for name, text in case.files(number).items()})
    repo = git_init(root / "repo")
    write_tree(repo, tree)
    scan = Scan(repo, route_map.scan_frontend(repo, replace(JS_FRONTEND, clients=ALIAS_CLIENTS), toolchain))

    driver = root / "driver.cjs"
    driver.write_text(DRIVER, encoding="utf-8")
    entries = []
    for number, case in enumerate(table):
        folder = repo / "frontend" / "cases" / f"c{number}"
        imported = str(folder / "api.js") if case.load in ("import", "namespace") else None
        entries.append((f"c{number}", str(folder / "use.js"), imported))
    proc = subprocess.run(
        [*toolchain.runtime_argv(), str(driver)],
        input=json.dumps(entries),
        capture_output=True,
        text=True,
        cwd=root,
        check=False,
        timeout=300,
    )
    assert proc.returncode == 0, proc.stderr
    ran = json.loads(proc.stdout)

    rows: dict[str, set[str]] = {}
    for call in scan.calls:
        parts = call["file"].split("/")
        if parts[1] == "cases":
            rows.setdefault(parts[2], set()).update(scan.paths("/".join(parts[1:]), call["line"]))
    said: dict[str, list[tuple[str, int]]] = {}
    for problem in scan.problems:
        parts = (problem.file or "").split("/")
        if problem.kind == "unparsed_frontend_callsite" and parts[1:2] == ["cases"]:
            said.setdefault(parts[2], []).append((parts[3], problem.line or 0))

    fetched = set(ran["fetched"])
    reached = set(ran["reached"])
    skipped: dict[str, str] = {}
    violations: dict[str, str] = {}
    files: dict[str, str] = {}
    for number, case in enumerate(table):
        key = f"c{number}"
        if key not in reached:
            skipped[case.name] = ran["errors"].get(key, "did not reach the call")
            continue
        if key in ran["hidden"]:
            # Node finds only some export names of a CommonJS module that is imported; a bundler gives them all.
            continue
        url = f"/api/c{number}"
        sources = case.files(number)
        at_call_or_load = any(
            name != "api.js" and re.search(rf"{url}\b|require|import|load|\./", sources[name].split("\n")[line - 1])
            for name, line in said.get(key, [])
        )
        if url in rows.get(key, ()) and url not in fetched:
            violations[case.name] = "a row for a fetch that does not happen"
        elif url in fetched and url not in rows.get(key, ()) and not at_call_or_load:
            violations[case.name] = "a fetch with neither a row nor a diagnostic"
        else:
            continue
        files[case.name] = "".join(f"--- {key}/{name}\n{text}" for name, text in sources.items())
    return Result(table, skipped, violations, files)


@pytest.fixture(scope="module")
def result(typescript_toolchain: ts_bridge.Toolchain, tmp_path_factory: pytest.TempPathFactory) -> Result:
    return run_oracle(tmp_path_factory.mktemp("load-oracle"), typescript_toolchain)


def test_every_row_is_a_fetch_and_every_fetch_is_answered(result: Result) -> None:
    unexpected = {k: v for k, v in result.violations.items() if k not in expected_violations()}
    shown = "\n".join(f"{name}: {why}\n{result.files[name]}" for name, why in list(unexpected.items())[:12])
    assert not unexpected, f"{len(unexpected)} cases:\n{shown}"


def test_every_expected_violation_still_violates(result: Result) -> None:
    passing = sorted(set(expected_violations()) - set(result.violations))
    assert not passing, f"no longer violations; take them off the list: {passing}"


def test_the_runtime_loads_the_cases(result: Result) -> None:
    refused = {
        name: error for name, error in result.skipped.items() if not error.startswith(("TypeError", "SyntaxError"))
    }
    assert not refused
    assert len(result.skipped) < len(result.cases) / 4
