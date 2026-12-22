"""Route rows for loaded modules against the runtime: every case of a table of load, export, use and write forms
is a directory of one repository, the frontend analysis reads it once and the JavaScript runtime runs it once.

For each case that loads, a row means the runtime fetched that URL, and a fetch means a row or a diagnostic at the
call or at the load. ``expected_violations`` names the cases where that does not hold, with the kind of violation and
why. ``load_oracle_rows.txt`` records the true rows, so none turns into a diagnostic unnoticed, and the files under
``bystanders/``, which load no client, take no row and no diagnostic.
To regenerate ``load_oracle_rows.txt``, write the sorted union of ``run_oracle(...).rowed`` under Node.js and under Bun
(named by ``STACK_INTEL_NODE``), one case per line: 12 entries are judged only under Bun, so a file rebuilt from a Node
run alone would drop them.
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
from test_route_map import ALIAS_CLIENTS, ALIAS_REQUEST_JSON, JS_FRONTEND, ClientSpec, Scan, write_tree

from stack_intel import route_map, ts_bridge

pytestmark = pytest.mark.usefixtures("module_git")

ROWS_FILE = Path(__file__).with_name("load_oracle_rows.txt")

# Both configured modules default-export their client, which is what makes every `.default` worth reading.
LIBRARY = {
    "package.json": "{}\n",
    "lib/request-json.js": ALIAS_REQUEST_JSON + "export default requestJson;\n",
    "lib/http.js": "export const http = { get: (url) => fetch(url) };\nexport default http;\n",
    "lib/both.js": 'import { requestJson } from "./request-json.js";\nexport { requestJson };\nexport default requestJson;\n',
}
CLIENTS = (*ALIAS_CLIENTS, ClientSpec(kind="instance", module="frontend/lib/http.js", export="http", base_path=""))

# Modules with their own `exports.default` or `module.exports`, which load no client.
BYSTANDERS = {
    "gulpfile.js": 'const { series } = require("gulp");\nconst build = (cb) => cb();\nexports.build = build;\nexports.default = series(build);\n',
    # As tsc 7.1 emits `export const build = ...; export default { series: [build] };`.
    "tsc.js": '"use strict";\nObject.defineProperty(exports, "__esModule", { value: true });\nexports.build = void 0;\n'
    "const build = (done) => done();\nexports.build = build;\nconst options = { series: [exports.build] };\n"
    "exports.default = options;\n",
    "babel.js": '"use strict";\n\nObject.defineProperty(exports, "__esModule", {\n  value: true\n});\n'
    "exports.default = void 0;\nconst options = {\n  a: 1\n};\nvar _default = exports.default = options;\n",
    "main.js": "const main = () => 1;\nexports = module.exports = main;\nexports.default = main;\n",
    "config.js": 'module.exports = { default: { a: 1 }, plugins: [] };\nmodule.exports.extra = exports["default"];\n',
    "read.js": "exports.default = { get: (u) => u };\nmodule.exports = exports.default;\n",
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
        "exports-unset-by-function": "exports.requestJson = requestJson;\nexports.default = requestJson;\n"
        "exports.off = () => {\n  exports.requestJson = undefined;\n  exports.default = undefined;\n};",
        "exports-unset": "exports.requestJson = requestJson;\nexports.default = requestJson;\n"
        "exports.requestJson = undefined;\nexports.default = undefined;",
        "exports-voided": "exports.requestJson = requestJson;\nexports.default = requestJson;\n"
        "exports.requestJson = void 0;\nexports.default = void 0;",
        # As `tsc` emits a placeholder before the value, which a later statement takes back.
        "void-after-value": "exports.requestJson = void 0;\nexports.default = void 0;\n"
        "exports.requestJson = requestJson;\nexports.default = requestJson;\n"
        "exports.requestJson = void 0;\nexports.default = void 0;",
        "written-twice": "exports.requestJson = requestJson;\nexports.default = requestJson;\n"
        "exports.requestJson = () => {};\nexports.default = () => {};",
        "untaken-branch": "if (globalThis.nothing) {\n  exports.requestJson = requestJson;\n  exports.default = requestJson;\n}",
        "never-run": "exports.start = () => {\n  exports.requestJson = requestJson;\n  exports.default = requestJson;\n};",
        "module-guard": f'if (typeof module !== "undefined") {{\n  module.exports = {LITERAL};\n}}',
    }.items()
}
EXPORTS["let-rewritten"] = (
    'let { requestJson } = require("../../lib/request-json.js");\n'
    + OTHER_FN
    + f"requestJson = other;\nmodule.exports = {LITERAL};"
)
EXPORTS["esm"] = LIBRARY["lib/both.js"].replace('"./', '"../../lib/')
EXPORTS["esm-default"] = 'import { requestJson } from "../../lib/request-json.js";\nexport default requestJson;\n'
MEMBER = 'require("../../lib/request-json.js").requestJson'
EXPORTS["reexport-member"] = f"exports.requestJson = {MEMBER};\nexports.default = {MEMBER};"
# What tsc emits for `export { requestJson } from "./m"`.
EXPORTS["define-getter"] = 'const api = require("../../lib/request-json.js");\n' + "\n".join(
    f'Object.defineProperty(exports, "{name}", {{ enumerable: true, get() {{ return api.requestJson; }} }});'
    for name in ("__esModule", "requestJson", "default")
)

# `api.js` calls its own export from `run`, which `use.js` calls.
SELF_CALLS = {
    name: f"{head}\n{define} = () => {{{{\n{{mark}}\n{call}({{url}});\n}}}};"
    for name, head, define, call in (
        ("self-exports", "exports.requestJson = requestJson;", "exports.run", "exports.requestJson"),
        # As tsc emits an exported const.
        (
            "self-tsc",
            "exports.requestJson = void 0;\nexports.requestJson = requestJson;",
            "exports.run",
            "exports.requestJson",
        ),
        (
            "self-module",
            "module.exports.requestJson = requestJson;",
            "module.exports.run",
            "module.exports.requestJson",
        ),
        ("self-crossed", "exports.requestJson = requestJson;", "exports.run", "module.exports.requestJson"),
        (
            "self-overwritten",
            "exports.requestJson = requestJson;\nexports.requestJson = other;",
            "exports.run",
            "exports.requestJson",
        ),
        (
            "self-literal-overwritten",
            "exports = module.exports = {{ requestJson }};\nexports.requestJson = other;",
            "exports.run",
            "exports.requestJson",
        ),
    )
}

# `api.js` exports the client under another name, or as itself for the caller to name.
RENAMED_EXPORTS = {"renamed": CLIENT + "exports.send = requestJson;", "renamed-whole": EXPORTS["bare-function"]}
RENAMED_USES = {
    "renamed": {
        "send-member": "{mark}\n{x}.send({url});",
        "send-destructured": "const {{ send }} = {x};\n{mark}\nsend({url});",
        "send-held": "const held = {x};\n{mark}\nheld.send({url});",
    },
    "renamed-whole": {
        "whole-inline": "{mark}\n{x}({url});",
        "whole-held": "const send = {x};\n{mark}\nsend({url});",
    },
}

# `api.js` exports by name the namespace of `users.js`, whose `default` is the client.
NAMESPACE = 'import * as users from "./users.js";\nexport { users };'
NAMESPACE_EXPORTS = {
    "cjs-default-namespace": CLIENT + "exports.default = requestJson;",
    "esm-default-namespace": 'import { requestJson } from "../../lib/request-json.js";\nexport default requestJson;',
}

# `api.js` offers the instance client, as `http`, as `default`, or as itself.
HTTP = 'const { http } = require("../../lib/http.js");\n'
INSTANCE_EXPORTS = {
    "instance-esm": 'import { http } from "../../lib/http.js";\nexport { http };\nexport default http;\n',
    "instance-members": HTTP + "exports.http = http;\nexports.default = http;",
    "instance-literal": HTTP + "module.exports = { http, default: http };",
    "instance-whole": 'module.exports = require("../../lib/http.js").default;',
}
INSTANCE_USES = {
    "instance-member": "{mark}\n{x}.http.get({url});",
    "instance-default": "{mark}\n{x}.default.get({url});",
    "instance-destructured-default": "const {{ default: api }} = {x};\n{mark}\napi.get({url});",
    "instance-direct": "{mark}\n{x}.get({url});",
}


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
# The import binds the value itself, so a use calls it.
STATIC_LOADS = {
    "import-named": Load("requestJson", 'import { requestJson } from "./api.js";', esm=True),
    "import-default": Load("f", 'import f from "./api.js";', esm=True),
}
# The same for the one name a renamed export or a namespace export adds.
NAMED_LOADS = {
    "import-send": Load("send", 'import { send } from "./api.js";', esm=True),
    "import-users": Load("users", 'import { users } from "./api.js";', esm=True),
}
CALL_USES = {"call": "{mark}\n{x}({url});"}

USES = {
    "member": "{mark}\n{x}.requestJson({url});",
    "default": "{mark}\n{x}.default({url});",
    "destructured": "const {{ requestJson }} = {x};\n{mark}\nrequestJson({url});",
    "destructured-default": "const {{ default: rj }} = {x};\n{mark}\nrj({url});",
    "held": "const held = {x};\n{mark}\nheld.requestJson({url});",
    "held-default": "const held = {x};\n{mark}\nheld.default({url});",
    "holder": "const box = {{}};\nbox.api = {x};\n{mark}\nbox.api.requestJson({url});",
    "let-rewritten": "let {{ requestJson }} = {x};\nrequestJson = fake;\n{mark}\nrequestJson({url});",
}
NAMESPACE_USES = {
    "namespace-by-name": "const {{ users }} = {x};\n{mark}\nusers.default({url});",
    "namespace-member": "{mark}\n{x}.users.default({url});",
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
    "assigned-unrelated": "c.unrelated = fake;",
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
    "other-file-destructured": 'require("./patch.js");',
    "other-file-assign": 'require("./patch.js");',
}
# The `patch.js` of each write another file makes.
PATCHES = {
    "other-file": 'require("./api.js").requestJson = () => {};\n',
    "other-file-destructured": '[require("./api.js").requestJson] = [() => {}];\n',
    "other-file-assign": 'Object.assign(require("./api.js"), { requestJson: () => {} });\n',
}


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
        load = {**LOADS, **STATIC_LOADS, **NAMED_LOADS}[self.load]
        url = f'"/api/c{number}"'
        mark = f'globalThis.reached("c{number}");'
        x = load.expr
        writes = ""
        if self.write:
            template = {**WRITES, **CLOSURE_WRITES, **UNFOLLOWED_WRITES}[self.write]
            holder = "let" if self.write == "receiver" else "const"
            writes = f"{holder} c = {x};\n" + template.format(url=url, mark=mark)
            x = "c"
        if self.export in SELF_CALLS:
            api = CLIENT + OTHER_FN + SELF_CALLS[self.export].format(url=url, mark=mark)
            use = f"{x}.run();"
        else:
            namespaces = dict.fromkeys(NAMESPACE_EXPORTS, NAMESPACE)
            api = {**EXPORTS, **RENAMED_EXPORTS, **INSTANCE_EXPORTS, **namespaces}[self.export]
            uses = {**USES, **INSTANCE_USES, **CALL_USES, **NAMESPACE_USES}
            uses |= RENAMED_USES["renamed"] | RENAMED_USES["renamed-whole"]
            use = "" if self.write in CLOSURE_WRITES else uses[self.use].format(x=x, url=url, mark=mark)
        # Without module syntax TypeScript reads a file as a global script, whose names collide across cases.
        head, foot = ("export {};\n", "") if load.esm else ("", "module.exports = {};\n")
        fakes = "const fake = () => {};\nconst fakeModule = { requestJson: fake, default: fake };"
        parts = (load.before, writes, use, load.after)
        files = {
            "use.js": head + fakes + "\n" + "\n".join(p for p in parts if p) + "\n" + foot,
            "api.js": api + "\n",
        }
        if self.load == "passed-on":
            files["helper.js"] = HELPER
        if self.write in PATCHES:
            files["patch.js"] = PATCHES[self.write]
        if self.export in NAMESPACE_EXPORTS:
            files["users.js"] = NAMESPACE_EXPORTS[self.export] + "\n"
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
        *(Case(e, "require", "destructured", write) for e, write in product(("literal", "exports-members"), PATCHES)),
        *(
            Case(e, load, use)
            for e, uses in RENAMED_USES.items()
            for load, use in product(("require", "alias", "import", "namespace"), uses)
        ),
        Case("renamed", "import-send", "call"),
        Case("renamed-whole", "import-default", "call"),
        *(Case(e, load, use) for e, load, use in product(NAMESPACE_EXPORTS, ("require", "import"), NAMESPACE_USES)),
        *(Case(e, "import-users", "default") for e in NAMESPACE_EXPORTS),
        *(Case(e, load, "member") for e, load in product(SELF_CALLS, ("require", "alias", "import"))),
        *(Case(e, load, "call") for e, load in product(EXPORTS, STATIC_LOADS)),
        *(
            Case(e, load, use)
            for e, load, use in product(INSTANCE_EXPORTS, ("require", "alias", "import", "namespace"), INSTANCE_USES)
        ),
        *(
            Case(e, "import-default", use)
            for e, use in product(INSTANCE_EXPORTS, ("instance-direct", "instance-default"))
        ),
    ]
    return list(dict.fromkeys(table))


DEFAULT_USES = ("default", "held-default", "destructured-default")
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
# Unproven loads through a name the load report does not count: a `let` alias, and `createRequire` under another name.
UNREPORTED = ("let-same", "create-other-name")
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
    "module-guard",
    "spread",
    "spread-beside",
)
# The loads and uses that give a row today for an export the file never leaves the client in; a named import of an
# export written twice is reported.
REPLACED_EXPORT_READS = (
    (("require",), tuple(use for use in USES if use != "let-rewritten")),
    (("import",), ("member", "destructured", "held")),
    (("namespace",), ("member", "destructured", "held", "holder")),
)

# A module with `import` in it types a holder's member from the assignment, which gives no row, as on main.
HOLDER_LOADS = ("require", "namespace")

SILENT = "a fetch with neither a row nor a diagnostic"
FALSE_ROW = "a row for a fetch that does not happen"


def expected_violations() -> dict[str, tuple[str, str]]:
    """The cases that break a rule, each with the kind of violation and why."""
    unproven = "a load that is not proven is reported only where the checker lists a default export"
    unreported = "a load through a `let` alias or a `createRequire` under another name is not reported"
    loads = tuple(load for load in UNPROVEN if load not in UNREPORTED)
    getter = "the checker lists a getter export; what it returns is not read"
    holder = "the checker types a holder's member from the assignment, which reads nothing from these exports"
    groups = [
        (
            FALSE_ROW,
            "a write through another name of the object, or by a function handed it, is not followed",
            (("literal", "exports-members"), ("require",), ("member",), ("other-name", "indirect-assign", "patched")),
        ),
        (
            FALSE_ROW,
            "another file writes the export, which is read as a member",
            (("literal", "exports-members"), ("require",), ("member",), PATCHES),
        ),
        (
            FALSE_ROW,
            "another file writes the export, which is read by name",
            (("exports-members",), ("require",), ("destructured",), PATCHES),
        ),
        (
            FALSE_ROW,
            "limit: a write by `eval` is not read",
            (("literal", "exports-members"), ("require",), ("member",), ("eval",)),
        ),
        *(
            (
                FALSE_ROW,
                "the export is defined only where loading the file does not run it",
                (("never-run", "untaken-branch"), *reads),
            )
            for reads in (*REPLACED_EXPORT_READS, (("import-named",), ("call",)))
        ),
        *(
            (FALSE_ROW, "a later assignment replaces the export that holds the client", (("written-twice",), *reads))
            for reads in REPLACED_EXPORT_READS
        ),
        (
            SILENT,
            "a client a CommonJS file exports under another name is not followed",
            (("renamed",), ("require", "alias", "import", "namespace"), RENAMED_USES["renamed"]),
        ),
        (
            SILENT,
            "a client a CommonJS file exports under another name is not followed",
            (("renamed",), ("import-send",), ("call",)),
        ),
        (
            SILENT,
            "a client a CommonJS file exports under another name is not followed",
            (("renamed-whole",), ("require", "alias"), RENAMED_USES["renamed-whole"]),
        ),
        (
            FALSE_ROW,
            "the `default` of a CommonJS module without `__esModule` is read through a namespace exported by name",
            (("cjs-default-namespace",), ("require",), ("namespace-by-name",)),
        ),
        (
            FALSE_ROW,
            "the `default` of a CommonJS module without `__esModule` is read through a namespace exported by name",
            (("cjs-default-namespace",), ("import-users",), ("default",)),
        ),
        (
            SILENT,
            "a namespace destructured from the result of `import()` gets neither a row nor a diagnostic",
            (("esm-default-namespace",), ("import",), ("namespace-by-name",)),
        ),
        (SILENT, unproven, (("literal", "whole"), loads, DEFAULT_USES)),
        (SILENT, unproven, (OBJECT_EXPORTS, ("alias",), DEFAULT_USES)),
        (SILENT, unreported, (("literal", "whole", "esm"), UNREPORTED, DEFAULT_USES)),
        (SILENT, getter, (("define-getter",), ("require", "import", "namespace"), ("member", "destructured", "held"))),
        (SILENT, getter, (("define-getter",), ("require", "alias"), DEFAULT_USES)),
        (SILENT, getter, (("define-getter",), HOLDER_LOADS, ("holder",))),
        (SILENT, holder, (("assigned-later", "conditional-value"), HOLDER_LOADS, ("holder",))),
        (SILENT, holder, (("getter",), ("require", "namespace"), ("holder",))),
        (SILENT, holder, (("reexport-member",), ("namespace",), ("holder",))),
        (
            FALSE_ROW,
            "the checker gives `const { default: f } = require(m)` of `module.exports = fn` the function",
            (("bare-function",), ("require",), ("destructured-default",)),
        ),
        (
            SILENT,
            "a named import of a CommonJS member whose value is not the client itself is not followed",
            (("assigned-later", "conditional-value", "define-getter", "reexport-member"), ("import-named",), ("call",)),
        ),
        (
            SILENT,
            "an instance client that is a CommonJS file's whole `module.exports` is not followed",
            (("instance-whole",), ("require", "alias", "import", "namespace", "import-default"), ("instance-direct",)),
        ),
        (SILENT, getter, (("getter",), ("import-named",), ("call",))),
        (
            FALSE_ROW,
            "member access follows the client's value, though its module later sets the name to `void 0`",
            (("exports-voided", "void-after-value"), ("require", "namespace"), ("member", "held", "holder")),
        ),
        (
            SILENT,
            "Bun gives a default import of `module.exports = require(m)` the default export of an ES module `m`",
            (("whole",), ("import-default",), ("call",)),
        ),
        (SILENT, unproven, (("instance-literal",), ("alias",), ("instance-default", "instance-destructured-default"))),
        (
            SILENT,
            "`.default` on a default import of a `module.exports = { ... }` file is not reported",
            (("instance-literal",), ("import-default",), ("instance-default",)),
        ),
    ]
    return {Case(*case).name: (kind, why) for kind, why, dims in groups for case in product(*dims)}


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
    if (imported) {
      const value = require(imported);
      const names = await import(pathToFileURL(imported).href);
      if (["requestJson", "http"].some((name) => value[name] && !names[name])) hidden.push(id);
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
    hidden: set[str]
    rowed: set[str]
    fetched: set[str]
    bystanders: list[str]


def tree(table: list[Case]) -> dict[str, str]:
    """The oracle's repository: the library, the bystanders and one directory per case."""
    files = dict(LIBRARY)
    files.update({f"bystanders/{name}": text for name, text in BYSTANDERS.items()})
    for number, case in enumerate(table):
        files.update({f"cases/c{number}/{name}": text for name, text in case.files(number).items()})
    return files


def run_oracle(root: Path, toolchain: ts_bridge.Toolchain) -> Result:
    table = cases()
    repo = git_init(root / "repo")
    write_tree(repo, tree(table))
    scan = Scan(repo, route_map.scan_frontend(repo, replace(JS_FRONTEND, clients=CLIENTS), toolchain))

    driver = root / "driver.cjs"
    driver.write_text(DRIVER, encoding="utf-8")
    entries = []
    for number, case in enumerate(table):
        folder = repo / "frontend" / "cases" / f"c{number}"
        imported = str(folder / "api.js") if case.load in ("import", "namespace", "import-default") else None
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
    rowed: set[str] = set()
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
        said_here = said.get(key, [])
        at_call_or_load = any(
            url in (text := sources[name].split("\n")[line - 1])
            or (name != "api.js" and re.search(r"require|import|load|\./", text))
            for name, line in said_here
        )
        row, fetch = url in rows.get(key, ()), url in fetched
        if row and fetch:
            rowed.add(case.name)
        if row and not fetch:
            violations[case.name] = FALSE_ROW
        elif fetch and not row and not at_call_or_load:
            violations[case.name] = SILENT
        else:
            continue
        files[case.name] = "".join(f"--- {key}/{name}\n{text}" for name, text in sources.items())
    return Result(
        table,
        skipped,
        violations,
        files,
        {case.name for number, case in enumerate(table) if f"c{number}" in set(ran["hidden"]) & reached},
        rowed,
        {case.name for number, case in enumerate(table) if f"/api/c{number}" in fetched},
        [f"{call['file']}:{call['line']} row" for call in scan.calls if call["file"].startswith("frontend/bystanders/")]
        + [
            f"{p.file}:{p.line} {p.message}" for p in scan.problems if (p.file or "").startswith("frontend/bystanders/")
        ],
    )


def test_rows_agree_with_the_runtime(
    typescript_toolchain: ts_bridge.Toolchain, tmp_path_factory: pytest.TempPathFactory
) -> None:
    result = run_oracle(tmp_path_factory.mktemp("load-oracle"), typescript_toolchain)
    refused = {
        name: error for name, error in result.skipped.items() if not error.startswith(("TypeError", "SyntaxError"))
    }
    assert not refused
    assert len(result.skipped) < len(result.cases) / 4
    assert not result.bystanders, result.bystanders
    expected = {name: kind for name, (kind, _) in expected_violations().items()}
    new = {name: kind for name, kind in result.violations.items() if expected.get(name) != kind}
    shown = "\n".join(f"{name}: {kind}\n{result.files[name]}" for name, kind in list(new.items())[:12])
    # A runtime that does not reach the call, or does not make the fetch, cannot show that a case is fixed.
    gone = sorted(
        name
        for name in set(expected) - set(result.violations) - result.hidden - set(result.skipped)
        if expected[name] != SILENT or name in result.fetched
    )
    assert not new, f"{len(new)} cases:\n{shown}"
    assert not gone, f"no longer violations; take them off the list: {gone}"
    recorded = set(ROWS_FILE.read_text(encoding="utf-8").splitlines())
    lost = sorted(recorded - result.rowed - result.hidden - set(result.skipped))
    assert not lost, f"{len(lost)} true rows lost: {lost[:20]}"
    unrecorded = sorted(result.rowed - recorded)
    assert not unrecorded, f"add these true rows to {ROWS_FILE.name}: {unrecorded}"
