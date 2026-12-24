"""Route rows and methods for values a program writes after setting them, against the runtime: every case is a
directory of one repository, the frontend analysis reads it once and the JavaScript runtime runs it once. A
request is ``METHOD url``, and each case has one judged call, the line its ``/*call*/`` marks.

A row must be a request, an ``UNKNOWN`` method only beside its limitation, and a request must be a row or a
diagnostic at the call. A ``KEPT`` case, ordinary code whose rows must stay, must also give exactly its requests
as rows, and no diagnostic or limitation but the report of a client named without being called.
``expected_violations`` names the cases where this does not hold, by cause.
"""

from __future__ import annotations

import json
import random
import re
import subprocess
from collections.abc import Callable, Sequence
from dataclasses import dataclass, replace
from itertools import product
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest
from fixture_repo import git_init
from test_route_map import (
    ALIAS_CLIENTS,
    ALIAS_REQUEST_JSON,
    API_CLIENT,
    API_CLIENT_SPEC,
    JS_FRONTEND,
    ClientSpec,
    write_tree,
)

from stack_intel import route_map, ts_bridge, verify
from stack_intel.problems import Problem

# `combinations` imports this module.
if TYPE_CHECKING:
    from combinations import Said

pytestmark = pytest.mark.usefixtures("module_git")

CALL = "/*call*/"

# Each changes, or leaves alone, the init a caller hands it before it requests.
CHANGING_CLIENTS = {
    "putInit": '  init.method = "PUT";\n  return fetch(url, init);',
    "putArgs": '  arguments[1].method = "PUT";\n  return fetch(url, init);',
    "putAssign": '  init = { ...init, method: "PUT" };\n  return fetch(url, init);',
    "putAlias": '  const o = init;\n  o.method = "PUT";\n  return fetch(url, o);',
    "putCallee": "  force(init);\n  return fetch(url, init);",
    "putCopy": '  const o = { ...init };\n  o.method = "PUT";\n  return fetch(url, o);',
    "putObjAssign": '  Object.assign(init, { method: "PUT" });\n  return fetch(url, init);',
    "putIfNone": '  if (!init.method) init.method = "PUT";\n  return fetch(url, init);',
    "putForced": '  return fetch(url, { ...init, method: "PUT" });',
    "putLate": '  return fetch(url, { method: "PUT", ...init });',
    "putChain": "  return putForced(url, init);",
    "putDefault": '  init = init || {};\n  init.credentials = "include";\n  return fetch(url, init);',
    "putHeaders": '  init.headers = { a: "1" };\n  return fetch(url, init);',
    "putFill": '  init.method = init.method || "GET";\n  return fetch(url, init);',
    "putFresh": '  init = { ...init, credentials: "include" };\n  return fetch(url, init);',
    "putNested": '  if (init.headers) init.headers.x = "1";\n  return fetch(url, init);',
    "putUrl": '  arguments[0] = "/api/other";\n  return fetch(url, init);',
    "putDeclared": '  init.method = "PUT";\n  return fetch(url, init);',
    "putDeclaredCopy": '  return fetch(url, { ...init, method: "PUT" });',
    # Copies and literals spelled another way.
    "putObjCopy": '  return fetch(url, Object.assign({}, init, { method: "PUT" }));',
    "putObjUnder": '  return fetch(url, Object.assign({ method: "PUT" }, init));',
    "putObjBracket": '  return fetch(url, Object["assign"]({}, init, { method: "PUT" }));',
    "putObjParens": '  return fetch(url, (Object).assign({}, init, { method: "PUT" }));',
    "putObjBroken": '  return fetch(url, Object\n    .assign({}, init, { method: "PUT" }));',
    "putLet": '  let o = { ...init, method: "PUT" };\n  return fetch(url, o);',
    "putCopyCallee": "  const o = { ...init };\n  force(o);\n  return fetch(url, o);",
    "putSpread": '  return fetch(url, { ...init, ...{ method: "PUT" } });',
    "putMaybe": '  return fetch(url, { ...init, ...(init?.headers ? { method: "PUT" } : {}) });',
    "putRest": '  const { method, ...rest } = init || {};\n  return fetch(url, { ...rest, method: "PUT" });',
    "putDrop": "  const { method, ...rest } = init || {};\n  return fetch(url, rest);",
    "putBack": '  const { method = "GET", ...rest } = init || {};\n  return fetch(url, { ...rest, method });',
    "putAliasChain": "  const o = init;\n  return putForced(url, o);",
    # A literal where the caller gives no init.
    "putOr": '  return fetch(url, init || { method: "PUT" });',
    "putGiven": '  if (!init) init = { method: "PUT" };\n  return fetch(url, init);',
    "putParam": "  return fetch(url, init);",
    "putReplaced": '  init = { method: "PUT" };\n  return fetch(url, init);',
    # The method passed on, normalised.
    "putNormal": '  return fetch(url, { ...init, method: (init?.method || "GET").toUpperCase() });',
    "putShort": '  const method = (init?.method ?? "GET").toUpperCase();\n  return fetch(url, { ...init, method });',
    "putHelper": '  init = init || {};\n  init.method = upper(init.method || "GET");\n  return fetch(url, init);',
    "putHelperCopy": "  return fetch(url, { ...init, method: upper(init?.method) });",
    "putHelperForced": "  init.method = pick(init.method);\n  return fetch(url, init);",
    "putIfBody": (
        '  init = init || {};\n  if (init.body && !init.method) init.method = "POST";\n  return fetch(url, init);'
    ),
    "putBodyFirst": (
        '  init.body = "{}";\n  if (init.body && !init.method) init.method = "PUT";\n  return fetch(url, init);'
    ),
    "putAgain": '  let o = { ...init };\n  o = { ...o, method: "PUT" };\n  return fetch(url, o);',
    "putLater": '  let o;\n  o = { ...init, method: "PUT" };\n  return fetch(url, o);',
    "putKeptLet": "  let o = { ...init };\n  o = { ...o, headers: {} };\n  return fetch(url, o);",
    # The rest of the init.
    "putSkip": "  const { skipAuth, ...rest } = init || {};\n  return fetch(url, { ...rest });",
    "putParamRest": "  return fetch(url, { ...rest });",
    "putRestSet": (
        '  const { skipAuth, ...rest } = init || {};\n  rest.method = "PUT";\n  return fetch(url, { ...rest });'
    ),
    "putRestOver": (
        '  const { skipAuth, ...rest } = init || {};\n  Object.assign(rest, { method: "PUT" });\n'
        "  return fetch(url, rest);"
    ),
    "putRestHanded": "  const { skipAuth, ...rest } = init || {};\n  force(rest);\n  return fetch(url, rest);",
    # Two clients that call each other.
    "putPing": "  if (init?.again) return putPong(url, init);\n  return fetch(url, init);",
    "putPong": '  if (init?.never) return putPing(url, init);\n  return fetch(url, { ...init, method: "PUT" });',
}
# Each requests with an init of its own, or changes the one it is handed only for some callers. Callers give a body too.
BUILT_CLIENTS = {
    # A new init.
    "putNew": '  return fetch(url, { method: "PUT", headers: init?.headers });',
    "getNew": '  return fetch(url, { method: "GET", headers: init?.headers });',
    "passNew": "  return fetch(url, { method: init?.method, headers: init?.headers });",
    "passOr": '  return fetch(url, { method: init?.method || "GET" });',
    "passTaken": '  const { method = "GET", headers } = init || {};\n  return fetch(url, { method, headers });',
    "dropNew": "  return fetch(url, { headers: init?.headers });",
    "dropTaken": "  const { headers } = init || {};\n  return fetch(url, { headers });",
    "dropBare": "  return fetch(url);",
    "putTaken": '  const { headers } = init || {};\n  return fetch(url, { method: "PUT", headers });',
    "putBuilt": '  const options = { method: "PUT", headers: init?.headers };\n  return fetch(url, options);',
    "putBuiltLater": """  const options = { headers: {} };\n  options.method = "PUT";\n  return fetch(url, options);""",
    "passBuilt": (
        "  const options = { headers: {} };\n  if (init?.method) options.method = init.method;\n"
        "  return fetch(url, options);"
    ),
    "passOnto": "  const options = {};\n  Object.assign(options, init);\n  return fetch(url, options);",
    "passDefaulted": (
        '  const options = { method: "GET", headers: {} };\n'
        "  if (init?.method) options.method = init.method;\n  return fetch(url, options);"
    ),
    "passFilled": (
        '  const options = { method: init?.method || "GET" };\n'
        "  if (init?.body) options.body = init.body;\n  return fetch(url, options);"
    ),
    "bodyBuilt": (
        '  const options = { method: init?.method ?? "GET" };\n'
        '  if (init?.body) options.method = "POST";\n  return fetch(url, options);'
    ),
    "bodyPicked": '  return fetch(url, { method: init?.body ? "POST" : "GET" });',
    "passLet": ('  let method = "GET";\n  if (init?.method) method = init.method;\n  return fetch(url, { method });'),
    "passLetLate": (
        '  let method = init?.method;\n  method ??= "GET";\n  method = method.toUpperCase();\n'
        "  return fetch(url, { method });"
    ),
    "bodyLet": (
        '  let { method = "GET" } = init || {};\n  if (init?.body) method = "POST";\n  return fetch(url, { method });'
    ),
    "passAnd": '  return fetch(url, { method: (init && init.method) || "GET" });',
    "passAndUpper": '  return fetch(url, { method: (init?.method && init.method.toUpperCase()) || "GET" });',
    "bodyRest": (
        "  const { body, ...rest } = init || {};\n"
        '  return fetch(url, { ...rest, method: body ? "POST" : rest.method, body });'
    ),
    "passLater": "  let options;\n  options = { method: init?.method };\n  return fetch(url, options);",
    "putLaterNew": '  let options = { headers: {} };\n  options = { method: "PUT" };\n  return fetch(url, options);',
    # A spread that gives the caller's method back, or only sometimes.
    "passSpreadAnd": "  return fetch(url, { ...(init?.method && { method: init.method }), headers: init?.headers });",
    "passSpreadChosen": (
        "  const { method } = init || {};\n  return fetch(url, { headers: {}, ...(method ? { method } : {}) });"
    ),
    "passSpreadOver": (
        '  return fetch(url, { method: "GET", ...(init && init.method && { method: init.method.toUpperCase() }) });'
    ),
    "passSpreadNested": (
        '  return fetch(url, { headers: {}, ...(init?.method ? { ...{ method: init.method } } : { method: "GET" }) });'
    ),
    "dropSpread": "  return fetch(url, { ...(globalThis.unset ? { method: init?.method } : {}) });",
    "bodySpread": '  return fetch(url, { ...init, ...(init?.body && { method: "POST" }) });',
    # A method chosen by the body, or by the method itself.
    "bodyOr": '  return fetch(url, { ...init, method: init?.method || (init?.body ? "POST" : "GET") });',
    "bodyRestOr": (
        "  const { body, ...rest } = init || {};\n"
        '  return fetch(url, { method: body ? "POST" : "GET", ...rest, body });'
    ),
    "bodyFilled": (
        '  init = init || {};\n  if (init.body) init.method = init.method || "POST";\n  return fetch(url, init);'
    ),
    "bodyFilledShort": '  init = init || {};\n  if (init.body) init.method ||= "POST";\n  return fetch(url, init);',
    "lowered": '  return fetch(url, { ...init, method: (init?.method || "get").toLowerCase() });',
    "testedIf": (
        '  if (init?.method === "POST") return fetch(url, { method: "POST", body: init.body });\n'
        "  return fetch(url, init);"
    ),
    "testedNot": (
        '  if (init?.method !== "DELETE") return fetch(url, init);\n  return fetch(url, { method: "DELETE" });'
    ),
    "testedSwitch": (
        '  switch (init?.method) {\n    case "POST":\n      return fetch(url, { method: "POST", body: init.body });\n'
        '    case "PUT":\n    case "PATCH":\n      return fetch(url, { ...init });\n'
        "    default:\n      return fetch(url, init);\n  }"
    ),
    "testedMethod": (
        '  const method = (init?.method || "GET").toUpperCase();\n'
        '  if (method === "GET") return fetch(url, { headers: init?.headers });\n'
        "  return fetch(url, { ...init, method });"
    ),
    "testedList": (
        '  if (["POST", "PUT"].includes(init?.method)) return fetch(url, { ...init, method: init.method });\n'
        '  return fetch(url, { method: init?.method ?? "GET" });'
    ),
    "testedBoth": (
        '  if (init?.method && init.method.toUpperCase() !== "GET") return fetch(url, { ...init, headers: {} });\n'
        "  return fetch(url, { headers: init?.headers });"
    ),
    "testedForced": (
        '  if (init?.method === "DELETE") return fetch(url, { method: "PUT" });\n  return fetch(url, init);'
    ),
    # The same through `async` helpers.
    "putAsync": "  return fetch(url, await putLater(init));",
    "putAsyncNew": "  return fetch(url, await newLater(init));",
    "putAsyncWritten": "  const o = await writtenLater(init);\n  return fetch(url, o);",
    "passAsync": "  return fetch(url, await authed(init));",
    "passAsyncNamed": "  const options = await authed(init);\n  return fetch(url, options);",
    "passAsyncAgain": "  init = await authed(init);\n  return fetch(url, init);",
    "passAsyncMethod": "  return fetch(url, { ...init, method: await picked(init?.method) });",
    # A default before a copy that may be left out.
    "dropAfterDefault": '  return fetch(url, { method: "GET", ...(Math.random() < 2 ? {} : init) });',
    "dropAfterDefaultAnd": '  return fetch(url, { method: "GET", ...(Math.random() > 2 && init) });',
    "dropAfterDefaultAssigned": (
        '  return fetch(url, Object.assign({ method: "GET" }, Math.random() < 2 ? {} : init));'
    ),
    "passAfterDefault": '  return fetch(url, { method: "GET", ...init });',
    # Members taken out that cannot be the method.
    "passDeleteList": (
        '  const o = { ...init };\n  for (const k of ["json", "timeout"]) delete o[k];\n  return fetch(url, o);'
    ),
    "passDeleteEach": (
        '  const o = { ...init };\n  ["json", "timeout"].forEach((k) => delete o[k]);\n  return fetch(url, o);'
    ),
    "passDeleteUnset": (
        "  const o = { ...init };\n  Object.keys(o).forEach((k) => o[k] === undefined && delete o[k]);\n"
        "  return fetch(url, o);"
    ),
    # The method taken out: a caller that names none keeps the default.
    "passDropListed": '  const o = { ...init };\n  for (const k of ["method"]) delete o[k];\n  return fetch(url, o);',
    "passDropOwn": "  const o = init || {};\n  delete o.method;\n  return fetch(url, o);",
    "passDropReflect": '  const o = { ...init };\n  Reflect.deleteProperty(o, "method");\n  return fetch(url, o);',
    "getVerb": "  return http.get(url);",
    "unlessGiven": "  if (!init) return fetch(url);\n  return fetch(url, init);",
    # `arguments` handed on.
    "putArgsHanded": "  forceAll(arguments);\n  return fetch(url, init);",
    "passApplied": "  return fetch.apply(this, arguments);",
    "passSpreadOn": "  return fetch(...arguments);",
    # A one-return helper makes the init.
    "putWrapped": "  return fetch(url, withPut(init));",
    "putRemade": "  return fetch(url, remade(init));",
    "putNamed": '  return fetch(url, withMethod(init, "PUT"));',
    "putByHelper": "  return fetch(url, written(init));",
    "passWrapped": "  return fetch(url, withAccept(init));",
    "putMerged": '  return fetch(url, merge(init, { method: "PUT" }));',
    "passMerged": '  return fetch(url, merge({ method: "GET" }, init));',
    "passUnder": '  const defaults = { method: "GET" };\n  return fetch(url, { ...defaults, ...init });',
    "passRemade": "  return fetch(url, same(init));",
    # A method only where the caller's is missing, or asks for more.
    "fillEither": '  return fetch(url, init?.method ? init : { ...init, method: "GET" });',
    "fillIf": '  if (!init?.method) return fetch(url, { ...init, method: "GET" });\n  return fetch(url, init);',
    "bodyIf": '  if (init?.body) return fetch(url, { ...init, method: "POST" });\n  return fetch(url, init);',
    "bodyEither": '  return fetch(url, init?.body ? { ...init, method: "POST" } : init);',
    "bodyAssigned": '  if (init?.body) init = { ...init, method: "POST" };\n  return fetch(url, init);',
    "bodyWritten": '  if (init?.body) init.method = "POST";\n  return fetch(url, init);',
    # A preflight beside the request, and a client that only sends one.
    "probeCopy": '  await fetch(url, { ...init, method: "HEAD" });\n  return fetch(url, init);',
    "probeNew": '  await fetch(url, { method: "HEAD" });\n  return fetch(url, init);',
    "probeChecked": (
        '  const probed = await fetch(url, { method: "HEAD" });\n'
        "  if (probed.ok === false) throw probed;\n  return fetch(url, init);"
    ),
    # A `HEAD` request the client returns is one its callers make.
    "probeHeld": (
        '  if (!globalThis.unset) {\n    const r = await fetch(url, { ...init, method: "HEAD" });\n    return r;\n  }\n'
        "  return fetch(url, init);"
    ),
    "probeAssigned": (
        '  let r;\n  if (!globalThis.unset) r = await fetch(url, { method: "HEAD" });\n'
        "  if (r) return r;\n  return fetch(url, init);"
    ),
    "probeChained": (
        '  if (!globalThis.unset) return fetch(url, { method: "HEAD" }).then((r) => r);\n  return fetch(url, init);'
    ),
    "headOnly": '  return fetch(url, { ...init, method: "HEAD" });',
}
# A spread of what a function or a variable of the program gives, or of nothing the analysis can read, over the caller's
# init or under it.
SPREAD_CLIENTS = {
    "spreadHelper": "  return fetch(url, { ...init, ...putting() });",
    "spreadUnder": "  return fetch(url, { ...putting(), ...init });",
    "spreadNested": "  return fetch(url, { ...init, ...through() });",
    "spreadConst": "  const extra = putting();\n  return fetch(url, { ...init, ...extra });",
    "spreadAssigned": "  return fetch(url, Object.assign({}, init, putting()));",
    "spreadMember": "  return fetch(url, { ...init, ...auth.putting() });",
    "spreadCopy": "  const o = { ...init, ...putting() };\n  return fetch(url, o);",
    "spreadAwaited": "  return fetch(url, { ...init, ...(await later()) });",
    "spreadWritten": '  const e = plain();\n  e.method = "PUT";\n  return fetch(url, { ...init, ...e });',
    "spreadEither": "  return fetch(url, { ...init, ...either() });",
    "spreadRecursive": "  return fetch(url, { ...init, ...deeper(1) });",
    "spreadUnread": '  return fetch(url, { ...init, ...JSON.parse(\'{"method":"PUT"}\') });',
    "spreadPlain": "  return fetch(url, { ...init, ...plain() });",
    "spreadPlainUnder": "  return fetch(url, { ...plain(), ...init });",
    "spreadHeadersOf": "  return fetch(url, { ...init, ...headersOf(init) });",
    "spreadEitherPlain": "  return fetch(url, { ...init, ...whichever() });",
    "spreadPromise": "  return fetch(url, { ...init, ...later() });",
    "spreadMemberLiteral": "  return fetch(url, { ...init, ...auth.settings });",
    "spreadOverridden": '  return fetch(url, { ...init, ...either(), method: init?.method ?? "GET" });',
    # A branch or a return that is not the caller's init.
    "condNew": "  return fetch(url, globalThis.unset ? init : {});",
    "condUndefined": "  return fetch(url, globalThis.unset ? init : undefined);",
    "helperEmpty": "  return fetch(url, emptied(init));",
    "helperEarly": "  return fetch(url, early(init));",
    "helperKept": "  return fetch(url, kept(init));",
}
SPREAD_HEAD = (
    'const putting = () => ({ method: "PUT" });\n'
    "const through = () => putting();\n"
    'const later = async () => ({ method: "PUT" });\n'
    'const auth = { putting: () => ({ method: "PUT" }), settings: { headers: {} } };\n'
    "const plain = () => ({ headers: {} });\n"
    "const headersOf = (o) => ({ headers: o?.headers });\n"
    'function either() {\n  if (globalThis.unset) return {};\n  return { method: "PUT" };\n}\n'
    "function whichever() {\n  if (globalThis.unset) return {};\n  return { headers: {} };\n}\n"
    'function deeper(n) {\n  return n > 3 ? { method: "PUT" } : { ...deeper(n + 1) };\n}\n'
    "const emptied = (o) => {\n  if (!globalThis.unset) return {};\n  return { ...o, headers: {} };\n};\n"
    'const early = (o) => {\n  if (globalThis.unset) return o;\n  return { ...o, method: "PUT" };\n};\n'
    'const kept = (o) => {\n  if (o?.method) return o;\n  return { ...o, method: "GET" };\n};\n'
)
SPREAD_UNCHANGED = (
    "spreadPlain",
    "spreadPlainUnder",
    "spreadHeadersOf",
    "spreadEitherPlain",
    "spreadPromise",
    "spreadMemberLiteral",
    "spreadOverridden",
    "helperKept",
)
ASYNC_SPREADS = ("spreadAwaited",)
CHANGING_CLIENTS |= SPREAD_CLIENTS
CHANGING_CLIENTS |= BUILT_CLIENTS
# A client that fills, recases or replaces the method of the init before it tests it, or writes it under a test of it.
_FORCED = '  if (init?.method === "GET") return fetch(url, { ...init, method: "POST" });\n  return fetch(url, init);'
FILLED_CLIENTS = {
    name: f"  init = init || {{}};\n{write}\n{_FORCED}"
    for name, write in {
        "rwNullish": '  init.method ??= "GET";',
        "rwOr": '  init.method ||= "GET";',
        "rwIfNone": '  if (!init.method) init.method = "GET";',
        "rwTernary": '  init.method = init.method ? init.method : "GET";',
        "rwAssigned": '  init = { method: "GET", ...init };',
        "rwCopyHelper": "  init = withGet(init);",
        "rwFillHelper": "  fillGet(init);",
    }.items()
}
REWRITTEN_CLIENTS = FILLED_CLIENTS | {
    "rwRecased": f'  init = init || {{}};\n  init.method = (init.method || "GET").toUpperCase();\n{_FORCED}',
    "rwAssignedOn": f'  init = init || {{}};\n  Object.assign(init, {{ method: init.method || "GET" }});\n{_FORCED}',
    "rwUpper": (
        "  init = init || {};\n  init.method = init.method?.toUpperCase();\n"
        '  if (init.method === "PATCH") return fetch(url, { ...init, method: "POST" });\n  return fetch(url, init);'
    ),
    "rwMaybe": (
        '  init = init || {};\n  if (init.headers) init.method = "PUT";\n'
        '  if (init.method === "PUT") return fetch(url, { method: "POST" });\n  return fetch(url, init);'
    ),
    "rwListGrown": (
        '  if (grown.includes(init?.method)) return fetch(url, { ...init, method: "PUT" });\n  return fetch(url, init);'
    ),
    # The write itself stands under a test of the method.
    "rwUnder": '  if (init?.method === "DELETE") init.method = "POST";\n  return fetch(url, init);',
    "rwUnderNested": (
        '  if (init?.method) {\n    if (init.method === "DELETE") init.method = "POST";\n  }\n'
        "  return fetch(url, init);"
    ),
    "rwUnderSwitch": (
        '  switch (init?.method) {\n    case "DELETE":\n      init.method = "POST";\n  }\n  return fetch(url, init);'
    ),
    "rwUnderAnd": '  init?.method === "DELETE" && (init = { ...init, method: "POST" });\n  return fetch(url, init);',
    "rwUnderOr": '  init?.method !== "DELETE" || (init = { ...init, method: "POST" });\n  return fetch(url, init);',
    # Two clients: the inner one tests what the outer one passes it.
    "rwInner": _FORCED,
    "rwInnerPut": '  if (init?.method === "PUT") return fetch(url, { method: "DELETE" });\n  return fetch(url, init);',
    "rwPassFill": '  return rwInner(url, { ...init, method: init?.method || "GET" });',
    "rwPassUnder": '  return rwInner(url, { method: "GET", ...init });',
    "rwPassWritten": '  init = init || {};\n  init.method ||= "GET";\n  return rwInner(url, init);',
    "rwPassCopy": '  const o = { ...init };\n  o.method ||= "GET";\n  return rwInner(url, o);',
    "rwPassRest": '  const { method = "GET", ...rest } = init || {};\n  return rwInner(url, { ...rest, method });',
    "rwPassHelper": "  return rwInner(url, withGet(init));",
    "rwPassLiteral": '  return rwInnerPut(url, { method: "PUT" });',
    "rwPassSame": "  return rwInner(url, init);",
}
CHANGING_CLIENTS |= REWRITTEN_CLIENTS
REWRITTEN_HEADS = (
    'const withGet = (o) => ({ method: "GET", ...o });\n'
    'const fillGet = (o) => {\n  o.method = o.method || "GET";\n};\n'
    'const grown = ["HEAD"];\ngrown.push("GET");\n'
    + "".join(f'import {{ {name} }} from "./{name}.js";\n' for name in ("rwInner", "rwInnerPut"))
)
# Conditions on the init as applications write them: inline, held in a `const`, as an early return. Each client writes a
# method only for some caller, so the callers it leaves alone keep their row.
_SENT = "  return fetch(url, o);"
_POSTED = 'return fetch(url, { ...o, method: "POST" });'
_PICK = (
    "  const { body, json, method, ...others } = init || {};\n"
    '  const c = { method: body || json ? "POST" : "GET", ...others };\n'
)
READ_CLIENTS = {
    name: f"  const o = init || {{}};\n{lines}"
    for name, lines in {
        "rdHasBody": f"  if (o.body !== undefined) {_POSTED}\n{_SENT}",
        "rdHasBodyConst": f"  const has = o.body !== undefined;\n  if (has) {_POSTED}\n{_SENT}",
        "rdHasBodyEarly": f"  if (o.body === undefined) return fetch(url, o);\n  {_POSTED}",
        "rdForm": f"  if (o.body instanceof FormData) {_POSTED}\n{_SENT}",
        "rdFormConst": f"  const isForm = o.body instanceof FormData;\n  if (isForm) {_POSTED}\n{_SENT}",
        "rdFormEarly": f"  if (!(o.body instanceof FormData)) return fetch(url, o);\n  {_POSTED}",
        "rdIn": f'  if ("body" in o) {_POSTED}\n{_SENT}',
        "rdInConst": f'  const has = "body" in o;\n  if (has) {_POSTED}\n{_SENT}',
        "rdTypeof": f'  if (typeof o.body === "string") {_POSTED}\n{_SENT}',
        "rdAll": f"  const has = o.body !== undefined && o.method === undefined;\n  if (has) {_POSTED}\n{_SENT}",
        "rdNotNot": f"  const has = !!o.body;\n  if (has) {_POSTED}\n{_SENT}",
        "rdRenamed": f"  const opts = o;\n  if (opts.body) {_POSTED}\n{_SENT}",
        "rdWriteBody": f'  if (o.body) {{\n    o.method = "POST";\n    o.body = "x";\n  }}\n{_SENT}',
    }.items()
}
READ_CLIENTS |= {
    "rdCopied": f"  const o = {{ ...init }};\n  if (o.body) {_POSTED}\n{_SENT}",
    "rdCopyWritten": '  const c = { ...init };\n  if (init?.json) c.method = "POST";\n  return fetch(url, c);',
    # The client's own `body` is written only for a caller that passes one.
    "rdPick": _PICK + "  if (body) c.body = JSON.stringify(body);\n  return fetch(url, c);",
    "rdPickBlock": _PICK
    + "  if (body) {\n    c.headers = {};\n    c.body = JSON.stringify(body);\n  }\n  return fetch(url, c);",
    "rdPickConst": _PICK + "  const has = body !== undefined;\n  if (has) c.body = body;\n  return fetch(url, c);",
    "rdPickAnd": _PICK + "  body && (c.body = body);\n  return fetch(url, c);",
}
CHANGING_CLIENTS |= READ_CLIENTS
# The requests beside a client's own, which no caller's row states.
ASIDE = {name: frozenset({"HEAD"}) for name in ("probeCopy", "probeNew", "probeChecked", "optProbe")}
FORCE = 'const force = (o) => {\n  o.method = "PUT";\n};\n'
CLIENT_HEADS = {
    "putCallee": FORCE,
    "putCopyCallee": FORCE,
    "putRestHanded": FORCE,
    "putChain": 'import { putForced } from "./putForced.js";\n',
    "putAliasChain": 'import { putForced } from "./putForced.js";\n',
    "putHelper": "const upper = (m) => m.toUpperCase();\n",
    "putHelperCopy": 'function upper(m = "GET") {\n  return m.toUpperCase();\n}\n',
    "putHelperForced": 'const pick = () => "PUT";\n',
    "putPing": 'import { putPong } from "./putPong.js";\n',
    "putPong": 'import { putPing } from "./putPing.js";\n',
    "getVerb": 'import { http } from "./http.js";\n',
    "putArgsHanded": 'const forceAll = (all) => {\n  all[1].method = "PUT";\n};\n',
    "putWrapped": 'const withPut = (o) => ({ ...o, method: "PUT" });\n',
    "putRemade": 'const remade = (o) => ({ method: "PUT", headers: o?.headers });\n',
    "putNamed": "const withMethod = (o, m) => ({ ...o, method: m });\n",
    "putByHelper": 'function written(o = {}) {\n  o.method = "PUT";\n  return o;\n}\n',
    "passWrapped": 'const withAccept = (o) => ({ ...o, headers: { ...o?.headers, a: "1" } });\n',
    "putMerged": "const merge = (a, b) => ({ ...a, ...b });\n",
    "passMerged": "const merge = (a, b) => ({ ...a, ...b });\n",
    "passRemade": "const same = (o) => ({ method: o?.method, headers: o?.headers });\n",
}
CLIENT_HEADS |= dict.fromkeys(SPREAD_CLIENTS, SPREAD_HEAD)
# An inner client imports neither inner one.
CLIENT_HEADS |= {
    name: REWRITTEN_HEADS.split("import ")[0] if name.startswith("rwInner") else REWRITTEN_HEADS
    for name in REWRITTEN_CLIENTS
}
AUTHED = (
    'const token = async () => "t";\n'
    "async function authed(o = {}) {\n  return { ...o, headers: { ...o.headers, a: await token() } };\n}\n"
)
ASYNC_HEADS = {
    "putAsync": 'const putLater = async (o) => ({ ...o, method: "PUT" });\n',
    "putAsyncNew": 'const newLater = async (o) => ({ method: "PUT", headers: o?.headers });\n',
    "putAsyncWritten": 'async function writtenLater(o = {}) {\n  o.method = "PUT";\n  return o;\n}\n',
    "passAsync": AUTHED,
    "passAsyncNamed": AUTHED,
    "passAsyncAgain": AUTHED,
    "passAsyncMethod": 'async function picked(m = "GET") {\n  return m.toUpperCase();\n}\n',
}
CLIENT_HEADS |= ASYNC_HEADS
ASYNC_CLIENTS = ("probeCopy", "probeNew", "probeChecked", "probeHeld", "probeAssigned", *ASYNC_HEADS, *ASYNC_SPREADS)
CLIENT_PARAMS = {"putParam": 'url, init = { method: "PUT" }', "putParamRest": "url, { skipAuth, ...rest } = {}"}
DECLARED_DEFAULTS = {"putDeclared": "PUT", "putDeclaredCopy": "PUT"}

OPTION_CLIENTS = {
    "optPut": '  options.method = "PUT";\n  return fetch(options.url, options);',
    "optCopy": '  return fetch(options.url, { ...options, method: "PUT" });',
    "optLate": '  return fetch(options.url, { method: "PUT", ...options });',
    "optSame": "  return fetch(options.url, options);",
    "optNormal": '  return fetch(options.url, { ...options, method: (options.method || "GET").toUpperCase() });',
    "optPass": '  return fetch(options.url, { method: options.method ?? "GET" });',
    "optNew": '  return fetch(options.url, { method: "PUT", headers: options.headers });',
    "optDrop": "  return fetch(options.url, { headers: options.headers });",
    "optBody": '  return fetch(options.url, options.body ? { ...options, method: "POST" } : options);',
    "optProbe": '  await fetch(options.url, { ...options, method: "HEAD" });\n  return fetch(options.url, options);',
}

# `options` clients whose `method_property` is `verb`, so the rest of a pattern is read for that name.
VERB_CLIENTS = {
    "verbDrop": "  const { verb, ...rest } = options;\n  return fetch(rest.url, rest);",
    "verbKept": "  const { method, ...rest } = options;\n  return fetch(rest.url, { ...rest, method: rest.verb });",
}
# `call` clients written as what a call gives, so each is a whole module.
CACHED = "const cached = (f) => f;\nexport const {name} = cached(async (url, init) => fetch(url, {init}));\n"
MAKER = (
    "function createClient({params}) {{\n  return (url, init) => fetch(url, {init});\n}}\n"
    "export const {name} = createClient({args});\n"
)
MADE_CLIENTS = {
    name: template.replace("NAME", name)
    for name, template in {
        "madeCachedPass": CACHED.format(name="NAME", init="init"),
        "madeCachedPut": CACHED.format(name="NAME", init='{ ...init, method: "PUT" }'),
        "madeIifePass": "export const NAME = (() => (url, init) => fetch(url, { ...init, headers: {} }))();\n",
        "madeIifePut": 'export const NAME = (() => (url, init) => fetch(url, { ...init, method: "PUT" }))();\n',
        "madeDefaults": MAKER.format(
            name="NAME", params="defaults", init="{ ...defaults, ...init }", args='{ headers: { a: "1" } }'
        ),
        "madeDefaultsPut": MAKER.format(
            name="NAME", params="defaults", init="{ ...init, ...defaults }", args='{ method: "PUT" }'
        ),
        "madeOptions": MAKER.format(
            name="NAME",
            params="options",
            init="{ ...options.init, ...init }",
            args='{ init: { credentials: "include" } }',
        ),
        "madeOptionsPut": MAKER.format(
            name="NAME", params="options", init="{ ...init, ...options.init }", args='{ init: { method: "PUT" } }'
        ),
        # A thunk, as `useMemo` takes: the function it returns is the client.
        "madeThunkPass": (
            "const memo = (make) => make();\nexport const NAME = memo(() => (url, init) => fetch(url, init), []);\n"
        ),
        "madeThunkPut": (
            "const memo = (make) => make();\n"
            'export const NAME = memo(() => (url, init) => fetch(url, { ...init, method: "PUT" }), []);\n'
        ),
        # Two clients of one maker, each read with what it is made with.
        "madeTwice": MAKER.format(
            name="NAME", params="defaults = {}", init="{ ...defaults, ...init }", args='{ credentials: "include" }'
        )
        + 'export const forced = createClient({ method: "PUT" });\n',
        "madeUnset": MAKER.format(name="NAME", params="defaults", init="{ ...defaults, ...init }", args=""),
        "madeNamed": (
            "function createClient() {\n  async function request(url, init) {\n"
            '    return fetch(url, { ...init, method: "PUT" });\n'
            "  }\n  return request;\n}\nexport const NAME = createClient();\n"
        ),
    }.items()
}


def _wrapper(name: str, body: str, *, head: str = "", asynchronous: bool = False) -> str:
    return f"{head}export {'async ' if asynchronous else ''}function {name}(url, init) {{\n{body}\n}}\n"


# Wrappers as applications write them. Each gives every caller's method: one that states it, one that states none and
# one that passes a body.
TOKEN = 'const token = () => "t";\n'
AUTH_HEADERS = 'const authHeaders = async () => ({ a: "1" });\n'
WITH_AUTH = (
    "async function withAuth(o = {}) {\n  return { ...o, headers: { ...o.headers, ...(await authHeaders()) } };\n}\n"
)
_MUTATES = '  return fetch(url, { ...o, headers: { ...o.headers, a: "1" } });'
_PLAIN = "  return fetch(url, o);"
_SPELLED = {
    "ordMutating": f'  if (o.method && o.method !== "GET") {_MUTATES.strip()}\n{_PLAIN}',
    "ordMutatingConst": (
        f'  const mutating = o.method && o.method !== "GET";\n  if (mutating) {_MUTATES.strip()}\n{_PLAIN}'
    ),
    "ordMutatingEarly": f'  if (!o.method || o.method === "GET") {{\n  {_PLAIN}\n  }}\n{_MUTATES}',
    "ordForm": (
        '  return fetch(url, { ...o, headers: o.body instanceof FormData ? o.headers : { ...o.headers, a: "1" } });'
    ),
    "ordFormConst": (
        "  const isForm = o.body instanceof FormData;\n"
        '  return fetch(url, { ...o, headers: isForm ? o.headers : { ...o.headers, a: "1" } });'
    ),
    "ordFormEarly": f"  if (o.body instanceof FormData) return fetch(url, o);\n{_MUTATES}",
    "ordIsGet": f'  if (o.method === "GET") return fetch(url);\n{_PLAIN}',
    "ordIsGetConst": f'  const isGet = o.method === "GET";\n  if (isGet) return fetch(url);\n{_PLAIN}',
    "ordIsGetNot": '  const isGet = o.method === "GET";\n  if (!isGet) return fetch(url, o);\n  return fetch(url);',
}
ORDINARY = {
    **{name: _wrapper(name, f"  const o = init || {{}};\n{body}") for name, body in _SPELLED.items()},
    "ordBearer": _wrapper(
        "ordBearer",
        "  return fetch(url, { ...init, headers: { ...init?.headers, Authorization: `Bearer ${token()}` } });",
        head=TOKEN,
    ),
    "ordHeaders": _wrapper(
        "ordHeaders",
        (
            '  const headers = new Headers(init?.headers);\n  headers.set("x-a", "1");\n'
            "  return fetch(url, { ...init, headers });"
        ),
    ),
    "ordTimeout": _wrapper(
        "ordTimeout",
        "  const controller = new AbortController();\n  const timer = setTimeout(() => controller.abort(), 1);\n"
        "  return fetch(url, { ...init, signal: controller.signal }).finally(() => clearTimeout(timer));",
    ),
    "ordRetry": _wrapper(
        "ordRetry",
        "  const response = await fetch(url, init);\n"
        "  if (response?.status === 503) return ordRetry(url, init);\n  return response;",
        asynchronous=True,
    ),
    "ordRefresh": _wrapper(
        "ordRefresh",
        "  const response = await fetch(url, init);\n  if (response?.status !== 401) return response;\n"
        "  const headers = { ...init?.headers, a: await token() };\n  return fetch(url, { ...init, headers });",
        head=TOKEN,
        asynchronous=True,
    ),
    "ordRest": _wrapper(
        "ordRest",
        '  const { method = "GET", body, ...rest } = init || {};\n  return fetch(url, { method, body, ...rest });',
    ),
    "ordRestHeaders": _wrapper(
        "ordRestHeaders",
        "  const { skipAuth, ...rest } = init || {};\n"
        '  if (!skipAuth) rest.headers = { ...rest.headers, a: "1" };\n  return fetch(url, rest);',
    ),
    "ordDefaults": _wrapper(
        "ordDefaults",
        "  return fetch(url, { ...DEFAULTS, ...init, headers: { ...DEFAULTS.headers, ...init?.headers } });",
        head='const DEFAULTS = { credentials: "include", headers: { a: "1" } };\n',
    ),
    "ordAssign": _wrapper("ordAssign", '  return fetch(url, Object.assign({}, { credentials: "include" }, init));'),
    "ordAssignOnto": _wrapper(
        "ordAssignOnto", "  const options = Object.assign({ headers: {} }, init);\n  return fetch(url, options);"
    ),
    "ordFormData": _wrapper(
        "ordFormData",
        "  if (init?.body instanceof FormData) return fetch(url, init);\n"
        '  return fetch(url, { ...init, headers: { "content-type": "application/json", ...init?.headers } });',
    ),
    "ordContentType": _wrapper(
        "ordContentType",
        "  const headers = { ...init?.headers };\n"
        '  if (init?.body) headers["content-type"] = "application/json";\n  return fetch(url, { ...init, headers });',
    ),
    "ordStringify": _wrapper(
        "ordStringify",
        "  const body = init?.body && JSON.stringify(init.body);\n  return fetch(url, { ...init, body });",
    ),
    "ordSpreadFlag": _wrapper(
        "ordSpreadFlag",
        '  return fetch(url, { ...init, ...(token() && { credentials: "include" }) });',
        head=TOKEN,
    ),
    "ordSpreadHeaders": _wrapper(
        "ordSpreadHeaders", "  return fetch(url, { ...init, ...(init?.headers ? { headers: init.headers } : {}) });"
    ),
    "ordOwnMethod": _wrapper(
        "ordOwnMethod", "  return fetch(url, { ...init, ...(init?.method && { method: init.method }) });"
    ),
    "ordByBody": _wrapper(
        "ordByBody",
        '  const method = init?.method ?? (init?.body ? "POST" : "GET");\n  return fetch(url, { ...init, method });',
    ),
    "ordUpper": _wrapper(
        "ordUpper",
        '  const method = init?.method?.toUpperCase() ?? "GET";\n  return fetch(url, { ...init, method });',
    ),
    "ordAsyncHeaders": _wrapper(
        "ordAsyncHeaders",
        "  const headers = await authHeaders();\n"
        "  return fetch(url, { ...init, headers: { ...headers, ...init?.headers } });",
        head=AUTH_HEADERS,
        asynchronous=True,
    ),
    "ordAsyncInit": _wrapper(
        "ordAsyncInit",
        "  return fetch(url, await withAuth(init));",
        head=AUTH_HEADERS + WITH_AUTH,
        asynchronous=True,
    ),
    "ordLoopDelete": _wrapper(
        "ordLoopDelete",
        '  const options = { ...init };\n  for (const key of ["timeout", "retries"]) delete options[key];\n'
        "  return fetch(url, options);",
    ),
    "ordKy": _wrapper("ordKy", "  return ky(url, init);", head='import ky from "ky";\n'),
    "ordKyHeaders": _wrapper(
        "ordKyHeaders",
        '  return ky(url, { ...init, headers: { ...init?.headers, a: "1" } });',
        head='import ky from "ky";\n',
    ),
    "ordAxios": _wrapper("ordAxios", "  return axios(url, init);", head='import axios from "axios";\n'),
    "ordAxiosConfig": _wrapper(
        "ordAxiosConfig", "  return axios({ url, ...init });", head='import axios from "axios";\n'
    ),
    "ordAxiosRequest": _wrapper(
        "ordAxiosRequest", "  return axios.request({ url, ...init });", head='import axios from "axios";\n'
    ),
    "ordAsyncBuilt": _wrapper(
        "ordAsyncBuilt",
        "  const request = await withAuth(init);\n  return fetch(url, request);",
        head=AUTH_HEADERS + WITH_AUTH,
        asynchronous=True,
    ),
    "ordOptions": (
        "export function ordOptions(url, options = {}) {\n"
        "  const { headers = {}, timeout = 1, ...rest } = options;\n"
        "  const config = { ...rest, headers: { ...headers } };\n"
        '  if (timeout) config.headers["x-timeout"] = timeout;\n  return fetch(url, config);\n}\n'
    ),
    "ordGlobal": _wrapper("ordGlobal", "  return globalThis.fetch(url, init);"),
    "ordHeld": _wrapper("ordHeld", "  const send = fetch;\n  return send(url, init);"),
    "ordAxiosKey": _wrapper(
        "ordAxiosKey",
        '  return axios[(init?.method ?? "get").toLowerCase()](url, init);',
        head='import axios from "axios";\n',
    ),
    "ordAxiosKeyRest": _wrapper(
        "ordAxiosKeyRest",
        '  const { method = "get", ...rest } = init || {};\n  return axios[method.toLowerCase()](url, rest);',
        head='import axios from "axios";\n',
    ),
    "ordCached": "const cached = (f) => f;\nexport const ordCached = cached(async (url, init) => fetch(url, init));\n",
    "ordMaker": (
        "function createClient(defaults = {}) {\n"
        "  return (url, init) =>\n"
        "    fetch(url, { ...defaults, ...init, headers: { ...defaults.headers, ...init?.headers } });\n}\n"
        'export const ordMaker = createClient({ headers: { a: "1" } });\n'
    ),
}
# The packages the wrappers import, as far as a method goes.
PACKAGES = {
    "ky": "export default (url, options) => fetch(url, options);\n",
    "axios": (
        'const axios = (first, config) => (typeof first === "string" ? fetch(first, config) : '
        "fetch(first.url, first));\n"
        "axios.request = axios;\naxios.create = () => axios;\n"
        'for (const verb of ["get", "post", "put", "patch", "delete", "head", "options"]) {\n'
        "  axios[verb] = (url, config) => fetch(url, { ...config, method: verb.toUpperCase() });\n}\n"
        "axios.defaults = { headers: { common: {} } };\naxios.interceptors = { request: { use() {} } };\n"
        "export default axios;\n"
    ),
}
LIBRARY = {
    # As a repository declares what it imports from a package: that is how the analysis knows one.
    "package.json": '{ "dependencies": { "axios": "1", "ky": "1" } }\n',
    "lib/request-json.js": ALIAS_REQUEST_JSON + "export default requestJson;\n",
    "lib/api-client.ts": API_CLIENT,
    "lib/http.js": (
        "export const http = { get: (url) => fetch(url), request: (o) => fetch(o.url, { method: o.method }) };\n"
    ),
    # Instances whose second argument is their own: each posts whatever it is told.
    "lib/own-post.js": (
        "export const ownPost = {\n  get: (url) => fetch(url),\n"
        '  request: (url, data) => fetch(url, { method: "POST", body: data }),\n};\n'
    ),
    "lib/own-call.js": (
        'export function ownCall(url, data) {\n  return fetch(url, { method: "POST", body: data });\n}\n'
    ),
    "lib/own-class.js": (
        "class OwnClass {\n  request(url, init) {\n"
        '    return fetch(url, { ...init, method: "POST" });\n  }\n}\nexport const ownClass = new OwnClass();\n'
    ),
    # Instances whose members are given after they are made.
    "lib/filled-object.js": (
        "export const filledObject = {};\nfilledObject.get = (url) => fetch(url);\n"
        'filledObject.post = (url, body) => fetch(url, { method: "POST", body });\n'
    ),
    "lib/filled-function.js": "export function filledFunction() {}\nfilledFunction.get = (url) => fetch(url);\n",
    "lib/filled-loop.js": (
        'export const filledLoop = {};\n["get", "delete"].forEach((verb) => {\n'
        "  filledLoop[verb] = (url) => fetch(url, { method: verb.toUpperCase() });\n});\n"
    ),
    "lib/patched-http.js": "export const patched = { get: (url) => fetch(url) };\n",
    "lib/download.js": "export function download(options) {\n  const { url } = options;\n  return fetch(url);\n}\n",
    "lib/send.js": "export function send(options) {\n  return fetch(options.url, { method: options.method });\n}\n",
    "lib/putter.js": "export class Putter {\n  send(url, init) {\n"
    '    return fetch(url, { ...init, method: "PUT" });\n  }\n}\n',
    "lib/picked.js": (
        'const presets = { save: {} };\nexport const kept = presets[["sa", "ve"].join("")];\n'
        "export const read = presets.save;\n"
    ),
    "lib/putting.js": 'export const putting = { request: (o) => fetch(o.url, { ...o, method: "PUT" }) };\n',
    "lib/marking.js": "export const marking = {\n  request(o) {\n"
    '    o.method = "PUT";\n    return fetch(o.url, o);\n  },\n};\n',
    **{
        f"lib/{name}.js": CLIENT_HEADS.get(name, "")
        + f"export {'async ' if name in ASYNC_CLIENTS else ''}function {name}"
        + f"({CLIENT_PARAMS.get(name, 'url, init')}) {{\n{body}\n}}\n"
        for name, body in CHANGING_CLIENTS.items()
    },
    **{
        f"lib/{name}.js": f"export {'async ' if name == 'optProbe' else ''}function {name}(options) {{\n{body}\n}}\n"
        for name, body in (OPTION_CLIENTS | VERB_CLIENTS).items()
    },
    **{f"lib/{name}.js": module for name, module in (MADE_CLIENTS | ORDINARY).items()},
    **{f"node_modules/{name}/index.js": module for name, module in PACKAGES.items()},
    **{f"node_modules/{name}/package.json": '{ "type": "module", "main": "index.js" }\n' for name in PACKAGES},
    "lib/ordClass.js": (
        "export class OrdClient {\n  headers = {};\n  request(url, init) {\n"
        "    return fetch(url, { ...init, headers: { ...init?.headers, ...this.headers } });\n  }\n}\n"
    ),
    "lib/ordInstance.js": 'import axios from "axios";\nexport const ordInstance = axios.create({});\n',
}
CLIENTS = (
    *ALIAS_CLIENTS,
    API_CLIENT_SPEC,
    ClientSpec(kind="instance", module="frontend/lib/http.js", export="http", base_path=""),
    ClientSpec(kind="instance", module="frontend/lib/patched-http.js", export="patched", base_path=""),
    ClientSpec(kind="options", module="frontend/lib/download.js", export="download", options_arg=0, url_property="url"),
    ClientSpec(
        kind="options",
        module="frontend/lib/send.js",
        export="send",
        options_arg=0,
        url_property="url",
        method_property="method",
    ),
    *(
        ClientSpec(
            kind="call",
            module=f"frontend/lib/{name}.js",
            export=name,
            url_arg=0,
            init_arg=1,
            default_method=DECLARED_DEFAULTS.get(name, "GET"),
        )
        for name in (*CHANGING_CLIENTS, *MADE_CLIENTS, *ORDINARY)
    ),
    ClientSpec(
        kind="method", module="frontend/lib/ordClass.js", export="OrdClient", member="request", url_arg=0, init_arg=1
    ),
    ClientSpec(kind="instance", module="frontend/lib/ordInstance.js", export="ordInstance", base_path=""),
    *(ClientSpec(kind="instance", package=name, export="default", base_path="") for name in PACKAGES),
    *(
        ClientSpec(
            kind="options",
            module=f"frontend/lib/{name}.js",
            export=name,
            options_arg=0,
            url_property="url",
            method_property="method",
        )
        for name in OPTION_CLIENTS
    ),
    *(
        ClientSpec(
            kind="options",
            module=f"frontend/lib/{name}.js",
            export=name,
            options_arg=0,
            url_property="url",
            method_property="verb",
        )
        for name in VERB_CLIENTS
    ),
    ClientSpec(kind="method", module="frontend/lib/putter.js", export="Putter", member="send", url_arg=0, init_arg=1),
    ClientSpec(kind="instance", module="frontend/lib/putting.js", export="putting", base_path=""),
    *(
        ClientSpec(kind="instance", module=f"frontend/lib/{file}.js", export=export, base_path="")
        for file, export in (
            ("own-post", "ownPost"),
            ("own-call", "ownCall"),
            ("own-class", "ownClass"),
            ("filled-object", "filledObject"),
            ("filled-function", "filledFunction"),
            ("filled-loop", "filledLoop"),
        )
    ),
    ClientSpec(kind="instance", module="frontend/lib/marking.js", export="marking", base_path=""),
)


@dataclass(frozen=True)
class Case:
    """``requests``: whether the runtime makes one; ``kept``: its rows must stay exactly the requests."""

    name: str
    files: dict[str, str]
    kept: bool = False
    requests: bool = True
    aside: frozenset[str] = frozenset()


def esm(body: str) -> str:
    # Without module syntax TypeScript reads a file as a global script, whose names collide across cases.
    return "export {};\n" + body + "\n"


def use(name: str, body: str, *, requests: bool = True, ts: bool = False, others: dict[str, str] | None = None) -> Case:
    """An ES module case; ``others``: its other modules by file name."""
    files = {"use.ts" if ts else "use.js": esm(body)}
    files.update({file: esm(text) for file, text in (others or {}).items()})
    return Case(name, files, requests=requests)


@dataclass(frozen=True)
class Target:
    """An object one client call reads. ``holder``: the path from the object to the one that holds ``member``,
    which a write gives ``value``; ``replacement``: the statement that puts another object in that one's place;
    ``reads``: each way the call reads it, the first being the usual one.
    """

    literal: str
    holder: str
    member: str
    value: str
    replacement: str
    imports: str
    reads: dict[str, str]
    let: bool = True


SEND = 'import { send } from "../../lib/send.js";\n'
HTTP = 'import { http } from "../../lib/http.js";\n'
PATCHED = 'import { patched } from "../../lib/patched-http.js";\n'
TARGETS = {
    "method": Target(
        '{ method: "PUT" }',
        "",
        "method",
        '"POST"',
        'O = { method: "POST" };',
        "",
        {
            "whole": '/*call*/fetch("/api/x", O);',
            "member": '/*call*/fetch("/api/x", { method: O.method });',
            "destructured": 'const { method } = O;\n/*call*/fetch("/api/x", { method });',
            "spread": '/*call*/fetch("/api/x", { ...O });',
        },
    ),
    "endpoints": Target(
        '{ a: "/api/a" }',
        "",
        "a",
        '"/api/b"',
        'O = { a: "/api/b" };',
        "",
        {
            "member": "/*call*/fetch(O.a);",
            "template": "/*call*/fetch(`${O.a}/x`);",
            "destructured": "const { a } = O;\n/*call*/fetch(a);",
            "spread": "const copy = { ...O };\n/*call*/fetch(copy.a);",
        },
    ),
    "nested": Target(
        '{ v1: { a: "/api/a" } }',
        ".v1",
        "a",
        '"/api/b"',
        'O.v1 = { a: "/api/b" };',
        "",
        {
            "member": "/*call*/fetch(O.v1.a);",
            "template": "/*call*/fetch(`${O.v1.a}/x`);",
            "destructured": "const { a } = O.v1;\n/*call*/fetch(a);",
        },
        let=False,
    ),
    "options": Target(
        '{ url: "/api/a", method: "POST" }',
        "",
        "url",
        '"/api/b"',
        'O = { url: "/api/b", method: "POST" };',
        SEND,
        {"whole": "/*call*/send(O);", "spread": "/*call*/send({ ...O });"},
    ),
    "request": Target(
        '{ url: "/api/a", method: "POST" }',
        "",
        "url",
        '"/api/b"',
        'O = { url: "/api/b", method: "POST" };',
        HTTP,
        {"whole": "/*call*/http.request(O);", "spread": "/*call*/http.request({ ...O });"},
    ),
    "builder": Target(
        '{ base: "/api" }',
        "",
        "base",
        '"/v2"',
        'O = { base: "/v2" };',
        "",
        {
            "template": 'const u = (id) => `${O.base}/items/${id}`;\n/*call*/fetch(u("1"));',
            "member": '/*call*/fetch(O.base + "/items");',
            "destructured": "const { base } = O;\n/*call*/fetch(`${base}/items`);",
        },
    ),
}

# Each writes the member of `T`; `replaced-parent` puts another object where the member's holder was.
WRITES = {
    "assign": "T.M = V;",
    "bracket": 'T["M"] = V;',
    "constant-key": 'const key = "M";\nT[key] = V;',
    "unknown-key": 'const key = ["M"].join("");\nT[key] = V;',
    "delete": "delete T.M;",
    "assign-call": "Object.assign(T, { M: V });",
    "assign-bracket": 'Object["assign"](T, { M: V });',
    "define": 'Object.defineProperty(T, "M", { value: V });',
    "reflect-set": 'Reflect.set(T, "M", V);',
    "destructure": "[T.M] = [V];",
    "loop": "for (T.M of [V]);",
    "replaced-parent": None,
}
# How the write reaches the object that holds the member, `H`, in the file that declares it.
LOCAL_PATHS = {
    "same": "{write:H}",
    "const-alias": "const P = H;\n{write:P}",
    "let-alias": "let P = H;\n{write:P}",
    "function": "function patch(p) {\n{write:p}\n}\npatch(H);",
    "method": "const tools = {\n  fix(p) {\n{write:p}\n  },\n};\ntools.fix(H);",
    "box": "const box = { held: H };\n{write:box.held}",
    "this": "H.set();",
}
# The same from `patch.js`: how it imports the object, the name it then writes it by, and how `use.js` imports it.
IMPORTED_PATHS = {
    "import": ('import { O } from "./cfg.js";', "O", 'import { O } from "./cfg.js";'),
    "namespace": ('import * as ns from "./cfg.js";', "ns.O", 'import { O } from "./cfg.js";'),
    "default-export": ('import C from "./cfg.js";', "C", 'import O from "./cfg.js";'),
}


def _statement(target: Target, write: str, on: str) -> str:
    template = WRITES[write]
    if template is None:
        return target.replacement
    return template.replace("T", on).replace("M", target.member).replace("V", target.value)


def _written(target_name: str, write: str, path: str, read: str) -> Case:
    target = TARGETS[target_name]
    name = f"{target_name} {write} {path} {read}"
    holder = "O" + target.holder
    call = target.reads[read]
    literal = target.literal
    if path == "this":
        member = f"{target.member}: "
        start = literal.index(member)
        end = literal.index("}", start)
        setter = f", set() {{ this.{target.member} = {target.value}; }} "
        literal = literal[:end].rstrip() + setter + literal[end:]
    if path in IMPORTED_PATHS:
        patch_import, written, use_import = IMPORTED_PATHS[path]
        declared = (
            f"const O = {literal};\nexport default O;" if path == "default-export" else f"export const O = {literal};"
        )
        return Case(
            name,
            {
                "cfg.js": esm(declared),
                "patch.js": esm(f"{patch_import}\n{_statement(target, write, written + target.holder)}"),
                "use.js": esm(f'{target.imports}import "./patch.js";\n{use_import}\n{call}'),
            },
        )
    keyword = "let" if write == "replaced-parent" and target.let else "const"
    step = LOCAL_PATHS[path].replace("H", holder)
    step = re.sub(r"\{write:([^}]+)\}", lambda m: _statement(target, write, m[1]), step)
    return use(name, f"{target.imports}{keyword} O = {literal};\n{step}\n{call}")


def _table() -> list[Case]:
    first = {name: next(iter(target.reads)) for name, target in TARGETS.items()}
    keys = [
        *((t, w, "same", first[t]) for t, w in product(TARGETS, WRITES)),
        *((t, "assign", p, first[t]) for t, p in product(TARGETS, [*LOCAL_PATHS, *IMPORTED_PATHS])),
        *((t, "assign", "same", r) for t, target in TARGETS.items() for r in target.reads),
    ]
    return [_written(*key) for key in dict.fromkeys(keys)]


CONFIGURE = 'export const config = { base: "/api" };\nexport const configure = (o) => {\n  config.base = o.base;\n};'

# Written values the table does not spell.
OTHER_WRITES = [
    use(
        "written spread-of-written",
        'const base = { method: "PUT" };\nbase.method = "POST";\nconst o = { ...base };\n/*call*/fetch("/api/x", o);',
    ),
    use(
        "written value-read-into-another-object",
        'const E = { a: "/api/a" };\nE.a = "/api/b";\nconst o = { url: E.a };\n/*call*/fetch(o.url);',
    ),
    use(
        "written returned-by-the-writing-function",
        'const o = { method: "PUT" };\nfunction asPost(x) {\n  x.method = "POST";\n  return x;\n}\n'
        '/*call*/fetch("/api/x", asPost(o));',
    ),
    use(
        "written param-object",
        'const u = (o) => {\n  o.p = "/api/b";\n  return o.p;\n};\n/*call*/fetch(u({ p: "/api/a" }));',
    ),
    use(
        "written param-default-object",
        'function go(o = { url: "/api/a" }) {\n  o.url = "/api/b";\n  /*call*/return fetch(o.url);\n}\ngo();',
    ),
    use(
        "written exported-let-set-by-its-module",
        'import { BASE, setBase } from "./cfg.js";\nsetBase("/v2");\n/*call*/fetch(`${BASE}/x`);',
        others={"cfg.js": 'export let BASE = "/api";\nexport const setBase = (b) => {\n  BASE = b;\n};'},
    ),
    use(
        "written setter-called",
        (
            'import { config, configure } from "./cfg.js";\nconfigure({ base: "/v2" });\n'
            "/*call*/fetch(`${config.base}/users`);"
        ),
        others={"cfg.js": CONFIGURE},
    ),
    # Nothing calls the setter, so a diagnostic here is as good as the row.
    use(
        "written setter-never-called",
        'import { config } from "./cfg.js";\n/*call*/fetch(`${config.base}/users`);',
        others={"cfg.js": CONFIGURE},
    ),
    use(
        "function-member replaced-object",
        'let P = { u: () => "/api/a" };\nP = { u: () => "/api/b" };\n/*call*/fetch(P.u());',
    ),
    use(
        "function-member written",
        'const P = { u: () => "/api/a" };\nP.u = () => "/api/b";\n/*call*/fetch(P.u());',
    ),
    use(
        "function-member written-over-a-method",
        'const P = { u() { return "/api/a"; } };\nP.u = () => "/api/b";\n/*call*/fetch(P.u());',
    ),
    # A client of their own, since a write counts for every case that calls it. The member is put back after the call,
    # since both cases run against it.
    use(
        "instance-member written-here",
        (
            f'{PATCHED}const get = patched.get;\npatched.get = () => {{}};\n/*call*/patched.get("/api/x");\n'
            "patched.get = get;"
        ),
        requests=False,
    ),
    use(
        "instance-member written-by-another-file",
        f'{PATCHED}const get = patched.get;\nawait import("./patch.js");\n/*call*/patched.get("/api/x");\n'
        "patched.get = get;",
        requests=False,
        others={"patch.js": f"{PATCHED}patched.get = () => {{}};"},
    ),
]

PARAMS = [
    use("param reassigned", 'function u(p) {\n  p = "/api/b";\n  return p;\n}\n/*call*/fetch(u("/api/a"));'),
    use("param prefixed", 'const u = (p) => {\n  p = "/v2" + p;\n  return p;\n};\n/*call*/fetch(u("/api/a"));'),
    use(
        "param prefixed-in-template",
        'const u = (p) => {\n  p = "/v2" + p;\n  return `${p}/x`;\n};\n/*call*/fetch(u("/api/a"));',
    ),
    use("param appended", 'const u = (p) => {\n  p += "/x";\n  return p;\n};\n/*call*/fetch(u("/api/a"));'),
    use(
        "param destructured-into",
        'const u = (p) => {\n  [p] = ["/api/b"];\n  return p;\n};\n/*call*/fetch(u("/api/a"));',
    ),
    use(
        "param conditionally-prefixed",
        'const u = (p) => {\n  if (globalThis.nothing === undefined) p = "/v2" + p;\n  return p;\n};\n'
        '/*call*/fetch(u("/api/a"));',
    ),
    use(
        "param prefix-test-taken",
        'const u = (p) => {\n  if (p.startsWith("/api")) p = "/v2" + p;\n  return p;\n};\n/*call*/fetch(u("/api/a"));',
    ),
    use(
        "param slash-added",
        (
            'const u = (p) => {\n  if (!p.startsWith("/")) p = "/" + p;\n  return `/api${p}`;\n};\n'
            '/*call*/fetch(u("items"));'
        ),
    ),
    use("param declared-again", 'function u(p) {\n  var p = "/api/b";\n  return p;\n}\n/*call*/fetch(u("/api/a"));'),
    use(
        "param assigned-by-a-closure",
        'const u = (p) => {\n  const set = () => {\n    p = "/api/b";\n  };\n  set();\n  return p;\n};\n'
        '/*call*/fetch(u("/api/a"));',
    ),
    use(
        "param destructured-reassigned",
        'const u = ({ p }) => {\n  p = "/v2" + p;\n  return p;\n};\n/*call*/fetch(u({ p: "/api/a" }));',
    ),
    use(
        "param object-reassigned",
        'const u = (o) => {\n  o = { p: "/api/b" };\n  return o.p;\n};\n/*call*/fetch(u({ p: "/api/a" }));',
    ),
    use(
        "param object-reassigned-then-destructured",
        'const u = (o) => {\n  o = { p: "/api/b" };\n  const { p } = o;\n  return p;\n};\n'
        '/*call*/fetch(u({ p: "/api/a" }));',
    ),
    use(
        "param fallback-for-an-empty-argument",
        'const u = (p) => {\n  p = p || "items";\n  return `/api/${p}`;\n};\n/*call*/fetch(u(""));',
    ),
    use(
        "param ternary-prefixed",
        'const u = (p) => {\n  p = p.startsWith("/api") ? "/v2" + p : p;\n  return p;\n};\n/*call*/fetch(u("/api/a"));',
    ),
    use(
        "param ternary-slash-added",
        (
            'const u = (p) => {\n  p = p.startsWith("/") ? p : "/" + p;\n  return `/api${p}`;\n};\n'
            '/*call*/fetch(u("items"));'
        ),
    ),
    use(
        "param prefixed-by-a-hook",
        'const useThing = (p) => {\n  if (!p.startsWith("/")) p = "/" + p;\n  /*call*/fetch(`/api${p}`);\n};\n'
        'useThing("items");',
    ),
]

# `(f ? A : Z).url`: the object is one of several, and the checker types only one of them.
OBJECTS = (
    'const A = { url: "/api/a", v1: { url: "/api/v1/a" } };\nconst Z = { url: "/api/z", v1: { url: "/api/v1/z" } };\n'
)
CHOSEN = [
    replace(use(f"chosen {name}", OBJECTS + body), kept=True)
    for name, body in {
        "ternary": "const go = (f) => /*call*/fetch((f ? A : Z).url);\ngo(true);\ngo(false);",
        "ternary-element": 'const go = (f) => /*call*/fetch((f ? A : Z)["url"]);\ngo(true);\ngo(false);',
        "ternary-nested": "const go = (f) => /*call*/fetch((f ? A : Z).v1.url);\ngo(true);\ngo(false);",
        "ternary-of-members": "const go = (f) => /*call*/fetch((f ? A.v1 : Z.v1).url);\ngo(true);\ngo(false);",
        "const-holding-a-ternary": (
            "const go = (f) => {\n  const C = f ? A : Z;\n  /*call*/fetch(C.url);\n};\ngo(true);\ngo(false);"
        ),
        "or": "const go = (flag) => /*call*/fetch(((flag && A) || Z).url);\ngo(true);\ngo(false);",
        "or-nothing": "const go = (flag) => /*call*/fetch((flag ? A : null).url);\ngo(true);",
        "member-holding-a-ternary": (
            "const go = (f) => {\n  const H = { v1: f ? A : Z };\n  /*call*/fetch(H.v1.url);\n};\ngo(true);\ngo(false);"
        ),
        "member-holding-a-ternary-deep": (
            "const go = (f) => {\n  const H = { a: { b: f ? A : Z } };\n  /*call*/fetch(H.a.b.v1.url);\n};\n"
            "go(true);\ngo(false);"
        ),
        "let-holding-a-ternary": (
            "const go = (f) => {\n  let C = f ? A : Z;\n  /*call*/fetch(C.url);\n};\ngo(true);\ngo(false);"
        ),
        "let-assigned-a-ternary": (
            "const go = (f) => {\n  let C;\n  C = f ? A : Z;\n  /*call*/fetch(C.url);\n};\ngo(true);\ngo(false);"
        ),
        "function-member": (
            'const B = { u: () => "/api/b" };\nconst C = { u: () => "/api/c" };\n'
            "const go = (f) => /*call*/fetch((f ? B : C).u());\ngo(true);\ngo(false);"
        ),
    }.items()
] + [
    # A choice with no object literal in it keeps the member the checker types.
    replace(
        use(
            "chosen instance-or-new",
            'class Service {\n  url() {\n    return "/api/s";\n  }\n}\nconst go = (given?: Service) => {\n'
            "  const service = given ?? new Service();\n  /*call*/fetch(service.url());\n};\ngo();",
            ts=True,
        ),
        kept=True,
    ),
    use(
        "chosen method-shorthand",
        'const A = { url() {\n  return "/api/a";\n} };\nconst Z = { url() {\n  return "/api/z";\n} };\n'
        "const go = (f) => /*call*/fetch((f ? A : Z).url());\ngo(false);",
    ),
    use("chosen or-a-parameter", OBJECTS + "const go = (o) => /*call*/fetch((o || Z).url);\ngo(A);\ngo(undefined);"),
    use(
        "chosen written-branch",
        OBJECTS + 'Z.url = "/api/y";\nconst go = (f) => /*call*/fetch((f ? A : Z).url);\ngo(true);\ngo(false);',
    ),
    use(
        "chosen member-written",
        OBJECTS
        + "const go = (f) => {\n  const H = { v1: f ? A : Z };\n  H.v1 = Z;\n  /*call*/fetch(H.v1.url);\n};\ngo(true);",
    ),
    use(
        "chosen written-through-a-member",
        OBJECTS + 'const go = (f) => {\n  const H = { v1: f ? A : Z };\n  H.v1.url = "/api/y";\n'
        "  /*call*/fetch(H.v1.url);\n};\ngo(true);\ngo(false);",
    ),
    use(
        "chosen function-or-another-value",
        (
            'const B = { u: () => "/api/b" };\nconst go = (f) => /*call*/fetch((f ? B : { u: String }).u());\n'
            "go(true);\ngo(false);"
        ),
    ),
]


def global_scripts(name: str, files: dict[str, str], runs: tuple[str, ...], *, kept: bool = False) -> Case:
    """Global scripts, ``runs`` of them in the order a page would load them. Their names are one scope over the whole
    repository, so each case declares its own.
    """
    loader = (
        'const vm = require("node:vm");\nconst { readFileSync } = require("node:fs");\n'
        f"for (const file of {json.dumps(runs)}) vm.runInThisContext(readFileSync(`${{__dirname}}/${{file}}`, "
        '"utf8"));\n'
        "module.exports = {};\n"
    )
    return Case(f"scripts {name}", {**files, "use.js": loader}, kept=kept)


def _pair(number: int, first: str, second: str, read: str) -> dict[str, str]:
    """``a.js`` and ``b.js``, each with one declaration of ``S<number>``; ``b.js`` reads it."""
    files = {"a.js": f"{first}\n", "b.js": f"{second}\n/*call*/{read};\n"}
    return {name: text.replace("$", f"S{number}") for name, text in files.items()}


SCRIPTS = [
    global_scripts(
        "one-declaration",
        {"a.js": 'const S1 = "/api/a";\n', "b.js": "/*call*/fetch(S1);\n"},
        ("a.js", "b.js"),
        kept=True,
    ),
    global_scripts(
        "same-value", _pair(2, 'const $ = "/api/a";', 'const $ = "/api/a";', "fetch($)"), ("b.js",), kept=True
    ),
    # A script whose `const` another has declared does not run at all, so one that runs reads its own.
    global_scripts(
        "own-const", _pair(3, 'const $ = "/api/a";', 'const $ = "/api/b";', "fetch($)"), ("b.js",), kept=True
    ),
    global_scripts(
        "own-const-read-first",
        {"a.js": 'const S4 = "/api/a";\n/*call*/fetch(S4);\n', "z.js": 'const S4 = "/api/z";\n'},
        ("a.js",),
        kept=True,
    ),
    global_scripts(
        "own-object",
        _pair(5, 'const $ = { a: "/api/a" };', 'const $ = { a: "/api/b" };', "fetch($.a)"),
        ("b.js",),
        kept=True,
    ),
    global_scripts(
        "own-object-of-a-first-script",
        {"a.js": 'const S6 = { a: "/api/a" };\n/*call*/fetch(S6.a);\n', "z.js": 'const S6 = { a: "/api/z" };\n'},
        ("a.js",),
        kept=True,
    ),
    global_scripts(
        "own-builder-object",
        _pair(7, 'const $ = { u: () => "/api/a" };', 'const $ = { u: () => "/api/b" };', "fetch($.u())"),
        ("b.js",),
        kept=True,
    ),
    global_scripts(
        "own-init",
        _pair(8, 'const $ = { method: "PUT" };', 'const $ = { method: "POST" };', 'fetch("/api/x", $)'),
        ("b.js",),
        kept=True,
    ),
    global_scripts(
        "own-written",
        _pair(9, 'const $ = { a: "/api/a" };', 'const $ = { a: "/api/b" };\n$.a = "/api/c";', "fetch($.a)"),
        ("b.js",),
    ),
    global_scripts("const-after-var", _pair(10, 'const $ = "/api/a";', 'var $ = "/api/b";', "fetch($)"), ("b.js",)),
    global_scripts(
        "var-after-const", _pair(11, 'var $ = "/api/a";', 'const $ = "/api/b";', "fetch($)"), ("b.js",), kept=True
    ),
    global_scripts(
        "functions-that-differ",
        _pair(12, 'function $() {\n  return "/api/a";\n}', 'function $() {\n  return "/api/b";\n}', "fetch($())"),
        ("b.js",),
    ),
    global_scripts(
        "no-declaration-of-its-own",
        {"a.js": 'const S13 = "/api/a";\n', "b.js": "/*call*/fetch(S13);\n", "c.js": 'const S13 = "/api/c";\n'},
        ("c.js", "b.js"),
    ),
    global_scripts(
        "own-destructured",
        _pair(14, 'const { $ } = { $: "/api/a" };', 'const { $ } = { $: "/api/b" };', "fetch($)"),
        ("b.js",),
        kept=True,
    ),
    global_scripts(
        "destructured-without-its-own",
        {
            "a.js": 'const { S15 } = { S15: "/api/a" };\n',
            "b.js": "/*call*/fetch(S15);\n",
            "c.js": 'const { S15 } = { S15: "/api/c" };\n',
        },
        ("c.js", "b.js"),
    ),
    global_scripts(
        "destructured-var",
        _pair(16, 'var { $ } = { $: "/api/a" };', 'var { $ } = { $: "/api/b" };', "fetch($)"),
        ("b.js",),
    ),
    global_scripts(
        "own-const-written-alike",
        {
            "a.js": 'const P17 = "/api/a";\nconst S17 = P17;\n',
            "z.js": 'const P17 = "/api/z";\nconst S17 = P17;\n/*call*/fetch(S17);\n',
        },
        ("z.js",),
        kept=True,
    ),
    global_scripts(
        "methods-written-alike",
        _pair(
            19,
            'const $ = { u() {\n  return "/api/a";\n} };',
            'const $ = { u() {\n  return "/api/a";\n} };',
            "fetch($.u())",
        ),
        ("b.js",),
        kept=True,
    ),
    global_scripts(
        "reassigned-by-another-script",
        {
            "a.js": 'const A18 = { url: "/api/a" };\nvar S18 = A18;\n',
            "b.js": 'S18 = { url: "/api/b" };\n/*call*/fetch(S18.url);\n',
        },
        ("a.js", "b.js"),
    ),
]

# Callers that give no init, of the clients that take one as optional.
NO_INIT = (
    "putAssign",
    "putForced",
    "putLate",
    "putChain",
    "putFresh",
    "putDefault",
    "putDeclaredCopy",
    "putObjCopy",
    "putObjUnder",
    "putRest",
    "putDrop",
    "putBack",
    "putOr",
    "putGiven",
    "putParam",
    "putReplaced",
    "putNormal",
    "putShort",
    "putHelper",
    "putHelperCopy",
    "putIfBody",
    "putSkip",
    "putParamRest",
    "putPing",
    "putPong",
    *(name for name in BUILT_CLIENTS if name != "putArgsHanded"),
    *SPREAD_CLIENTS,
)
CLIENT_CALLERS = {"headers": "{ headers: {} }", "method": '{ method: "DELETE" }'}
REWRITTEN_CALLERS = CLIENT_CALLERS | {"none": None, "get": '{ method: "get" }', "patch": '{ method: "PATCH" }'}
# The calls whose row must stay exact: the client passes what the caller gives.
UNCHANGED = {
    *product(
        (
            "putDefault",
            "putHeaders",
            "putFill",
            "putFresh",
            "putNested",
            "putUrl",
            "putNormal",
            "putShort",
            "putHelper",
        ),
        ("headers", "method"),
    ),
    *product(("putHelperCopy", "putBack", "putKeptLet"), ("headers", "method")),
    *product(("putSkip", "putParamRest"), ("headers", "method", "none")),
    *product(("passDropListed", "passDropOwn", "passDropReflect"), ("headers", "none")),
    *product(("putDefault", "putFresh", "putNormal", "putShort", "putHelper", "putHelperCopy", "putBack"), ("none",)),
    ("putDeclared", "headers"),
    *product(("putDeclaredCopy",), ("headers", "none")),
    *product(("putOr", "putGiven", "putParam"), ("headers", "method")),
    ("putLate", "method"),
    ("putObjUnder", "method"),
    ("putIfBody", "headers"),
    ("putIfBody", "method"),
    ("putIfBody", "none"),
    ("putIfNone", "method"),
    ("putBodyFirst", "method"),
    *product(
        (
            "passNew",
            "passOr",
            "passTaken",
            "passBuilt",
            "passDefaulted",
            "passLet",
            "passLetLate",
            "passAnd",
            "passAndUpper",
            "passLater",
            "passFilled",
            "passOnto",
            "unlessGiven",
            "passApplied",
            "passSpreadOn",
            "passWrapped",
            "passMerged",
            "passUnder",
            "passRemade",
            "passSpreadAnd",
            "passSpreadChosen",
            "passSpreadOver",
            "passSpreadNested",
            "passAfterDefault",
            "passDeleteList",
            "passDeleteEach",
            "passDeleteUnset",
            "passAsync",
            "passAsyncNamed",
            "passAsyncAgain",
            "passAsyncMethod",
            "lowered",
            "fillEither",
            "fillIf",
            "probeCopy",
            "probeNew",
            "probeChecked",
        ),
        ("headers", "method", "none", "body"),
    ),
    *product(("getNew", "dropNew", "dropTaken", "dropBare", "getVerb"), ("headers", "none", "body")),
    *product(
        ("bodyIf", "bodyEither", "bodyAssigned", "bodyWritten", "bodyBuilt", "bodyLet", "bodyRest", "bodySpread"),
        ("headers", "method", "none"),
    ),
    *product(("bodyPicked",), ("headers", "none")),
}


def _client_call(name: str, caller: str, args: str, *, imports: str, callee: str) -> Case:
    case = use(f"client {name} {caller}", f"{imports}\n/*call*/{callee}({args});")
    return replace(case, kept=(name, caller) in UNCHANGED, aside=ASIDE.get(name, frozenset()))


def _client_calls() -> list[Case]:
    cases = [
        _client_call(
            "http",
            caller,
            args,
            imports='import { http } from "../../lib/http.js";',
            callee="http.request",
        )
        for caller, args in {"method": '{ url: "/api/x", method: "DELETE" }', "none": '{ url: "/api/x" }'}.items()
    ]
    for name in CHANGING_CLIENTS:
        imports = f'import {{ {name} }} from "../../lib/{name}.js";'
        callers: dict[str, str | None] = {**CLIENT_CALLERS, **({"none": None} if name in NO_INIT else {})}
        if name in BUILT_CLIENTS:
            callers["body"] = '{ body: "{}" }'
        if name in REWRITTEN_CLIENTS:
            callers = REWRITTEN_CALLERS
        if name in READ_CLIENTS:
            callers = CLIENT_CALLERS | {"none": None, "body": '{ body: "{}" }'}
        if name == "rwUpper":
            # The client's capitals make this one match its test.
            callers = callers | {"lower": '{ method: "patch" }'}
        for caller, init in callers.items():
            args = '"/api/x"' if init is None else f'"/api/x", {init}'
            cases.append(_client_call(name, caller, args, imports=imports, callee=name))
    four = CLIENT_CALLERS | {"none": None, "body": '{ body: "{}" }'}
    for name, (caller, init) in product((*MADE_CLIENTS, *ORDINARY, "ordInstance"), four.items()):
        imports = f'import {{ {name} }} from "../../lib/{name}.js";'
        args = '"/api/x"' if init is None else f'"/api/x", {init}'
        cases.append(_client_call(name, caller, args, imports=imports, callee=name))
    for caller, init in four.items():
        imports = 'import { OrdClient } from "../../lib/ordClass.js";\nconst client = new OrdClient();'
        args = '"/api/x"' if init is None else f'"/api/x", {init}'
        cases.append(_client_call("ordClass", caller, args, imports=imports, callee="client.request"))
    options = {"method": '{ url: "/api/x", method: "DELETE" }', "none": '{ url: "/api/x" }'}
    body = {"body": '{ url: "/api/x", body: "{}" }'}
    for name, (caller, args) in product(OPTION_CLIENTS, (options | body).items()):
        imports = f'import {{ {name} }} from "../../lib/{name}.js";'
        cases.append(_client_call(name, caller, args, imports=imports, callee=name))
    verbs = {"method": '{ url: "/api/x", verb: "DELETE" }', "none": '{ url: "/api/x" }'}
    for name, (caller, args) in product(VERB_CLIENTS, verbs.items()):
        imports = f'import {{ {name} }} from "../../lib/{name}.js";'
        cases.append(_client_call(name, caller, args, imports=imports, callee=name))
    for name, (caller, args) in product(("putting", "marking"), options.items()):
        imports = f'import {{ {name} }} from "../../lib/{name}.js";'
        cases.append(_client_call(name, caller, args, imports=imports, callee=f"{name}.request"))
    # A body the caller adds after making its init.
    added = {
        "body-added": 'const init = { headers: {} };\ninit.body = "{}";',
        "body-handed": 'const addBody = (o) => {\n  o.body = "{}";\n};\nconst init = { headers: {} };\naddBody(init);',
        "body-assigned": 'const init = { headers: {} };\nObject.assign(init, { body: "{}" });',
    }
    for name, (caller, made) in product(("bodyPicked", "bodyOr", "bodyFilled", "bodyIf", "bodySpread"), added.items()):
        imports = f'import {{ {name} }} from "../../lib/{name}.js";\n{made}'
        cases.append(_client_call(name, caller, '"/api/x", init', imports=imports, callee=name))
    imports = 'import { Putter } from "../../lib/putter.js";\nconst c = new Putter();'
    for caller, args in {"method": '"/api/x", { method: "DELETE" }', "none": '"/api/x"'}.items():
        cases.append(_client_call("putter", caller, args, imports=imports, callee="c.send"))
    return cases


UNCHANGED |= {("optSame", "method"), ("optSame", "none"), ("optNormal", "method"), ("optNormal", "none")}
UNCHANGED |= {("optLate", "method"), ("spreadUnder", "method")}
UNCHANGED |= {*product(SPREAD_UNCHANGED, ("headers", "method", "none"))}
UNCHANGED |= {*product(("optPass", "optProbe"), ("method", "none", "body"))}
UNCHANGED |= {("optSame", "body"), ("optNormal", "body"), ("optDrop", "none"), ("optDrop", "body")}
UNCHANGED |= {("optBody", "method"), ("optBody", "none"), ("http", "method"), ("http", "none")}
UNCHANGED |= {("verbKept", "method"), ("verbKept", "none")}
UNCHANGED |= {
    *product(("dropAfterDefault", "dropAfterDefaultAnd", "dropAfterDefaultAssigned"), ("headers", "none", "body"))
}
UNCHANGED |= {
    *product(
        ("madeCachedPass", "madeIifePass", "madeDefaults", "madeOptions", "madeTwice", "madeUnset"),
        ("headers", "method", "none", "body"),
    )
}
UNCHANGED |= {*product((*ORDINARY, "ordClass", "ordInstance"), ("headers", "method", "none", "body"))}
# Its method for a body is `POST`, which no caller's row states.
UNCHANGED.remove(("ordByBody", "body"))
UNCHANGED |= {*product(("bodyOr", "bodyRestOr", "bodyFilled", "bodyFilledShort"), ("headers", "method", "none"))}
UNCHANGED |= {
    *product(("testedIf", "testedNot", "testedSwitch", "testedMethod", "testedList"), ("headers", "method", "none"))
}
UNCHANGED |= {*product(("testedBoth",), ("headers", "method", "none"))}
UNCHANGED |= {*product((*FILLED_CLIENTS, "rwRecased", "rwPassSame"), ("method",))}
UNCHANGED |= {*product(FILLED_CLIENTS, ("patch",))}
UNCHANGED |= {*product([name for name in REWRITTEN_CLIENTS if name.startswith("rwUnder")], ("headers", "none", "get"))}
UNCHANGED |= {*product(("rwPassSame",), ("headers", "none"))}
# It hands the init on only to a caller that passes `again`, and the client it hands it to is the one that writes.
UNCHANGED |= {*product(("putPing",), ("headers", "method", "none"))}
UNCHANGED |= {*product([name for name in READ_CLIENTS if not name.startswith("rdPick")], ("headers", "method", "none"))}
# These send their own method, so a caller's `DELETE` is not what is sent.
UNCHANGED |= {*product([name for name in READ_CLIENTS if name.startswith("rdPick")], ("headers", "none"))}
UNCHANGED |= {*product(("testedForced",), ("headers", "none"))}
CLIENT_CALLS = _client_calls()

# `api.js` exports the client in a way that loading it may not leave in place.
CJS_CLIENT = 'const { requestJson } = require("../../lib/request-json.js");\n'
RUN = 'require("./api.js").run();'


def _export(name: str, api: str, caller: str, *, requests: bool) -> Case:
    files = {"api.js": CJS_CLIENT + api + "\n", "use.js": caller + "\nmodule.exports = {};\n"}
    return Case(f"export {name}", files, requests=requests)


def _runs(export: str, define: str) -> str:
    return f'{define}\nexports.run = () => {{\n  /*call*/exports.{export}("/api/x");\n}};'


def _tested(export: str, define: str) -> tuple[str, str]:
    return define, f'const o = require("./api.js");\nif (o.{export}) /*call*/o.{export}("/api/x");'


EXPORT_CASES = [
    _export(
        "untaken-default",
        _runs("default", "if (globalThis.nothing) exports.default = requestJson;"),
        RUN,
        requests=False,
    ),
    _export(
        "untaken-named",
        _runs("requestJson", "if (globalThis.nothing) exports.requestJson = requestJson;"),
        RUN,
        requests=False,
    ),
    _export(
        "never-run-default",
        _runs("default", "exports.init = () => {\n  exports.default = requestJson;\n};"),
        RUN,
        requests=False,
    ),
    _export(
        "never-run-named",
        _runs("requestJson", "exports.init = () => {\n  exports.requestJson = requestJson;\n};"),
        RUN,
        requests=False,
    ),
    _export(
        "called-above-its-definition",
        'try {\n  /*call*/exports.requestJson("/api/x");\n} catch {}\nexports.requestJson = requestJson;',
        'require("./api.js");',
        requests=False,
    ),
    _export(
        "untaken-named-importer",
        *_tested("requestJson", "if (globalThis.nothing) exports.requestJson = requestJson;"),
        requests=False,
    ),
    _export(
        "untaken-default-importer",
        *_tested("default", "if (globalThis.nothing) exports.default = requestJson;"),
        requests=False,
    ),
    _export(
        "untaken-literal",
        *_tested("requestJson", "if (globalThis.nothing) module.exports = { requestJson };"),
        requests=False,
    ),
    _export(
        "in-an-iife",
        "(function () {\n" + _runs("requestJson", "exports.requestJson = requestJson;") + "\n})();",
        RUN,
        requests=True,
    ),
    _export(
        "taken-branch",
        *_tested("requestJson", "if (!globalThis.nothing) exports.requestJson = requestJson;"),
        requests=True,
    ),
    _export(
        "overwritten-by-a-function",
        "exports.requestJson = requestJson;\nexports.requestJson = () => {};",
        'const o = require("./api.js");\n/*call*/o.requestJson("/api/x");',
        requests=False,
    ),
]

# Ways an export is gone, or was never there, by the time it is called, each read as a member and by name.
GONE_EXPORTS = {
    "literal-replaced-by-another": "module.exports = { requestJson };\nmodule.exports = { other: 1 };",
    "written-under-an-alias": "exports.requestJson = requestJson;\nconst self = exports;\nself.requestJson = () => {};",
    "in-a-loop": "for (const x of []) exports.requestJson = requestJson;",
    "in-a-catch": "try {\n} catch {\n  exports.requestJson = requestJson;\n}",
    "in-a-generator": "(function* () {\n  exports.requestJson = requestJson;\n})();",
    "in-a-callback": "[].forEach(() => {\n  exports.requestJson = requestJson;\n});",
    "under-a-window-test": 'if (typeof window !== "undefined") exports.requestJson = requestJson;',
    "under-a-false-test": "if (false) exports.requestJson = requestJson;",
    "a-literal-under-a-false-test": "if (false) module.exports = { requestJson: requestJson };",
    "under-and-false": "false && (exports.requestJson = requestJson);",
    "under-and": "globalThis.nothing && (exports.requestJson = requestJson);",
    "in-a-ternary": "globalThis.nothing ? (exports.requestJson = requestJson) : 0;",
    "defined-in-a-function": "exports.init = () => {\n"
    '  Object.defineProperty(exports, "requestJson", { value: requestJson });\n};',
}
EXPORT_READS = {
    "member": ('const o = require("./api.js");', "o.requestJson"),
    "name": ('const { requestJson } = require("./api.js");', "requestJson"),
}


def _missing(name: str, api: str, load: str, call: str) -> Case:
    return _export(name, api, f'{load}\ntry {{\n  /*call*/{call}("/api/x");\n}} catch {{}}', requests=False)


EXPORT_CASES += [
    *(
        _missing(f"{name} read-by-{read}", api, load, call)
        for (name, api), (read, (load, call)) in product(GONE_EXPORTS.items(), EXPORT_READS.items())
    ),
    *(
        _missing(
            name,
            "exports.requestJson = requestJson;\n" + write,
            'const { requestJson } = require("./api.js");',
            "requestJson",
        )
        for name, write in {
            "top-level-this-handed-on": "const set = (o) => {\n  o.requestJson = () => {};\n};\nset(this);",
            "top-level-this-under-an-alias": "const self = this;\nself.requestJson = () => {};",
            "top-level-this-written-by-an-unreadable-key": 'this[["request", "Json"].join("")] = () => {};',
            "top-level-this-alias-handed-on": "const set = (o) => {\n  o.requestJson = () => {};\n};\n"
            "const self = this;\nset(self);",
        }.items()
    ),
    _missing(
        "whole-replaced",
        "module.exports = requestJson;\nmodule.exports = () => {};",
        'const f = require("./api.js");',
        "f",
    ),
    _missing(
        "default-the-file-never-writes",
        "module.exports = requestJson;",
        'const { default: f } = require("./api.js");',
        "f",
    ),
]


def _patched_import(name: str, patch: str, load: str, call: str) -> Case:
    """An ES module reading a CommonJS export that another file has replaced."""
    files = {
        "api.js": CJS_CLIENT + "exports.requestJson = requestJson;\n",
        "patch.js": patch + "\nmodule.exports = {};\n",
        # The reader is loaded once the patch has run: Bun 1.4.5 links a static import before or after it at random.
        "use.js": 'import "./patch.js";\nawait import("./read.js");\n',
        "read.js": f'{load}\n/*call*/{call}("/api/x");\n',
    }
    return Case(f"export {name}", files, requests=False)


EXPORT_CASES += [
    _patched_import(
        "another-file-writes-it-read-by-import",
        'require("./api.js").requestJson = () => {};',
        'import { requestJson } from "./api.js";',
        "requestJson",
    ),
    _patched_import(
        "another-file-writes-it-read-by-namespace",
        'Object.assign(require("./api.js"), { requestJson: () => {} });',
        'import * as ns from "./api.js";',
        "ns.requestJson",
    ),
]

# A frozen object's nested objects stay writable, and a write before the freeze counts.
FROZEN_WRITES = [
    use(f"frozen {name}", body)
    for name, body in {
        "nested": 'const E = Object.freeze({ v1: { a: "/api/a" } });\nE.v1.a = "/api/b";\n/*call*/fetch(E.v1.a);',
        "before": 'const E = { a: "/api/a" };\nE.a = "/api/b";\nObject.freeze(E);\n/*call*/fetch(E.a);',
        "before-by-another-name": (
            'const E = { a: "/api/a" };\nE.a = "/api/b";\nconst F = Object.freeze(E);\n/*call*/fetch(F.a);'
        ),
        "replaced-let": (
            'let P = Object.freeze({ u: () => "/api/a" });\nP = { u: () => "/api/b" };\n/*call*/fetch(P.u());'
        ),
    }.items()
]

# A write through an argument that no parameter names, by what hands the object on and what reads it there.
ARGUMENT_WRITES = [
    use(f"argument {name}", f'const o = {{ method: "PUT" }};\n{write}\n/*call*/fetch("/api/x", o);')
    for name, write in {
        "written": 'function f() {\n  arguments[0].method = "POST";\n}\nf(o);',
        "second": 'function f(a) {\n  arguments[1].method = "POST";\n}\nf(1, o);',
        "bracket": 'function f() {\n  arguments[0]["method"] = "POST";\n}\nf(o);',
        "unread-key": 'function f(k) {\n  arguments[1][k] = "POST";\n}\nf("method", o);',
        "object-assign": 'function f() {\n  Object.assign(arguments[0], { method: "POST" });\n}\nf(o);',
        "copied-from-another": "function f() {\n  Object.assign(arguments[0], arguments[1]);\n}\n"
        'f(o, { method: "POST" });',
        "alias": 'function f() {\n  const x = arguments[0];\n  x.method = "POST";\n}\nf(o);',
        "handed-on": 'const g = (y) => {\n  y.method = "POST";\n};\nfunction f() {\n  g(arguments[0]);\n}\nf(o);',
        "alias-handed-on": 'const g = (y) => {\n  y.method = "POST";\n};\n'
        "function f() {\n  const x = arguments[0];\n  g(x);\n}\nf(o);",
        "in-an-arrow": 'function f() {\n  const g = () => {\n    arguments[0].method = "POST";\n  };\n  g();\n}\nf(o);',
        "function-expression-called-there": '(function () {\n  arguments[0].method = "POST";\n})(o);',
        "parameter-called-there": '((x) => {\n  x.method = "POST";\n})(o);',
        "object-method": 'const h = {\n  f() {\n    arguments[0].method = "POST";\n  },\n};\nh.f(o);',
        "through-call": 'function g(y) {\n  y.method = "POST";\n}\ng.call(null, o);',
        "rest": 'const fix = (...a) => {\n  a[0].method = "POST";\n};\nfix(o);',
        "rest-after-a-parameter": 'function f(a, ...rest) {\n  rest[0].method = "POST";\n}\nf(1, o);',
        "rest-alias": 'function f(...rest) {\n  const x = rest[0];\n  x.method = "POST";\n}\nf(o);',
        "rest-handed-on": (
            'const g = (y) => {\n  y.method = "POST";\n};\nfunction f(...rest) {\n  g(rest[0]);\n}\nf(o);'
        ),
        "arguments-beside-a-rest": 'function f(a, ...rest) {\n  arguments[1].method = "POST";\n}\nf(1, o);',
    }.items()
] + [
    use(
        "argument url-member",
        'const E = { a: "/api/a" };\nfunction f() {\n  arguments[0].a = "/api/b";\n}\nf(E);\n/*call*/fetch(E.a);',
    ),
]

# A write through another name of the object: what a function hands back without making it, and the elements of an
# array written out where it is gone over.
OTHER_NAMES = [
    use(f"other-name {name}", f'const o = {{ method: "PUT" }};\n{write}\n/*call*/fetch("/api/x", o);')
    for name, write in {
        "returned-object": 'const get = () => o;\nget().method = "POST";',
        "returned-object-kept": 'function get() {\n  return o;\n}\nconst g = get();\ng.method = "POST";',
        "for-of": 'for (const x of [o]) x.method = "POST";',
        "array-callback": '[o].forEach((x) => {\n  x.method = "POST";\n});',
        "array-callback-second": 'const spare = {};\n[spare, o].map(function (x) {\n  return (x.method = "POST");\n});',
        "constructor": 'class K {\n  constructor(i) {\n    i.method = "POST";\n  }\n}\nnew K(o);',
        "class-field": 'class K {\n  init = o;\n  fix() {\n    this.init.method = "POST";\n  }\n}\nnew K().fix();',
    }.items()
] + [
    use(
        "other-name member-of-a-parameters-member",
        (
            'const E = { v1: { a: "/api/a" } };\nconst p = (e) => {\n  e.v1.a = "/api/b";\n};\np(E);\n'
            "/*call*/fetch(E.v1.a);"
        ),
    ),
]

# A write on an entry picked out of an object by a key is one on what each member it may pick holds.
_PRESETS = 'const save = {};\nconst presets = { save, load: {} };\nconst name = ["sa", "ve"].join("");\n'
ENTRY_WRITES = [
    use(f"entry {name}", f'{_PRESETS}{write}\n/*call*/fetch("/api/x", {{ ...presets.save }});')
    for name, write in {
        "by-a-variable": 'presets[name].method = "PUT";',
        "by-a-parameter": 'function arm(n) {\n  presets[n].method = "PUT";\n}\narm("save");',
        "by-a-constant": 'const K = "save";\npresets[K].method = "PUT";',
        "by-a-loop": 'for (const k of ["save", "load"]) presets[k].method = "PUT";',
        "by-a-callback": '["save"].forEach((k) => {\n  presets[k].method = "PUT";\n});',
        "held": 'const p = presets[name];\np.method = "PUT";',
        "held-or": 'const p = presets[name] || {};\np.method = "PUT";',
        "destructured": 'const { [name]: p } = presets;\np.method = "PUT";',
        "for-of-literal": 'for (const p of [presets[name]]) p.method = "PUT";',
        "callback-literal": '[presets[name]].forEach((p) => {\n  p.method = "PUT";\n});',
        "kept-in-a-literal": 'const box = { held: presets[name] };\nbox.held.method = "PUT";',
        "taken-from-a-literal": 'const { w } = { w: presets[name] };\nw.method = "PUT";',
        "held-in-a-closure": (
            'function arm() {\n  const p = presets[name];\n  [1].forEach(() => {\n    p.method = "PUT";\n  });\n'
            "}\narm();"
        ),
        "assigned-onto": 'Object.assign(presets[name], { method: "PUT" });',
        "unread-member": 'const m = ["meth", "od"].join("");\npresets[name][m] = "PUT";',
        "handed": 'function patch(x) {\n  x.method = "PUT";\n}\npatch(presets[name]);',
        "handed-to-a-constructor": (
            'class Patch {\n  constructor(x) {\n    x.method = "PUT";\n  }\n}\nnew Patch(presets[name]);'
        ),
        "held-and-handed": 'function patch(x) {\n  x.method = "PUT";\n}\nconst p = presets[name];\npatch(p);',
        "values-each": 'Object.values(presets).forEach((p) => {\n  p.method = "PUT";\n});',
        "values-of": 'for (const p of Object.values(presets)) p.method = "PUT";',
        "entries-each": 'Object.entries(presets).forEach(([, p]) => {\n  p.method = "PUT";\n});',
        "entries-of": 'for (const [k, p] of Object.entries(presets)) if (k === "save") p.method = "PUT";',
    }.items()
] + [
    use(f"entry {name}", f'{body}\n/*call*/fetch("/api/x", {read});')
    for name, body, read in (
        (
            "member-of-an-entry",
            'const services = { a: { init: {} } };\nconst n = ["a"].join("");\nservices[n].init.method = "PUT";',
            "{ ...services.a.init }",
        ),
        (
            "member-replaced",
            'const services = { a: { init: {} } };\nconst n = ["a"].join("");\nservices[n].init = { method: "PUT" };',
            "{ ...services.a.init }",
        ),
        (
            "nested",
            (
                'const all = { g: { save: {} } };\nconst i = ["g"].join("");\nconst j = ["save"].join("");\n'
                'all[i][j].method = "PUT";'
            ),
            "{ ...all.g.save }",
        ),
        (
            "of-a-spread",
            (
                'const base = { save: {} };\nconst presets = { ...base };\nconst n = ["save"].join("");\n'
                'presets[n].method = "PUT";'
            ),
            "{ ...base.save }",
        ),
        (
            "of-an-array",
            'const save = {};\nconst list = [save];\nconst i = ["x"].length - 1;\nlist[i].method = "PUT";',
            "{ ...save }",
        ),
        (
            "of-this",
            'const store = {\n  save: {},\n  arm(n) {\n    this[n].method = "PUT";\n  },\n};\nstore.arm("save");',
            "{ ...store.save }",
        ),
    )
]

ENTRY_WRITES.append(
    use(
        "entry held-in-another-file",
        (
            'import { kept, read } from "../../lib/picked.js";\nkept.method = "PUT";\n'
            '/*call*/fetch("/api/x", { ...read });'
        ),
    )
)

# A name given one of two members of an entry is each of them: the second is followed as the first is.
ENTRY_WRITES += [
    use(
        f"entry one-of-two {name}",
        'const presets = { save: { a: 1, init: {} }, load: {} };\nconst name = ["sa", "ve"].join("");\n'
        f'const p = presets[name];\n{write}\n/*call*/fetch("/api/x", {{ ...presets.save.init }});',
    )
    for name, write in {
        "or": 'const i = p.fetch || p.init;\ni.method = "PUT";',
        "and": 'const i = p.a && p.init;\ni.method = "PUT";',
        "nullish": 'const i = p.fetch ?? p.init;\ni.method = "PUT";',
        "condition": 'const i = globalThis.unset ? p.a : p.init;\ni.method = "PUT";',
        "condition-in-a-condition": 'const i = globalThis.unset ? p.a : p.a ? p.init : p.fetch;\ni.method = "PUT";',
        "for-of": 'for (const i of [p.fetch, p.init]) if (i) i.method = "PUT";',
        "callback": '[p.fetch, p.init].forEach((i) => {\n  if (i) i.method = "PUT";\n});',
        "map": '[p.fetch, p.init].map((i) => i && (i.method = "PUT"));',
        "written-where-chosen": '(p.fetch || p.init).method = "PUT";',
        "assigned-onto": 'Object.assign(p.fetch || p.init, { method: "PUT" });',
        "handed": 'function patch(x) {\n  x.method = "PUT";\n}\npatch(p.fetch || p.init);',
        "two-names": 'const q = p;\nconst i = p.fetch || q.init;\ni.method = "PUT";',
    }.items()
]
# A loop's key that the loop assigns again may be any.
ENTRY_WRITES += [
    use(f"entry reassigned-key {name}", f'{_PRESETS}{write}\n/*call*/fetch("/api/x", {{ ...presets.save }});')
    for name, write in {
        "loop": 'for (let k of ["load"]) {\n  k = name;\n  presets[k].method = "PUT";\n}',
        "callback": '["load"].forEach((k) => {\n  k = name;\n  presets[k].method = "PUT";\n});',
    }.items()
]

# Followed only through a container or a flow the analysis does not take, so the write goes unseen.
LIMITS = [
    use(
        f"limit {name}",
        f'const o = {{ method: "PUT" }};\n{write}\n/*call*/fetch("/api/x", o);',
    )
    for name, write in {
        "assigned-later": 'let x;\nx = o;\nx.method = "POST";',
        "destructured-param": 'const fix = ({ init }) => {\n  init.method = "POST";\n};\nfix({ init: o });',
        "spread-arguments": (
            'const g = (y) => {\n  y.method = "POST";\n};\nfunction f() {\n  g(...arguments);\n}\nf(o);'
        ),
        "callback-param": 'const run = (f) => f(o);\nrun((i) => {\n  i.method = "POST";\n});',
        "eval": "eval('o.method = \"POST\"');",
    }.items()
] + [
    use(
        "limit replaced-global-fetch",
        'const real = globalThis.fetch;\nglobalThis.fetch = (u) => real("/v2" + u);\n/*call*/fetch("/api/x");\n'
        "globalThis.fetch = real;",
    ),
]


def kept(name: str, body: str, *, ts: bool = False, others: dict[str, str] | None = None) -> Case:
    return replace(use(f"kept {name}", body, ts=ts, others=others), kept=True)


def kept_script(name: str, use: str, api: str) -> Case:
    return Case(f"kept {name}", {"api.js": CJS_CLIENT + api, "use.js": use + "\nmodule.exports = {};\n"}, kept=True)


def kept_commonjs(name: str, api: str) -> Case:
    files = {
        "api.js": api,
        "use.js": (
            'const { requestJson } = require("./api.js");\n/*call*/requestJson("/api/x");\nmodule.exports = {};\n'
        ),
    }
    return Case(f"kept {name}", files, kept=True)


DOWNLOAD = 'import { download } from "../../lib/download.js";\n'
API = 'import { ApiClient, make } from "../../lib/api-client.ts";\n'
KEPT = [
    # A key that can only name another member, or an entry of another object.
    *(
        kept(f"other-entry-{name}", f'{_PRESETS}{write}\n/*call*/fetch("/api/x", {{ ...presets.save }});')
        for name, write in {
            "constant": 'const K = "load";\npresets[K].method = "PUT";',
            "loop": 'for (const k of ["load"]) presets[k].method = "PUT";',
            "object": 'const others = { save: {} };\nothers[name].method = "PUT";',
            "read-only": "const p = presets[name];\np.seen = 1;",
            "index": 'const list = [save, {}];\nlist[1].method = "PUT";',
            "loop-variable": 'for (let k of ["load"]) presets[k].method = "PUT";',
        }.items()
    ),
    # What a function makes is a new object at each call, and only the object gone over takes the loop's write.
    *(
        kept(f"own-object-{name}", body)
        for name, body in {
            "literal": (
                'const make = () => ({});\nconst a = make();\na.method = "POST";\n'
                '/*call*/fetch("/api/x", { ...make() });'
            ),
            "local": 'function make() {\n  const o = {};\n  return o;\n}\nmake().method = "POST";\n'
            '/*call*/fetch("/api/x", { ...make() });',
            "another-element": 'const o = {};\nconst spare = {};\nfor (const x of [spare]) x.method = "POST";\n'
            '/*call*/fetch("/api/x", { ...o });',
            "strings": 'const o = {};\nfor (const k of ["a"]) o[k] = "1";\n/*call*/fetch("/api/x", { ...o });',
        }.items()
    ),
    # A write of another argument, and an argument only read.
    *(
        kept(f"argument-{name}", f'const o = {{ method: "PUT" }};\n{use_}\n/*call*/fetch("/api/x", o);')
        for name, use_ in {
            "another-index": 'const p = {};\nfunction f() {\n  arguments[1].method = "POST";\n}\nf(o, p);',
            "another-rest-index": 'function f(...rest) {\n  rest[1].method = "POST";\n}\nf(o, {});',
            "not-handed": 'function f() {\n  arguments[0].method = "POST";\n}\nf({});',
            "read": "function f() {\n  console.error(arguments.length, arguments[0].method);\n}\nf(o);",
        }.items()
    ),
    # Endpoints and settings that nothing writes.
    *(
        kept(
            f"frozen-{name}",
            f"{load}\n/*call*/fetch({read});",
            others={"cfg.js": f'export const E = Object.freeze({{ users: "/api/users" }});\nexport default {default};'},
        )
        for name, load, read, default in (
            ("imported", 'import { E } from "./cfg.js";', "E.users", "E"),
            ("default-export", 'import C from "./cfg.js";', "C.users", 'Object.freeze({ users: "/api/users" })'),
            ("namespace", 'import * as ns from "./cfg.js";', "ns.E.users", "E"),
        )
    ),
    kept("frozen-endpoints", 'const E = Object.freeze({ users: "/api/users" });\n/*call*/fetch(E.users);'),
    kept(
        "as-const-endpoints",
        'const E = { users: "/api/users" } as const;\n/*call*/fetch(E.users);',
        ts=True,
    ),
    kept(
        "as-const-builder",
        'const E = { item: (id: string) => `/api/users/${id}` } as const;\n/*call*/fetch(E.item("1"));',
        ts=True,
    ),
    kept("nested-endpoints", 'const API = { v1: { users: "/api/v1/users" } };\n/*call*/fetch(API.v1.users);'),
    kept("config-base", 'const config = { base: "/api" };\n/*call*/fetch(`${config.base}/users`);'),
    kept(
        "imported-config-base",
        'import { config } from "./cfg.js";\n/*call*/fetch(`${config.base}/users`);',
        others={"cfg.js": 'export const config = { base: "/api" };'},
    ),
    kept(
        "default-export-endpoints",
        'import E from "./cfg.js";\n/*call*/fetch(E.a);',
        others={"cfg.js": 'const E = { a: "/api/a" };\nexport default E;'},
    ),
    kept(
        "config-in-a-builder",
        'const config = { base: "/api" };\nconst u = (p) => `${config.base}/${p}`;\n/*call*/fetch(u("items"));',
    ),
    # Writes of other members of the object a request reads.
    kept(
        "headers-added",
        'const opts = { method: "POST", headers: {} };\nopts.headers.Authorization = "x";\nopts.headers["X-A"] = "1";\n'
        'opts.body = "{}";\n/*call*/fetch("/api/x", opts);',
    ),
    kept(
        "signal-added",
        'const opts = { method: "PUT" };\nconst controller = new AbortController();\nopts.signal = controller.signal;\n'
        '/*call*/fetch("/api/x", opts);',
    ),
    kept(
        "assigned-other-members",
        'const opts = { method: "PATCH", headers: {} };\nObject.assign(opts.headers, { a: "1" });\n'
        'Object.assign(opts, { credentials: "omit" });\n/*call*/fetch("/api/x", opts);',
    ),
    kept(
        "headers-deleted",
        'const opts = { method: "POST", headers: {} };\ndelete opts.headers;\n/*call*/fetch("/api/x", opts);',
    ),
    kept(
        "headers-copied-by-loop",
        'const opts = { method: "POST", headers: {} };\nconst extra = { a: "1" };\n'
        'for (const k in extra) opts.headers[k] = extra[k];\n/*call*/fetch("/api/x", opts);',
    ),
    kept(
        "counter-beside-a-url",
        'const E = { users: "/api/users", hits: 0 };\nE.hits += 1;\nE.last = "x";\n/*call*/fetch(E.users);',
    ),
    kept(
        "options-client-name-and-headers-added",
        f'{DOWNLOAD}const o = {{ url: "/api/a" }};\no.name = "x";\no.headers = {{}};\n/*call*/download(o);',
    ),
    kept(
        "options-client-data-added",
        f'{SEND}const o = {{ url: "/api/a", method: "POST" }};\no.data = {{}};\n/*call*/send(o);',
    ),
    kept(
        "another-member-set-by-a-setter",
        (
            'const config = { base: "/api", token: null };\nconst setToken = (t) => {\n  config.token = t;\n};\n'
            'setToken("1");\n'
            'const u = (p) => `${config.base}/${p}`;\n/*call*/fetch(u("items"));'
        ),
    ),
    # Objects handed on to code that writes no member a request reads.
    kept(
        "handed-to-a-logger",
        'const log = (...a) => {};\nconst show = (o) => JSON.stringify(o);\nconst opts = { method: "PUT" };\n'
        'log(opts);\nshow(opts);\nJSON.stringify(opts);\nObject.keys(opts);\n/*call*/fetch("/api/x", opts);',
    ),
    kept(
        "handed-to-a-package",
        'import { inspect } from "node:util";\nconst opts = { method: "PUT" };\ninspect(opts);\n'
        '/*call*/fetch("/api/x", opts);',
    ),
    kept(
        "handed-to-a-header-helper",
        (
            'function auth(o) {\n  o.headers = { ...o.headers, a: "1" };\n  return o;\n}\n'
            'const opts = { method: "PATCH" };\n'
            'auth(opts);\n/*call*/fetch("/api/x", opts);'
        ),
    ),
    kept(
        "handed-to-a-reducer",
        (
            'const initial = { url: "/api/users", items: [] };\nconst reducer = (state, items) => {\n'
            "  state.items = items;\n"
            "  return state;\n};\nreducer(initial, []);\n/*call*/fetch(initial.url);"
        ),
    ),
    kept(
        "copied-before-a-write",
        'const base = { method: "DELETE" };\nconst o = Object.assign({}, base, { headers: {} });\no.extra = 1;\n'
        '/*call*/fetch("/api/x", base);',
    ),
    kept(
        "endpoints-copied-into-a-cache",
        'const cache = {};\nconst E = { users: "/api/users" };\nfor (const k of Object.keys(E)) cache[k] = E[k];\n'
        "/*call*/fetch(E.users);",
    ),
    # Writes of the same name on something else.
    kept(
        "same-member-of-another-object",
        'const E = { url: "/api/users" };\nconst a = { url: "" };\na.url = "/other";\nglobalThis.url = "/zzz";\n'
        "/*call*/fetch(E.url);",
    ),
    kept(
        "same-member-of-a-class",
        'class S {\n  url = "/x";\n  set(u: string) {\n    this.url = u;\n  }\n}\nnew S().set("/y");\n'
        'const E = { url: "/api/users" };\n/*call*/fetch(E.url);',
        ts=True,
    ),
    kept(
        "parameter-with-the-objects-name",
        (
            'function set(E) {\n  E.users = "/no";\n}\nset({});\nconst E = { users: "/api/users" };\n'
            "/*call*/fetch(E.users);"
        ),
    ),
    kept(
        "mock-in-a-test-file",
        'import { E } from "./cfg.js";\n/*call*/fetch(E.a);',
        others={
            "cfg.js": 'export const E = { a: "/api/a" };',
            "cfg.test.js": 'import { E } from "./cfg.js";\nE.a = "/mock";',
        },
    ),
    # A fallback for a member the object may lack.
    kept("method-or-default", 'const opts = {};\nopts.method = opts.method || "GET";\n/*call*/fetch("/api/x", opts);'),
    kept(
        "method-or-default-beside-a-literal",
        'const opts = { method: "POST" };\nopts.method = opts.method || "GET";\n/*call*/fetch("/api/x", opts);',
    ),
    kept(
        "method-if-none",
        'const opts = { method: "POST" };\nif (!opts.method) opts.method = "GET";\n/*call*/fetch("/api/x", opts);',
    ),
    kept(
        "method-or-assigned",
        'const opts = { method: "POST" };\nopts.method ||= "GET";\n/*call*/fetch("/api/x", opts);',
    ),
    kept(
        "method-nullish-assigned",
        'const opts = { method: "POST" };\nopts.method ??= "GET";\n/*call*/fetch("/api/x", opts);',
    ),
    # A client still where the call names it.
    kept("client-bound-to-itself", f'{HTTP}http.get = http.get.bind(http);\n/*call*/http.get("/api/x");'),
    kept(
        "method-client-bound-to-itself",
        f'{API}const c = new ApiClient();\nc.getJson = c.getJson.bind(c);\n/*call*/c.getJson("/api/users");',
    ),
    kept(
        "client-held-beside-another-member",
        f"{API}const container: {{ api?: ApiClient; name?: string }} = {{}};\ncontainer.api = make();\n"
        'container.name = "x";\n/*call*/container.api.getJson("/api/users");',
        ts=True,
    ),
    kept(
        "client-holder-filled",
        f"{API}const f = (ctx: {{ api?: ApiClient }}) => {{\n  ctx.api = ctx.api ?? new ApiClient();\n"
        '  /*call*/return ctx.api.getJson("/api/users");\n};\nf({});',
        ts=True,
    ),
    kept_commonjs(
        "compiled-placeholder",
        '"use strict";\nObject.defineProperty(exports, "__esModule", { value: true });\nexports.requestJson = void 0;\n'
        + CJS_CLIENT
        + "exports.requestJson = requestJson;\n",
    ),
    kept_commonjs(
        "module-guard",
        CJS_CLIENT + 'if (typeof module !== "undefined") {\n  module.exports = { requestJson };\n}\n',
    ),
    kept_commonjs(
        "module-guard-member",
        CJS_CLIENT
        + 'if (typeof module !== "undefined" && module.exports) {\n  exports.requestJson = requestJson;\n}\n',
    ),
    kept_commonjs(
        "module-guard-reading-exports",
        CJS_CLIENT + 'if (typeof module !== "undefined" && module.exports) {\n  module.exports = { requestJson };\n}\n',
    ),
    # Exports that loading the file does put in place.
    kept_commonjs("iife", CJS_CLIENT + "(function () {\n  module.exports = { requestJson };\n})();\n"),
    kept_commonjs("iife-call", CJS_CLIENT + "(function () {\n  exports.requestJson = requestJson;\n}).call(this);\n"),
    kept_commonjs("iife-bang", CJS_CLIENT + "!function () {\n  exports.requestJson = requestJson;\n}();\n"),
    kept_commonjs(
        "umd",
        CJS_CLIENT + "(function () {\n"
        '  if (typeof define === "function" && define.amd) define([], () => requestJson);\n'
        '  else if (typeof exports === "object") exports.requestJson = requestJson;\n'
        "})();\n",
    ),
    kept_commonjs("in-a-try", CJS_CLIENT + "try {\n  exports.requestJson = requestJson;\n} catch {}\n"),
    kept_commonjs(
        "module-ternary",
        CJS_CLIENT + 'typeof exports !== "undefined" ? (exports.requestJson = requestJson) : 0;\n',
    ),
    kept_commonjs(
        "module-and",
        CJS_CLIENT + 'typeof exports !== "undefined" && (exports.requestJson = requestJson);\n',
    ),
    kept_script(
        "own-call-in-a-function-above-the-export",
        'require("./api.js").run();',
        'function run() {\n  /*call*/exports.requestJson("/api/x");\n}\n'
        "exports.requestJson = requestJson;\nexports.run = run;\n",
    ),
    # A builder that normalises its parameter and leaves this argument as it is.
    kept(
        "param-or-empty",
        'const u = (p) => {\n  p = p || "";\n  return `/api/${p}`;\n};\n/*call*/fetch(u("items"));',
    ),
    kept(
        "param-slash-already-there",
        (
            'const u = (p) => {\n  if (!p.startsWith("/")) p = "/" + p;\n  return `/api${p}`;\n};\n'
            '/*call*/fetch(u("/items"));'
        ),
    ),
    *(
        kept(f"param-{name}", f"const u = (p) => {{\n  {body}\n  return p;\n}};\n/*call*/fetch(u({argument}));")
        for name, body, argument in (
            ("nullish-assigned", 'p ??= "/api/b";', '"/api/a"'),
            ("set-if-none", 'if (!p) p = "/api/b";', '"/api/a"'),
            ("prefix-test-not-taken", 'if (p.startsWith("/old")) p = "/api/b";', '"/api/a"'),
            ("shorter-than-the-prefix", 'if (p.startsWith("/api/old")) p = "/api/b";', '"/api"'),
            ("template-slash-already-there", 'if (!p.startsWith("/")) p = "/" + p;', '`/api/${"a"}`'),
            ("another-name-assigned", 'let q = p;\n  q = "/api/b";', '"/api/a"'),
        )
    ),
    *(
        kept(f"param-{name}", f"const u = (p) => {{\n  {body}\n  return p;\n}};\n/*call*/fetch(u({argument}));")
        for name, body, argument in (
            ("ternary-slash-already-there", 'p = p.startsWith("/") ? p : "/" + p;', '"/api/a"'),
            ("ternary-negated", 'p = !p.startsWith("/") ? "/" + p : p;', '"/api/a"'),
        )
    ),
    kept(
        "param-slash-already-there-in-a-hook",
        'const useThing = (p) => {\n  if (!p.startsWith("/")) p = "/" + p;\n  /*call*/fetch(p);\n};\n'
        'useThing("/api/a");',
    ),
    # A variable given one value is that value.
    *(
        kept(f"variable-{name}", 'const A = { url: "/api/a" };\n' + body)
        for name, body in {
            "never-reassigned": "let api = A;\n/*call*/fetch(api.url);",
            "assigned-once": "let api = null;\napi = A;\n/*call*/fetch(api.url);",
            "a-new-one-each-time": "let api = A;\napi = A;\n/*call*/fetch(api.url);",
            "assigned-the-same": (
                "let api = A;\nconst reset = () => {\n  api = A;\n};\nreset();\n/*call*/fetch(api.url);"
            ),
            "cleared": "let api = A;\n/*call*/fetch(api.url);\napi = null;",
        }.items()
    ),
    kept(
        "variable-instance-renewed",
        (
            'class Service {\n  url() {\n    return "/api/s";\n  }\n}\nlet service = new Service();\n'
            "service = new Service(true);\n/*call*/fetch(service.url());"
        ),
    ),
    kept(
        "variable-instance",
        (
            'class Service {\n  url() {\n    return "/api/s";\n  }\n}\nlet service;\nservice = new Service();\n'
            "/*call*/fetch(service.url());"
        ),
    ),
    # A frozen object is the object: what it is given to reads it, and no write changes its members.
    *(
        kept(f"frozen-{name}", body)
        for name, body in {
            "nested-endpoints": 'const E = Object.freeze({ v1: { users: "/api/users" } });\n/*call*/fetch(E.v1.users);',
            "twice": (
                'const E = Object.freeze({ v1: Object.freeze({ users: "/api/users" }) });\nconst F = E;\n'
                "/*call*/fetch(F.v1.users);"
            ),
            "inner-object": 'const E = { v1: Object.freeze({ users: "/api/users" }) };\n/*call*/fetch(E.v1.users);',
            "held-by-name": (
                'const raw = { users: "/api/users" };\nconst E = Object.freeze(raw);\n/*call*/fetch(E.users);'
            ),
            "base": 'const config = Object.freeze({ base: "/api" });\n/*call*/fetch(`${config.base}/users`);',
            "destructured": 'const { users } = Object.freeze({ users: "/api/users" });\n/*call*/fetch(users);',
            "builder": (
                "const E = Object.freeze({ item: (id) => `/api/users/${id}` });\nconst get = (id) => E.item(id);\n"
                '/*call*/fetch(get("1"));'
            ),
            "method": 'const M = Object.freeze({ put: "PUT" });\n/*call*/fetch("/api/x", { method: M.put });',
            "init": 'const opts = Object.freeze({ method: "PUT" });\n/*call*/fetch("/api/x", opts);',
            "inline-init": '/*call*/fetch("/api/x", Object.freeze({ method: "PUT" }));',
            "spread-beside-the-method": (
                'const extra = Object.freeze({ headers: {} });\n/*call*/fetch("/api/x", { method: "PUT", ...extra });'
            ),
            "options": f'{DOWNLOAD}const o = Object.freeze({{ url: "/api/a" }});\n/*call*/download(o);',
            "written-after": (
                'const E = Object.freeze({ a: "/api/a" });\ntry {\n  E.a = "/api/b";\n} catch {}\n/*call*/fetch(E.a);'
            ),
            "assigned-after": (
                'const E = Object.freeze({ a: "/api/a" });\ntry {\n  Object.assign(E, { a: "/api/b" });\n'
                "} catch {}\n/*call*/fetch(E.a);"
            ),
            "by-a-bracket": 'const E = Object["freeze"]({ users: "/api/users" });\n/*call*/fetch(E.users);',
            "handed-to-a-writer": (
                'const E = Object.freeze({ a: "/api/a" });\nconst patch = (o) => {\n  o.a = "/api/b";\n};\ntry {\n'
                "  patch(E);\n} catch {}\n/*call*/fetch(E.a);"
            ),
        }.items()
    ),
]


# URL helpers as applications write them: each call keeps the start of its argument.
URL_HELPERS = {
    "query": (
        'function f(path, params) {\n  if (params) {\n    path += "?" + new URLSearchParams(params);\n  }\n'
        "  return path;\n}"
    ),
    "id": "function f(path, id) {\n  if (id) path = `${path}/${id}`;\n  return path;\n}",
    "slash": 'function f(p) {\n  if (p[0] !== "/") p = "/" + p;\n  return p;\n}',
    "trailing": 'function f(p) {\n  if (!p.endsWith("/")) p += "/";\n  return p;\n}',
    "early": 'function f(path, id) {\n  if (!id) return path;\n  path += "/" + id;\n  return path;\n}',
    "option": "function f(path, { id } = {}) {\n  if (id !== undefined) path += `/${id}`;\n  return path;\n}",
    "and": 'function f(path, q) {\n  q && (path = path + "/" + q);\n  return path;\n}',
    "chosen": "function f(path, q) {\n  path = q ? `${path}/${q}` : path;\n  return path;\n}",
    "prefix": 'function f(p) {\n  p = "/v2" + p;\n  return p;\n}',
}
URL_CALLS = {
    "query": ('"/api/a"', '"/api/a", { q: "1" }'),
    "id": ('"/api/a"', '"/api/a", "7"'),
    "slash": ('"/api/b"', '"api/b"'),
    "trailing": ('"/api/k"', '"/api/k/"'),
    # Given an `id`, the early return still gives its row, as every return of a function does.
    "early": ('"/api/f"',),
    "option": ('"/api/o"', '"/api/o", { id: "2" }'),
    "and": ('"/api/i"', '"/api/i", "x"'),
    "chosen": ('"/api/j"', '"/api/j", "x"'),
    "prefix": ('"/api/l"',),
}


def _url_helpers() -> list[Case]:
    cases = []
    for name, helper in URL_HELPERS.items():
        for number, args in enumerate(URL_CALLS[name]):
            # The query of a row is not compared, and no literal writes what `URLSearchParams` gives.
            if name == "query" and number:
                continue
            cases.append(kept(f"url {name} {number}", f"{helper}\n/*call*/fetch(f({args}));"))
    return cases


# Requests made through an instance imported from a package: by a member named with a key, or one taken apart, held or
# passed on. The call is marked where the analysis has to say something.
INSTANCE_CALLS = {
    "key-chosen": 'const m = Math.random() < 2 ? "put" : "post";\n/*call*/axios[m]("/api/x");',
    "key-listed": 'for (const m of ["get", "delete"]) /*call*/axios[m]("/api/x");',
    "key-request": (
        'const m = Math.random() < 2 ? "request" : "get";\n/*call*/axios[m]({ url: "/api/x", method: "put" });'
    ),
    "destructured": 'const { get } = axios; /*call*/get("/api/x");',
    "destructured-renamed": 'const { post: send } = axios; /*call*/send("/api/x");',
    "rest": 'const { defaults, ...client } = axios; /*call*/client.put("/api/x");',
    "held": 'const save = axios.post; /*call*/save("/api/x");',
    "held-of-a-copy": 'const c = axios;\nconst save = c.post; /*call*/save("/api/x");',
    "held-by-key": 'const m = Math.random() < 2 ? "put" : "post";\nconst save = axios[m]; /*call*/save("/api/x");',
    "passed": '/*call*/["/api/x"].map(axios.get);',
    "bound": 'const save = axios.post.bind(axios); /*call*/save("/api/x");',
    "copied-to-another": 'const api = {};\nfor (const m of ["get"]) api[m] = axios[m]; /*call*/api.get("/api/x");',
}
# The ones that are rows, beside an instance being set up.
INSTANCE_ROWS = {
    "key-literal": 'const m = "post";\n/*call*/axios[m]("/api/x");',
    "copy": 'const c = axios;\n/*call*/c.post("/api/x");',
    "copy-called": 'const c = axios;\nconst d = c;\n/*call*/d("/api/x");',
    "setup": (
        'const name = "a";\naxios.defaults.headers.common[name] = "1";\n'
        "axios.interceptors.request.use((c) => c);\n"
        "const { defaults, interceptors } = axios;\n"
        'for (const key of ["b"]) axios[key] = axios[key];\n/*call*/axios.get("/api/x");'
    ),
    "passed-whole": 'const setUp = (instance) => instance;\nsetUp(axios);\n/*call*/axios.get("/api/x");',
}


def _instance_shapes() -> list[Case]:
    """Instances the program writes itself, and ones a package makes, each called as its own code takes it."""

    def imported(name: str, file: str) -> str:
        return f'import {{ {name} }} from "../../lib/{file}.js";\n'

    own = {
        "request": (imported("ownPost", "own-post"), '/*call*/ownPost.request("/api/c", { name: "x" });'),
        "callable": (imported("ownCall", "own-call"), '/*call*/ownCall("/api/c", { name: "x" });'),
        "class": (imported("ownClass", "own-class"), '/*call*/ownClass.request("/api/c", { headers: {} });'),
    }
    filled = {
        "get": (imported("filledObject", "filled-object"), '/*call*/filledObject.get("/api/a");'),
        "post": (imported("filledObject", "filled-object"), '/*call*/filledObject.post("/api/b", "{}");'),
        "function": (imported("filledFunction", "filled-function"), '/*call*/filledFunction.get("/api/a");'),
        "loop": (imported("filledLoop", "filled-loop"), '/*call*/filledLoop.delete("/api/a");'),
    }
    made = {
        "made-url-first": (imported("ordInstance", "ordInstance"), '/*call*/ordInstance("/api/x", { method: "put" });')
    }
    return [use(f"own-instance {name}", head + body) for name, (head, body) in own.items()] + [
        kept(f"instance-shape {name}", head + body) for name, (head, body) in (filled | made).items()
    ]


def _instance_calls() -> list[Case]:
    head = 'import axios from "axios";\n'
    return [use(f"instance {name}", head + body) for name, body in INSTANCE_CALLS.items()] + [
        kept(f"instance {name}", head + body) for name, body in INSTANCE_ROWS.items()
    ]


# `fetch` reached other than by its name, outside any client.
REACHED_FETCH = {
    "member": '/*call*/globalThis.fetch("/api/x", { method: "POST" });',
    "call": '/*call*/fetch.call(null, "/api/x", { method: "PUT" });',
    "held": 'const send = fetch;\n/*call*/send("/api/x");',
    "bound": 'const send = globalThis.fetch.bind(globalThis);\n/*call*/send("/api/x", { method: "DELETE" });',
    "taken": 'const { fetch: send } = globalThis;\n/*call*/send("/api/x");',
}


def _before(name: str, body: str) -> Case:
    """A parameter read before the only assignments to it still holds the argument."""
    return replace(use(f"param-read {name}", body), kept=True)


PARAMS_READ_FIRST = [
    _before(
        "then-assigned",
        'const useThing = (url) => {\n  /*call*/fetch(url);\n  url = "/api/b";\n};\nuseThing("/api/a");',
    ),
    _before(
        "then-paged",
        (
            "const useThing = (url, next) => {\n  /*call*/fetch(url);\n  while (next) {\n    url = next;\n"
            "    next = null;\n  }\n};\n"
            'useThing("/api/a", null);'
        ),
    ),
    _before(
        "then-paged-by-a-builder",
        (
            "const u = (url, next) => {\n  const first = url;\n  while (next) {\n    url = next;\n"
            "    next = null;\n  }\n  return first;\n};\n"
            '/*call*/fetch(u("/api/a", "/api/b"));'
        ),
    ),
    _before(
        "by-a-builder",
        'const u = (p) => {\n  const r = p;\n  p = "/api/b";\n  return r;\n};\n/*call*/fetch(u("/api/a"));',
    ),
    _before(
        "in-the-assignment",
        'const useThing = (url) => {\n  url = String(/*call*/fetch(url));\n};\nuseThing("/api/a");',
    ),
    _before(
        "of-an-object",
        'const useThing = (o) => {\n  /*call*/fetch(o.url);\n  o = null;\n};\nuseThing({ url: "/api/a" });',
    ),
    _before(
        "destructured",
        'const useThing = ({ url }) => {\n  /*call*/fetch(url);\n  url = "/api/b";\n};\nuseThing({ url: "/api/a" });',
    ),
    _before(
        "of-a-hook",
        'const useThing = (p) => {\n  /*call*/fetch(p);\n  p = "/api/b";\n};\nuseThing("/api/a");',
    ),
]

PARAMS_READ_LATE = [
    use(f"param-read {name}", body)
    for name, body in {
        "in-a-loop": (
            "const useThing = (url) => {\n  for (const i of [1, 2]) {\n    /*call*/fetch(url);\n"
            '    url = `/api/${i}`;\n  }\n};\nuseThing("/api/a");'
        ),
        "after-a-hoisted-assignment": (
            "const useThing = (url) => {\n  set();\n  /*call*/fetch(url);\n  function set() {\n"
            '    url = "/api/b";\n  }\n};\nuseThing("/api/a");'
        ),
        "by-a-closure": (
            'const useThing = (url) => {\n  const get = () => /*call*/fetch(url);\n  url = "/api/b";\n  get();\n'
            '};\nuseThing("/api/a");'
        ),
        "after-its-own-assignment": (
            'const useThing = (p) => {\n  p = "/api" + p;\n  p = p + "/x";\n  /*call*/fetch(p);\n};\nuseThing("/a");'
        ),
        "by-a-class-field": (
            'const useThing = (p) => {\n  class K {\n    f = /*call*/fetch(p);\n  }\n  p = "/api/b";\n  new K();\n'
            '};\nuseThing("/api/a");'
        ),
    }.items()
]


# A member read through a variable that is assigned again is not the first object's.
SWAPPED = (
    'const A = { url: "/api/a", v1: { url: "/api/v1/a" }, u: () => "/api/u/a", m: "PUT", o: { method: "PUT" } };\n'
    'const Z = { url: "/api/z", v1: { url: "/api/v1/z" }, u: () => "/api/u/z", m: "POST", o: { method: "POST" } };\n'
)
VARIABLES = [
    use(f"variable {name}", SWAPPED + body)
    for name, body in {
        "reassigned": "let L = A;\nL = Z;\n/*call*/fetch(L.url);",
        "reassigned-in-a-branch": (
            "let L = A;\nconst go = (f) => {\n  if (f) L = Z;\n  /*call*/fetch(L.url);\n};\ngo(false);\ngo(true);"
        ),
        "reassigned-in-a-function": "let L = A;\nconst swap = () => {\n  L = Z;\n};\nswap();\n/*call*/fetch(L.url);",
        "declared-again": "var L = A;\nvar L = Z;\n/*call*/fetch(L.url);",
        "destructured-into": "let L = A;\n[L] = [Z];\n/*call*/fetch(L.url);",
        "looped-over": "let L = A;\nfor (L of [Z]) {\n}\n/*call*/fetch(L.url);",
        "nested-member": "let L = A;\nL = Z;\n/*call*/fetch(L.v1.url);",
        "destructured": "let { v1 } = A;\nv1 = Z.v1;\n/*call*/fetch(v1.url);",
        "held-by-a-const": "let L = A;\nL = Z;\nconst C = L;\n/*call*/fetch(C.url);",
        "held-by-a-property": "let L = A;\nL = Z;\nconst H = { api: L };\n/*call*/fetch(H.api.url);",
        "held-by-a-shorthand": "let L = A;\nL = Z;\nconst H = { L };\n/*call*/fetch(H.L.url);",
        "builder": "let L = A;\nL = Z;\n/*call*/fetch(L.u());",
        "method": 'let L = A;\nL = Z;\n/*call*/fetch("/api/x", { method: L.m });',
        "init": 'let L = A;\nL = Z;\n/*call*/fetch("/api/x", L.o);',
        "instance": (
            'class P {\n  url() {\n    return "/api/p";\n  }\n}\nclass Q {\n  url() {\n    return "/api/q";\n  }\n'
            "}\n"
            "let s = new P();\ns = new Q();\n/*call*/fetch(s.url());"
        ),
    }.items()
] + [
    use(
        "variable imported",
        'import { api } from "./cfg.js";\n/*call*/fetch(api.url);',
        others={"cfg.js": 'const A = { url: "/api/a" };\nexport let api = A;\napi = { url: "/api/z" };'},
    ),
]


# The ways an object gets another name: what gives it, with ``{W}`` where that name is written, the name, and the
# other modules.
NAMES: dict[str, tuple[str, str, dict[str, str]]] = {
    "alias": ("const o = E;\n{W}", "o", {}),
    "either-branch": ("const o = globalThis.none ? {} : E;\n{W}", "o", {}),
    "fallback": ("const o = globalThis.none || E;\n{W}", "o", {}),
    "nullish": ("const o = globalThis.none ?? E;\n{W}", "o", {}),
    "comma": ("const o = (0, E);\n{W}", "o", {}),
    "var-of-a-block": ("if (!globalThis.none) {\n  var o = E;\n}\n{W}", "o", {}),
    "var-of-a-functions-block": (
        "function get() {\n  if (!globalThis.none) {\n    var o = E;\n  }\n{W}\n}\nget();",
        "o",
        {},
    ),
    "shared-by-case-clauses": ("switch (1) {\n  case 1:\n    let o = E;\n  case 2:\n{W}\n}", "o", {}),
    "awaited": ("const o = await E;\n{W}", "o", {}),
    "property": ("const box = { held: E };\n{W}", "box.held", {}),
    "shorthand": ("const box = { E };\n{W}", "box.E", {}),
    "destructured": ("const { held: o } = { held: E };\n{W}", "o", {}),
    "member-written": ("const box = {};\nbox.held = E;\n{W}", "box.held", {}),
    "member-of-this": (
        "class K {\n  constructor() {\n    this.held = E;\n  }\n  go() {\n{W}\n  }\n}\nnew K().go();",
        "this.held",
        {},
    ),
    "parameter": ("function get(o) {\n{W}\n}\nget(E);", "o", {}),
    "parameter-passed-on": ("function get(o) {\n{W}\n}\nconst outer = (i) => get(i);\nouter(E);", "o", {}),
    "parameter-default": ("function get(o = E) {\n{W}\n}\nget();", "o", {}),
    "arguments": ("function get(o) {\n{W}\n}\nget(E);", "arguments[0]", {}),
    "arguments-alias": ("function get(o) {\nconst x = arguments[0];\n{W}\n}\nget(E);", "x", {}),
    "renamed-import": ('import { E as o } from "./cfg.js";\n{W}', "o", {}),
    "namespace-import": ('import * as c from "./cfg.js";\n{W}', "c.E", {}),
    "default-import": ('import o from "./cfg.js";\n{W}', "o", {}),
    "renamed-export": (
        'import { held } from "./barrel.js";\n{W}',
        "held",
        {"barrel.js": 'export { E as held } from "./cfg.js";'},
    ),
    "exported-alias": (
        'import { held } from "./barrel.js";\n{W}',
        "held",
        {"barrel.js": 'import { E } from "./cfg.js";\nexport const held = E;'},
    ),
    "default-exported-object": (
        'import box from "./barrel.js";\n{W}',
        "box.held",
        {"barrel.js": 'import { E } from "./cfg.js";\nexport default { held: E };'},
    ),
    "dynamic-import": ('const { E: o } = await import("./cfg.js");\n{W}', "o", {}),
    "dynamic-namespace": ('const m = await import("./cfg.js");\n{W}', "m.E", {}),
}
# What writes the URL of the object going by ``{x}``.
NAMED_WRITES = {
    "handed": "patch({x});",
    "unknown-key": '{x}[["url"].join("")] = "/api/b";',
}
PATCH_FUNCTION = 'function patch(y) {\n  y.url = "/api/b";\n}\n'
NAMED_CFG = 'export const E = { url: "/api/a" };\nexport default E;'


def _names() -> list[Case]:
    return [
        use(
            f"named {name} {place}",
            f'{PATCH_FUNCTION}import {{ E }} from "./cfg.js";\n{setup.replace("{W}", write.replace("{x}", x))}\n'
            "/*call*/fetch(E.url);",
            others={"cfg.js": NAMED_CFG, **others},
        )
        for (name, (setup, x, others)), (place, write) in product(NAMES.items(), NAMED_WRITES.items())
    ]


# A namesake of ``E`` that something writes is another object.
NAMESAKES = [
    use(
        f"kept namesake-{place}",
        f'{PATCH_FUNCTION}import {{ E }} from "./cfg.js";\nimport "./other.js";\nconst o = E;\n/*call*/fetch(o.url);',
        others={
            "cfg.js": NAMED_CFG,
            "other.js": f'{PATCH_FUNCTION}function set() {{\n  const o = {{ url: "" }};\n  const E = o;\n  '
            f"{write.replace('{x}', 'E')}\n}}\nset();",
        },
    )
    for place, write in NAMED_WRITES.items()
]

# Writes the analysis does not see: the module of a computed `import()`, and a name published on the global object.
PUBLISHED = 'export const E = { url: "/api/a" };\nglobalThis.publishedByTheOracle = E;'
UNSEEN_NAMES = [
    use(
        f"limit {name}",
        'import { E } from "./cfg.js";\nimport "./patch.js";\n/*call*/fetch(E.url);',
        others={"cfg.js": cfg, "patch.js": patch},
    )
    for name, cfg, patch in (
        (
            "computed-import",
            NAMED_CFG,
            'const at = ["./cfg", "js"].join(".");\nconst m = await import(at);\nm.E.url = "/api/b";',
        ),
        ("published-on-the-global-object", PUBLISHED, 'globalThis.publishedByTheOracle.url = "/api/b";'),
    )
]


# A computed key that reads a member of its own object, which only the runtime's choice keeps from being read. Each
# entry is how the key is computed, and the statements it needs.
CIRCLES = {
    "choice": ("key()", "const key = () => (c ? a : d).name;"),
    "frozen": ("k.k", 'const k = { k: c ? a.method : "x" };'),
    "destructured": (
        "key()",
        'function key() {\n  if (c) {\n    const { name } = a;\n    return name;\n  }\n  return "x";\n}',
    ),
    "parameter": ("key(c ? a : d)", "const key = (o) => o.name;"),
    "two-objects": ("b.name", 'const b = { [c ? a.name : "y"]: 1, name: "x" };'),
}


def _circles() -> list[Case]:
    cases = []
    for name, (key, needs) in CIRCLES.items():
        for what, members, call in (
            ("method", f'[{key}]: "GET", method: "PUT", name: "x"', 'fetch("/api/c", a)'),
            ("method-first", f'method: "PUT", name: "x", [{key}]: "GET"', 'fetch("/api/c", a)'),
            ("url", f'[{key}]: "/api/x", name: "/api/y"', "fetch(a.name)"),
        ):
            make = "Object.freeze" if name == "frozen" else ""
            body = (
                f'const c = globalThis.unset;\nconst d = {{ name: "x" }};\n{needs}\n'
                f"const a = {make}({{ {members} }});\n/*call*/{call};"
            )
            cases.append(use(f"circle {name} {what}", body))
    return cases


# Values that take their value from each other, in a loop the runtime walks: each name is given what another holds, a
# member of it, or an object that holds it, and a write is made on what one of them holds. A tuple is a choice by a flag
# of the step, `(flag, then, else)`. Every program is written twice, the second with each choice the other way round,
# which the runtime reads alike and the analysis in another order: both must give the same method.
_NAMES = ("a", "b", "x")
_VALUES = (*_NAMES, *(f"{name}?.k" for name in _NAMES), "{ k: q }", "{ k: a }", "{ k: x }", "{}", "{ x: 1 }")
_TARGETS = (*_NAMES, "a?.k", "x?.k")


type _Choice = str | tuple[str, _Choice, _Choice]


def _choice(pick: random.Random, depth: int) -> _Choice:
    if depth > 1 or pick.random() < 0.45:
        return pick.choice(_VALUES)
    return (pick.choice((*_NAMES, "d")), _choice(pick, depth + 1), _choice(pick, depth + 1))


def _written_choice(value: _Choice, flipped: bool) -> str:
    if isinstance(value, str):
        return value
    flag, then, other = value
    first, second = (other, then) if flipped else (then, other)
    test = f"!s.{flag}" if flipped else f"s.{flag}"
    return f"({test} ? {_written_choice(first, flipped)} : {_written_choice(second, flipped)})"


def _value_circles() -> list[Case]:
    # A write that was missed: `x.k` was read before `x` was whole.
    missed = (
        "reviewed",
        "{}, { x: 1 }, {}",
        (("a", "b", "x?.k"), ("b", "x", ("d", "a", "{ k: q }")), ("x", "b", "{}")),
        "a",
    )
    programs: list[tuple[str, str, tuple[_Choice, ...], str]] = [missed]
    pick = random.Random(7)
    for number in range(48):
        steps = ", ".join(
            "{ " + ", ".join(f"{flag}: 1" for flag in (*_NAMES, "d") if pick.random() < 0.4) + " }" for _ in range(3)
        )
        values = tuple(_choice(pick, 0) for _ in _NAMES)
        programs.append((str(number), steps, values, pick.choice(_TARGETS)))
    cases = []
    for name, steps, values, target in programs:
        for flipped in (False, True):
            declared = "".join(
                f"  var {n} = {_written_choice(value, flipped)};\n" for n, value in zip(_NAMES, values, strict=True)
            )
            body = (
                f'const steps = [{steps}];\nconst q = {{ method: "GET" }};\nfor (const s of steps) {{\n{declared}}}\n'
                f'({target} || {{}}).method = "PUT";\n/*call*/fetch("/q", q);'
            )
            cases.append(use(f"circle value {name}{' flipped' if flipped else ''}", body))
    return cases


# Entries that take each other in a loop the runtime walks, written twice as the values above are.
_ENTRY_VALUES = (
    *(f"{name}?.[key]" for name in _NAMES),
    *(f"{name}?.k" for name in _NAMES),
    "presets[key]",
    "presets",
    "{ k: a }",
    "{}",
)


# The random program where the reply depended on the order of the writes while what was read inside a circle was kept
# for the next question.
_KEPT_IN_A_CIRCLE = (
    "const presets = { save: { save: { k: { save: {} }, save: { k: {} } }, k: { save: {} } }, load: { k: {} } };\n"
    'const key = ["sa", "ve"].join("");\nconst steps = [{ a: 1, b: 1, d: 1 }, { a: 1, b: 1 }, {}];\n'
    "for (const s of steps) {\n  var a = (s.a ? presets[key] : y?.save);\n  var b = (s.b ? b?.k : a?.[key]);\n"
    "  var x = y?.[key];\n  var y = (s.d ? b?.save : b?.save);\n}\n"
)


def _entry_circles() -> list[Case]:
    pick = random.Random(11)
    writes = ['(b || {}).method = "PUT";\n', '(y || {}).method = "PUT";\n']
    cases = [
        use(
            f"circle value entry kept{' flipped' if flipped else ''}",
            _KEPT_IN_A_CIRCLE
            + "".join(writes[::-1] if flipped else writes)
            + '/*call*/fetch("/q", { ...presets.save.save.save });',
        )
        for flipped in (False, True)
    ]
    for number in range(48):
        steps = ", ".join(
            "{ " + ", ".join(f"{flag}: 1" for flag in (*_NAMES, "d") if pick.random() < 0.4) + " }" for _ in range(3)
        )
        values = []
        for _ in _NAMES:
            flag, first, second = pick.choice((*_NAMES, "d")), pick.choice(_ENTRY_VALUES), pick.choice(_ENTRY_VALUES)
            values.append((flag, first, second) if pick.random() < 0.5 else first)
        target = pick.choice(_TARGETS)
        read = pick.choice(("presets.save", "presets.save.k"))
        for flipped in (False, True):
            declared = "".join(
                f"  var {n} = {_written_choice(value, flipped)};\n" for n, value in zip(_NAMES, values, strict=True)
            )
            body = (
                "const presets = { save: { save: { k: {} }, k: {} }, load: { k: {} } };\n"
                f'const key = ["sa", "ve"].join("");\nconst steps = [{steps}];\nfor (const s of steps) {{\n'
                f"{declared}}}\n"
                f'({target} || {{}}).method = "PUT";\n/*call*/fetch("/q", {{ ...{read} }});'
            )
            cases.append(use(f"circle value entry {number}{' flipped' if flipped else ''}", body))
    return cases


def cases() -> list[Case]:
    named = [*_names(), *(replace(case, kept=True) for case in NAMESAKES), *UNSEEN_NAMES]
    return [
        *_table(),
        *OTHER_WRITES,
        *PARAMS,
        *PARAMS_READ_FIRST,
        *PARAMS_READ_LATE,
        *VARIABLES,
        *CHOSEN,
        *SCRIPTS,
        *_circles(),
        *_value_circles(),
        *_entry_circles(),
        *CLIENT_CALLS,
        *EXPORT_CASES,
        *FROZEN_WRITES,
        *ARGUMENT_WRITES,
        *OTHER_NAMES,
        *ENTRY_WRITES,
        *LIMITS,
        *named,
        *KEPT,
        *_url_helpers(),
        *_instance_calls(),
        *_instance_shapes(),
        *[kept(f"reached-fetch {name}", body) for name, body in REACHED_FETCH.items()],
    ]


FALSE_ROW = "a row for a request that does not happen"
SILENT = "a request with neither a row nor a diagnostic at the call"
NOT_KEPT = "a kept case without exactly its rows"


def expected_violations() -> list[tuple[str, str, list[str]]]:
    """``(kind, cause, case names)``, one group per cause, so that the fix of a cause removes exactly its group."""
    return [
        (
            FALSE_ROW,
            (
                "limit: a write through a container, a return value, a class, a destructured parameter, a callback or "
                "a variable assigned later is not followed"
            ),
            [case.name for case in LIMITS if case.name not in ("limit eval", "limit replaced-global-fetch")],
        ),
        (FALSE_ROW, "limit: a write by `eval` is not read", ["limit eval"]),
        (
            FALSE_ROW,
            "limit: a name is not taken to hold an entry where what gives it one is declared after it",
            ["circle value entry 11", "circle value entry 11 flipped"],
        ),
        (
            FALSE_ROW,
            "limit: a literal chosen among others is not taken to keep an entry",
            ["circle value entry 32", "circle value entry 32 flipped"],
        ),
        (
            FALSE_ROW,
            "limit: a write through a computed `import()` or a name published on the global object is not followed",
            [case.name for case in UNSEEN_NAMES],
        ),
        (FALSE_ROW, "limit: a replaced global `fetch` is still read as `fetch`", ["limit replaced-global-fetch"]),
    ]


DRIVER = """\
const { pathToFileURL } = require("node:url");
let input = "";
process.stdin.on("data", (chunk) => (input += chunk));
process.stdin.on("end", async () => {
  const requests = {};
  const errors = {};
  let made;
  let running;
  // A case that does not await what it calls.
  process.on("unhandledRejection", (error) => (errors[running] = String(error)));
  Object.defineProperty(globalThis, "localStorage", { value: { getItem: () => "t" }, configurable: true });
  // As a browser makes one of a path on its own site, which Node's refuses.
  globalThis.Request = class Request {
    constructor(input, init) {
      this.url = String(input);
      this.method = init?.method;
    }
  };
  const stub = async (url, init) => {
    if (url instanceof Request) [url, init] = [url.url, { method: init?.method ?? url.method }];
    // As `fetch` normalises a method.
    const method = String(init?.method ?? "GET");
    const upper = method.toUpperCase();
    made.push([["DELETE", "GET", "HEAD", "OPTIONS", "POST", "PUT"].includes(upper) ? upper : method, String(url)]);
    return { json: async () => ({}) };
  };
  for (const [id, file] of JSON.parse(input)) {
    made = requests[id] = [];
    running = id;
    globalThis.fetch = stub;
    try {
      await import(pathToFileURL(file).href);
    } catch (error) {
      errors[id] = String(error);
    }
    await new Promise((done) => setTimeout(done, 0));
  }
  process.stdout.write(JSON.stringify({ requests, errors }));
});
"""


@dataclass
class Result:
    cases: list[Case]
    violations: dict[str, str]
    shown: dict[str, str]
    errors: dict[str, str]
    requested: set[str]
    methods: dict[str, list[str]]


@dataclass(frozen=True)
class Row:
    line: tuple[str, int]
    method: str
    parts: tuple[dict[str, Any], ...]

    @property
    def url(self) -> str:
        return "".join(p["text"] if "text" in p else "{" + p["expr"] + "}" for p in self.parts)

    def may_be(self, url: str) -> bool:
        pattern = "".join(re.escape(p["text"]) if "text" in p else "[^?#]*" for p in self.parts)
        return re.fullmatch(pattern, url) is not None


def _marked(case: Case) -> tuple[str, int]:
    found = [
        (name, number)
        for name, text in case.files.items()
        for number, line in enumerate(text.split("\n"), 1)
        if CALL in line
    ]
    assert len(found) == 1, (case.name, found)
    return found[0]


def _violation(
    case: Case, requests: set[tuple[str, str]], rows: list[Row], problems: list[Problem | Said]
) -> str | None:
    requests = {(method, url) for method, url in requests if method not in case.aside}
    if case.kept:
        exact = {(row.method, row.url) for row in rows} == requests
        said = [p for p in problems if "(client_reference_not_called)" not in p.message]
        return None if exact and not said else NOT_KEPT
    unknown = {(p.file, p.line) for p in problems if p.kind == "unresolved_http_method"}

    def is_request(row: Row, method: str, url: str) -> bool:
        return (row.method == method or (row.method == "UNKNOWN" and row.line in unknown)) and row.may_be(url)

    if any(not any(is_request(row, *request) for request in requests) for row in rows):
        return FALSE_ROW
    file, line = _marked(case)
    if any(p.is_diagnostic and p.file == file and p.line == line for p in problems):
        return None
    if any(not any(is_request(row, *request) for row in rows) for request in requests):
        return SILENT
    return None


def tree(table: list[Case], library: dict[str, str] = LIBRARY) -> dict[str, str]:
    """The oracle's repository: the library, and one directory per case."""
    files = dict(library)
    for number, case in enumerate(table):
        files.update({f"cases/c{number}/{name}": text for name, text in case.files.items()})
    return files


def run_cases(root: Path, repo: Path, table: list[Case], toolchain: ts_bridge.Toolchain) -> dict[str, Any]:
    """What the runtime does with each case of ``tree(table)`` written to ``repo``: its ``requests`` and ``errors``,
    by ``c<number>``.
    """
    driver = root / "driver.cjs"
    driver.write_text(DRIVER, encoding="utf-8")
    entries = [
        (
            f"c{number}",
            str(repo / "frontend" / "cases" / f"c{number}" / ("use.ts" if "use.ts" in case.files else "use.js")),
        )
        for number, case in enumerate(table)
    ]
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
    return json.loads(proc.stdout)


def judge(
    table: list[Case], calls: list[dict[str, Any]], found: Sequence[Problem | Said], ran: dict[str, Any]
) -> Result:
    """Each case's rows and problems, of the scan's ``calls`` and ``found``, against what ``run_cases`` ran."""

    def local(path: str) -> tuple[str, str]:
        """``(c7, use.js)`` of ``frontend/cases/c7/use.js``; empty outside the cases."""
        parts = path.split("/")
        return (parts[2], parts[3]) if parts[1] == "cases" else ("", "")

    def line_of(path: str, line: int) -> str:
        key, name = local(path)
        return table[int(key[1:])].files[name].split("\n")[line - 1]

    assert not verify.call_site_problems([call for call in calls if local(call["file"])[0]], line_of)
    rows: dict[str, list[Row]] = {}
    for call in calls:
        key, name = local(call["file"])
        rows.setdefault(key, []).extend(
            Row((name, call["line"]), call["method"], tuple(url["parts"])) for url in call["urls"]
        )
    problems: dict[str, list[Problem | Said]] = {}
    for problem in found:
        key, name = local(problem.file or "frontend/-")
        problems.setdefault(key, []).append(replace(problem, file=name))

    violations: dict[str, str] = {}
    shown: dict[str, str] = {}
    errors: dict[str, str] = {}
    requested: set[str] = set()
    for number, case in enumerate(table):
        key = f"c{number}"
        requests = {(method, url) for method, url in ran["requests"][key]}
        if requests:
            requested.add(case.name)
        if key in ran["errors"]:
            errors[case.name] = ran["errors"][key]
        kind = _violation(case, requests, rows.get(key, []), problems.get(key, []))
        if kind is None:
            continue
        violations[case.name] = kind
        shown[case.name] = "".join(
            [f"--- {key}/{name}\n{text}" for name, text in case.files.items()]
            + [f"requests: {sorted(requests)}\n"]
            + [f"row {row.line}: {row.method} {row.url}\n" for row in rows.get(key, [])]
            + [f"{p.kind} {p.file}:{p.line} {p.message}\n" for p in problems.get(key, [])]
        )
    methods = {case.name: sorted(row.method for row in rows.get(f"c{n}", [])) for n, case in enumerate(table)}
    return Result(table, violations, shown, errors, requested, methods)


def run_oracle(root: Path, toolchain: ts_bridge.Toolchain) -> Result:
    table = cases()
    assert len({case.name for case in table}) == len(table)
    repo = git_init(root / "repo")
    write_tree(repo, tree(table))
    scan = route_map.scan_frontend(repo, replace(JS_FRONTEND, clients=CLIENTS), toolchain)
    assert isinstance(scan, route_map.FrontendScan), scan
    return judge(table, scan.calls, scan.problems, run_cases(root, repo, table, toolchain))


def test_rows_agree_with_the_runtime(
    typescript_toolchain: ts_bridge.Toolchain, tmp_path_factory: pytest.TempPathFactory
) -> None:
    result = run_oracle(tmp_path_factory.mktemp("value-oracle"), typescript_toolchain)
    # An export that was never defined throws where it is called; any other error is a broken case.
    broken = {name: error for name, error in result.errors.items() if not error.startswith("TypeError")}
    assert not broken
    wrong = [case.name for case in result.cases if case.requests != (case.name in result.requested)]
    assert not wrong, f"the runtime does not request what the case says: {wrong}"
    uneven = [
        name
        for name, methods in result.methods.items()
        if name.startswith("circle value ") and methods != result.methods.get(name.removesuffix(" flipped"))
    ]
    assert not uneven, f"the reply depends on how a circle is written: {uneven}"
    listed = [(name, kind) for kind, _, names in expected_violations() for name in names]
    expected = dict(listed)
    assert len(expected) == len(listed), "a case is listed under two causes"
    new = {name: kind for name, kind in result.violations.items() if expected.get(name) != kind}
    gone = sorted(set(expected) - set(result.violations))
    shown = "\n".join(f"{name}: {kind}\n{result.shown[name]}" for name, kind in list(new.items())[:12])
    assert not new, (
        f"{len(gone)} expected but gone, take them off the list: {gone}\n"
        f"{len(new)} new violations: {sorted(new)}\n{shown}"
    )
    assert not gone, (
        f"{len(gone)} expected but gone, take them off the list: {gone}\n"
        f"{len(new)} new violations: {sorted(new)}\n{shown}"
    )


# A maker that takes apart what it is given: (the maker's parameters and body around the client, the key under which
# the pattern takes the defaults; None: the rest, so they are given beside the other options).
_TAKEN_APART = {
    "named": ("({ baseUrl, defaults }D) => CLIENT", "defaults"),
    "renamed": ("({ baseUrl, init: defaults }D) => CLIENT", "init"),
    "named-with-its-own-default": ("({ baseUrl, defaults = {} }D) => CLIENT", "defaults"),
    "rest": ("({ baseUrl, ...defaults }D) => CLIENT", None),
    "named-in-the-body": ("(options D) => { const { baseUrl, init: defaults } = options; return CLIENT; }", "init"),
    "defaulted-in-the-body": (
        "(options D) => { const { baseUrl, init: defaults = {} } = options; return CLIENT; }",
        "init",
    ),
    "rest-in-the-body": ("(options D) => { const { baseUrl, ...defaults } = options; return CLIENT; }", None),
}
_SPREADS = {
    "first": "(path, init) => fetch(path, { ...defaults, ...init })",
    "last": "(path, init) => fetch(path, { ...init, ...defaults })",
    "as-a-default": "(path, init = defaults) => fetch(path, init)",
}
_HARMLESS = "{ credentials: 'include' }"
_FORCING = "{ method: 'PUT' }"


def _given(key: str | None, init: str | None) -> str:
    """The argument a maker is called with, to give ``init`` to a pattern that takes it under ``key``."""
    if init is None:
        return "{ baseUrl: '' }"
    return f"{{ baseUrl: '', {key}: {init} }}" if key else f"{{ baseUrl: '', {init[1:-1]} }}"


def _maker_cases() -> list[tuple[str, str, bool]]:
    """(name, the client module, whether nothing it is given names a method)."""
    out = []
    for (pattern, (maker, key)), default, (order, client) in product(
        _TAKEN_APART.items(), ("", " = {}"), _SPREADS.items()
    ):
        written = maker.replace(" D", default).replace("D", default).replace("CLIENT", client)
        arguments = {
            "harmless": ("", _given(key, _HARMLESS)),
            "put": ("", _given(key, _FORCING)),
            "missing": ("", _given(key, None)),
            "a-harmless-const": (f"const given = {_given(key, _HARMLESS)};\n", "given"),
            "a-put-const": (f"const given = {_given(key, _FORCING)};\n", "given"),
        }
        if default:
            arguments["nothing"] = ("", "")
        for argument, (head, passed) in arguments.items():
            name = f"{pattern} {default.strip() or 'no default'} {order} {argument}"
            module = f"{head}const createClient = {written};\nexport const api = createClient({passed});"
            out.append((name, module, "put" not in argument))
    return out


_HELPED = {
    "an-optional-argument-left-out": (
        "const mk = (extra) => ({ credentials: 'include', ...extra });\n"
        "export const api = (path, init) => fetch(path, { ...mk(), ...init });"
    ),
    "a-second-object-left-out": (
        "const merge = (a, b) => ({ ...a, ...b });\n"
        "export const api = (path, init) => fetch(path, { ...merge({ credentials: 'include' }), ...init });"
    ),
    "a-default-made-without-it": (
        "const mk = (extra) => ({ credentials: 'include', ...extra });\n"
        "export const api = (path, init = mk()) => fetch(path, init);"
    ),
}


_REST_OF_GIVEN = "const c = ({ ...d } = {}) => (path, init) => fetch(path, { ...d, ...init });\n"
# (name, client module, whether nothing names a method)
_OTHER_GIVEN = [
    (
        "a const written after it is made",
        f"const given = {{}};\ngiven.method = 'PUT';\n{_REST_OF_GIVEN}export const api = c(given);",
        False,
    ),
    ("a spread argument", f"const given = {_FORCING};\n{_REST_OF_GIVEN}export const api = c({{ ...given }});", False),
    (
        "one of two makers",
        f"{_REST_OF_GIVEN}export const api = c({_FORCING});\nexport const other = c({_HARMLESS});",
        False,
    ),
] + [
    (
        f"a helper's rest of {given}",
        (
            f"const cfg = {{ o: {_HARMLESS} }};\nconst strip = ({{ token, ...rest }} = {{}}) => rest;\n"
            f"export const api = (path, init) => fetch(path, {{ ...strip({given}), ...init }});"
        ),
        True,
    )
    for given in (_HARMLESS, "cfg.o")
]
# A rest of the client's own third parameter holds what a caller passes there, which its default does not say.
_OWN_THIRD = "export const api = (path, init, { x, ...d } = {}) => fetch(path, { ...d, ...init });"


def _assert_methods_sent(
    toolchain: ts_bridge.Toolchain, tmp_path: Path, table: list[Case], written: list[tuple[str, str, bool]]
) -> None:
    """Judge each case's ``api`` as a configured client by the methods the runtime sends: a row says the method or
    ``UNKNOWN`` with its limitation, and ``UNKNOWN`` is allowed only where the case is not marked exact.
    """
    repo = git_init(tmp_path / "repo")
    write_tree(repo, tree(table))
    clients = tuple(
        ClientSpec(kind="call", module=f"frontend/cases/c{n}/api.js", export="api", url_arg=0, init_arg=1)
        for n in range(len(table))
    )
    scan = route_map.scan_frontend(repo, replace(JS_FRONTEND, clients=clients), toolchain)
    assert isinstance(scan, route_map.FrontendScan), scan
    ran = run_cases(tmp_path, repo, table, toolchain)
    assert not ran["errors"]
    said = {(p.file, p.line) for p in scan.problems if p.kind == "unresolved_http_method"}
    rows: dict[str, list[Any]] = {}
    for call in scan.calls:
        rows.setdefault(call["file"], []).extend((url["parts"], call["method"], call["line"]) for url in call["urls"])
    wrong, lost = list[str](), list[str]()
    for n, (name, _, exact) in enumerate(written):
        file = f"frontend/cases/c{n}/use.js"
        stated = {
            Row(("", line), method, tuple(parts)).url: (method, line) for parts, method, line in rows.get(file, [])
        }
        for method, url in ran["requests"][f"c{n}"]:
            answered, line = stated.get(url, ("no row", 0))
            if answered == method:
                continue
            if answered != "UNKNOWN" or (file, line) not in said:
                wrong.append(f"{name}: {url} is {answered}, sends {method}")
            elif exact:
                lost.append(f"{name}: {url} sends {method}")
    assert not [p for p in scan.problems if p.kind == "analysis_failed"]
    assert not wrong, "\n".join([str(len(wrong)), *wrong[:40]])
    assert not lost, "\n".join([str(len(lost)), *lost[:60]])


def test_what_a_maker_is_given_and_taken_apart_is_read(
    typescript_toolchain: ts_bridge.Toolchain, tmp_path: Path
) -> None:
    """No method is stated that the runtime does not send, and a maker given none keeps its caller's."""
    written = _maker_cases() + [(name, module, True) for name, module in _HELPED.items()] + _OTHER_GIVEN
    body = "import { api } from './api.js';\napi('/a');\napi('/b', { method: 'DELETE' });"
    table = [Case(name, {"api.js": esm(module), "use.js": esm(body)}) for name, module, _ in written]
    third = f"import {{ api }} from './api.js';\napi('/a', undefined, {_FORCING});"
    written.append(("the client's own third parameter", _OWN_THIRD, False))
    table.append(Case(written[-1][0], {"api.js": esm(_OWN_THIRD), "use.js": esm(third)}))
    _assert_methods_sent(typescript_toolchain, tmp_path, table, written)


# What a helper's second parameter defaults to, and what a call passes for it (None: nothing).
_SECOND_DEFAULTS = ("", " = { method: 'PUT' }", " = { credentials: 'include' }")
_SECOND_ARGUMENTS = (None, "undefined", "void 0", "null", _HARMLESS, _FORCING)
# How the helper spreads the two.
_MERGES = {
    "second-last": "({{ ...init, ...extra }})",
    "second-first": "({{ ...extra, ...init }})",
    "assigned": "Object.assign({{}}, init, extra)",
    "or-empty": "({{ ...init, ...(extra || {{}}) }})",
}

_WRITTEN = "(init, extra = {}) => {\n  extra = { method: 'PUT' };\n  return { ...init, ...extra };\n}"
_MEMBER_WRITTEN = "(init, extra = {}) => {\n  extra.method = 'PUT';\n  return { ...init, ...extra };\n}"
# (name, the helper, what it is called with, whether the method is stated)
_OTHER_SECONDS = [
    *(
        (name, helper, passed, False)
        for name, helper in (("written", _WRITTEN), ("with a member written", _MEMBER_WRITTEN))
        for passed in ("init", "init, {}")
    ),
    ("that is a rest", "(init, ...extra) => ({ ...init, ...extra })", "init", True),
    ("that is a rest given a method", "(init, ...extra) => ({ ...init, ...extra })", f"init, {_FORCING}", True),
    ("defaulting to the one before", "(init, base = {}, extra = base) => ({ ...init, ...extra })", "init", True),
    (
        "defaulting to the one before",
        "(init, base = {}, extra = base) => ({ ...init, ...extra })",
        f"init, {_FORCING}",
        False,
    ),
    ("defaulting to the init", "(init, extra = init) => ({ ...extra })", "init", True),
    ("defaulting to a const", f"(init, extra = D) => ({{ ...init, ...extra }}), D = {_HARMLESS}", "init", True),
    (
        "defaulting to a const of a method",
        f"(init, extra = D) => ({{ ...init, ...extra }}), D = {_FORCING}",
        "init",
        False,
    ),
    ("filled by a spread argument", "(init, extra = {}) => ({ ...init, ...extra })", f"init, ...[{_FORCING}]", False),
]


def test_an_argument_a_helper_is_not_given_spreads_its_default_or_nothing(
    typescript_toolchain: ts_bridge.Toolchain, tmp_path: Path
) -> None:
    """A helper that copies the caller's init keeps its method where the second argument names none."""
    written = []
    for (merge, returned), default, argument in product(_MERGES.items(), _SECOND_DEFAULTS, _SECOND_ARGUMENTS):
        passed = "init" if argument is None else f"init, {argument}"
        module = (
            f"const withDefaults = (init, extra{default}) => {returned.format()};\n"
            f"export const api = (path, init) => fetch(path, withDefaults({passed}));"
        )
        held = default if argument in (None, "undefined", "void 0") else argument
        written.append(
            (f"{merge} {default.strip() or 'no default'} {argument or 'omitted'}", module, "PUT" not in held)
        )
    written += [
        (
            f"a second parameter {name}, {passed}",
            f"const withDefaults = {helper};\nexport const api = (path, init) => fetch(path, withDefaults({passed}));",
            exact,
        )
        for name, helper, passed, exact in _OTHER_SECONDS
    ]
    body = "import { api } from './api.js';\napi('/a');\napi('/b', { method: 'DELETE' });"
    table = [Case(name, {"api.js": esm(module), "use.js": esm(body)}) for name, module, _ in written]
    _assert_methods_sent(typescript_toolchain, tmp_path, table, written)


# A member replaced after its object is made. {T} is the member that is read, {O} the object that has it.
_FIRST = "{ credentials: 'include' }"
_REPLACEMENTS = {
    "harmless": "{ credentials: 'omit' }",
    "post": "{ method: 'POST' }",
    "unseen": 'JSON.parse(\'{"method":"POST"}\')',
    "self-post": "{ ...{T}, method: 'POST' }",
    "self": "{ ...{T}, cache: 'no-store' }",
}
# Replacements after which a request is what it was: its row must stay.
_HARMLESS_REPLACEMENTS = ("harmless", "self")
_URL_REPLACEMENTS = {"url": "{ url: '/b' }", "self-url": "{ ...{T}, url: '/b' }"}
_PLAIN_WRITE = "{O}.init = V;"
# (where the write is, what writes)
_REPLACING = {
    "in-the-function": ("function", _PLAIN_WRITE),
    "under-a-condition": ("function", "if (flag) " + _PLAIN_WRITE),
    "at-the-top": ("top", _PLAIN_WRITE),
    "in-another-file": ("other", _PLAIN_WRITE),
    "in-a-setter": ("setter", _PLAIN_WRITE),
    "by-object-assign": ("function", "Object.assign({O}, { init: V });"),
}
# (statements before the request, the parameters of the function that makes it, the expression it spreads)
_MEMBER_READS = {
    "spread": ("", "", "{T}"),
    "destructured": ("const { init: held } = {O};\n  ", "", "held"),
    "assigned": ("", "", "Object.assign({}, {T})"),
    "default": ("", "given = {T}", "given"),
}
# (the request, {X} what is read; the request's own init beside it)
_READERS = {
    "fetch": "fetch('/a', { ...{X}, headers: {} })",
    "wrapper": "fetch(url, { ...{X}, ...init })",
    "axios": "axios.request({ url: '/a', ...{X} })",
    "options": "send({ url: '/a', ...{X} })",
}


def _replaced_case(owner: str, read: str, write: str, value: str, reader: str) -> tuple[str, Case]:
    """(name, the case): ``reader`` reads the member ``init`` of ``owner`` after ``write`` gave it ``value``."""
    before, parameters, held = _MEMBER_READS[read]
    where, statement = _REPLACING[write]

    def filled(text: str) -> str:
        return text.replace("{T}", f"{owner}.init").replace("{O}", owner)

    written = filled(statement.replace("V", filled({**_REPLACEMENTS, **_URL_REPLACEMENTS}[value])))
    cfg = f"export const req = {{ init: {_FIRST}, a: {{ init: {_FIRST} }} }};\n"
    cfg += written + "\n" if where == "top" else ""
    cfg += f"export const setup = () => {{ {written if where == 'setter' else ''} }};"
    head = "import { req, setup } from './cfg.js';\nconst flag = true;\n"
    head += "import './write.js';\n" if where == "other" else ""
    prelude = "setup();\n  " + (written + "\n  " if where == "function" else "") + filled(before)
    request = _READERS[reader].replace("{X}", filled(held))
    others = {"cfg.js": cfg}
    if where == "other":
        others["write.js"] = f"import {{ req }} from './cfg.js';\n{written}"
    if reader == "wrapper":
        signature = f"url, {filled(parameters)}" if parameters else "url, init"
        if parameters:
            request = "fetch(url, given)"
        others["api.js"] = f"{head}export function api({signature}) {{\n  {prelude}return {request};\n}}"
        body = "import { api } from './api.js';\n/*call*/api('/a');"
    else:
        imports = {"axios": "import axios from 'axios';\n", "options": "import { send } from '../../lib/send.js';\n"}
        body = (
            f"{imports.get(reader, '')}{head}function run({filled(parameters)}) {{\n"
            f"  {prelude}/*call*/{request};\n}}\nrun();"
        )
    name = f"{owner} {read} {write} {value} {reader}"
    case = use(name, body, others=others)
    # A plain function's parameter is whatever its callers pass.
    unread = read == "default" and reader != "wrapper"
    return name, replace(case, kept=value in _HARMLESS_REPLACEMENTS and not unread)


# Other shapes of a replacement: (statements after `req` is made, the expression spread, whether the harmless value's
# row must stay). V: the value written.
_OTHER_REPLACED = {
    "the-object-replaced": ("req.a = { init: V };", "req.a.init", True),
    "the-object-replaced-and-then-written": (
        f"const n = {{ init: {_FIRST} }};\nreq.a = n;\nn.init = V;",
        "req.a.init",
        True,
    ),
    "the-object-spread-into-itself": ("req.a = { ...req.a, x: 1 };\nreq.a.init = V;", "req.a.init", True),
    "the-object-replaced-by-a-spread": ("const n = { init: V };\nreq.a = { ...n };", "req.a.init", True),
    "the-object-held-by-a-variable-assigned-again": (
        f"let o = {{ init: {_FIRST} }};\no = {{ init: V }};",
        "o.init",
        False,
    ),
    "members-given-each-other": ("req.a = req.init;\nreq.init = req.a;\nreq.a = V;", "req.init", True),
    "given-itself": ("req.init = req.init || {};\nreq.init = V;", "req.init", True),
    "a-member-made-by-its-own": ("req.a = req.a.init;\nreq.a = { init: V };", "req.a.init", False),
    "a-computed-literal-key": ("req['init'] = V;", "req.init", True),
    "through-a-parameter": ("function set(o) { o.init = V; }\nset(req);", "req.init", True),
    "deleted-and-written": ("delete req.init;\nreq.init = V;", "req.init", True),
    "destructured-into": ("[req.init] = [V];", "req.init", False),
    "reflect-set": ("Reflect.set(req, 'init', V);", "req.init", True),
    "an-object-assigned-onto-it": ("const from = { init: V };\nObject.assign(req, from);", "req.init", False),
    "copied-onto-another": ("req.init = V;\nconst t = {};\nObject.assign(t, req.init);", "t", True),
    "a-method-written-on-what-is-written": ("const w = {};\nreq.init = w;\nObject.assign(w, V);", "req.init", True),
    "on-what-a-call-hands-back": (
        "const get = () => req;\nget().init = { ...get().init, ...V };",
        "req.init",
        True,
    ),
    "through-a-loop-over-a-written-out-array": ("for (const o of [req]) o.init = V;", "req.init", True),
    "through-a-callback-over-a-written-out-array": ("[req].forEach((o) => { o.init = V; });", "req.init", True),
    "the-name-written-on-other-objects": (
        (
            "class B { set(x) { this.init = x; } }\nnew B().set({ method: 'POST' });\n"
            "const other = { init: {} };\nother.init = { method: 'POST' };"
        ),
        "req.init",
        True,
    ),
    "in-a-class-by-this": (
        (
            f"class A {{ defaults = {{ init: {_FIRST} }}; use() {{ this.defaults.init = V; }} }}\n"
            "const a = new A();\na.use();"
        ),
        "a.defaults.init",
        False,
    ),
}


def _after(statements: str, read: str) -> str:
    return f"{statements}/*call*/fetch('/a', {{ ...{read}, headers: {{}} }});"


def _through_class(before: str, read: str, write: str = "this.options.init = v;") -> str:
    request = _after(f"{before} ", read)
    return (
        f"class Api {{ options = {{ init: {_FIRST} }}; set(v) {{ {write} }} get() {{ {request} }} }}\n"
        "const api = new Api();\napi.set(V);\napi.get();"
    )


_SECOND_CONFIG = f"const cfg = {{ init: {_FIRST} }};\ncfg.init = V;\n"
_SECOND_STORE = f"const store = {{ cfg: {{ init: {_FIRST} }} }};\nstore.cfg = {{ init: V }};\n"


# A member that is replaced, read through a second name of its object, a copy or a factory: (the program, whether the
# harmless value's row must stay). V: the value written.
_SECOND_NAMES = {
    "an-alias-of-a-field": (_through_class("const o = this.options;", "o.init"), False),
    "an-alias-of-an-alias": (_through_class("const a = this.options; const o = a;", "o.init"), False),
    "a-pattern": (_through_class("const { options } = this;", "options.init"), False),
    "a-renaming-pattern": (_through_class("const { options: o } = this;", "o.init"), False),
    "an-alias-of-a-field-replaced-whole": (
        _through_class("const o = this.options;", "o.init", "this.options = { init: v };"),
        False,
    ),
    "a-copy-of-a-field": (_through_class("const c = { ...this.options };", "c.init"), False),
    "a-copy": (_after(_SECOND_CONFIG + "const c = { ...cfg };\n", "c.init"), False),
    "a-copy-of-a-copy": (_after(_SECOND_CONFIG + "const b = { ...cfg };\nconst c = { ...b };\n", "c.init"), False),
    "a-copy-in-a-literal": (_after(_SECOND_CONFIG + "const c = { a: { ...cfg } };\n", "c.a.init"), False),
    "a-rest": (_after(_SECOND_CONFIG + "const { ...c } = cfg;\n", "c.init"), False),
    "a-copy-that-writes-the-member-over": (
        _after(_SECOND_CONFIG + f"const c = {{ ...cfg, init: {_FIRST} }};\n", "c.init"),
        True,
    ),
    "a-copy-the-parameter-may-write-over": (
        f"const get = (p) => {{ const c = {{ init: {_FIRST}, ...p }}; "
        + _after("", "c.init")
        + " };\nget({ init: V });",
        False,
    ),
    "a-factory": (
        _after(
            "function make() { const c = { init: {} }; c.init = { ...c.init, ...V }; return c; }\nconst c = make();\n",
            "c.init",
        ),
        False,
    ),
    "a-factory-of-a-copy": (
        _after(_SECOND_CONFIG + "function make() { return { ...cfg }; }\nconst c = make();\n", "c.init"),
        False,
    ),
    "a-factory-result-replaced-where-it-is-kept": (
        _after(
            f"function make() {{ return {{ init: {_FIRST} }}; }}\nconst box = {{ cfg: make() }};\n"
            "box.cfg = { init: V };\nconst c = box.cfg;\n",
            "c.init",
        ),
        False,
    ),
    "handed-back-by-a-call": (_after(_SECOND_STORE + "const get = () => store.cfg;\n", "get().init"), False),
    "held-from-a-call": (_after(_SECOND_STORE + "const get = () => store.cfg;\nconst c = get();\n", "c.init"), False),
    "a-call-that-hands-back-or-makes": (
        _after(
            "const shared = {};\nfunction build(f) { return f ? shared : V; }\nconst cfg = { req: {} };\n"
            "cfg.req = build(false);\n",
            "cfg.req",
        ),
        False,
    ),
    "a-call-that-hands-back-or-makes-an-object": (
        _after(
            "const shared = { init: {} };\nfunction build(f) { return f ? shared : { init: V }; }\n"
            "const c = build(false);\n",
            "c.init",
        ),
        False,
    ),
    "a-call-copied-onto-a-member": (
        _after(
            "const shared = {};\nfunction build(f) { return f ? shared : V; }\nconst req = { a: {} };\n"
            "Object.assign(req.a, build(false));\n",
            "req.a",
        ),
        False,
    ),
}


def _second_name_case(shape: str, value: str) -> Case:
    body, kept = _SECOND_NAMES[shape]
    case = use(f"{shape} {value}", re.sub(r"\bV\b", _REPLACEMENTS[value], body))
    return replace(case, kept=kept and value == "harmless")


def _other_replaced_case(shape: str, value: str) -> Case:
    body, read, kept = _OTHER_REPLACED[shape]
    written = f"const req = {{ init: {_FIRST}, a: {{ init: {_FIRST} }} }};\n" + re.sub(
        r"\bV\b", _REPLACEMENTS[value], body
    )
    case = use(f"{shape} {value}", f"{written}\n/*call*/fetch('/a', {{ ...{read}, headers: {{}} }});")
    return replace(case, kept=kept and value == "harmless")


# A variable another module reads, assigned again: a row is its method or `UNKNOWN`.
def _exported_let_case(read: str, value: str) -> Case:
    cfg = f"export let init = {_FIRST};\nexport const set = () => {{ init = {_REPLACEMENTS[value]}; }};"
    imports = (
        "import * as cfg from './cfg.js';\ncfg.set();"
        if "." in read
        else "import { init, set } from './cfg.js';\nset();"
    )
    return use(
        f"exported-let {read} {value}",
        f"{imports}\n/*call*/fetch('/a', {{ ...{read}, headers: {{}} }});",
        others={"cfg.js": cfg},
    )


def test_a_member_that_is_replaced_is_read_with_what_replaces_it(
    typescript_toolchain: ts_bridge.Toolchain, tmp_path: Path
) -> None:
    crossed = product(("req", "req.a"), _MEMBER_READS, _REPLACING, _REPLACEMENTS, _READERS)
    urls = product(("req",), ("spread", "destructured"), _REPLACING, _URL_REPLACEMENTS, ("axios", "options"))
    table = [_replaced_case(*axes)[1] for axes in [*crossed, *urls]]
    table += [_other_replaced_case(shape, value) for shape, value in product(_OTHER_REPLACED, ("harmless", "post"))]
    table += [_exported_let_case(read, value) for read, value in product(("init", "cfg.init"), ("harmless", "post"))]
    table += [_second_name_case(shape, value) for shape, value in product(_SECOND_NAMES, ("harmless", "post"))]
    repo = git_init(tmp_path / "repo")
    write_tree(repo, tree(table))
    wrappers = tuple(
        ClientSpec(kind="call", module=f"frontend/cases/c{n}/api.js", export="api", url_arg=0, init_arg=1)
        for n, case in enumerate(table)
        if "api.js" in case.files
    )
    scan = route_map.scan_frontend(repo, replace(JS_FRONTEND, clients=CLIENTS + wrappers), typescript_toolchain)
    assert isinstance(scan, route_map.FrontendScan), scan
    ran = run_cases(tmp_path, repo, table, typescript_toolchain)
    assert not ran["errors"]
    result = judge(table, scan.calls, scan.problems, ran)
    shown = "\n".join(f"{name}: {kind}\n{result.shown[name]}" for name, kind in list(result.violations.items())[:6])
    wrong = sorted(f"{name}: {kind}" for name, kind in result.violations.items())
    assert not wrong, "\n".join([str(len(wrong)), *wrong, shown])


# A member that starts empty. Each case calls it by its own name, since a read of that name from an object that is not
# known takes the value away from all of them.
_EMPTY_STARTS = {"null": "{ M: null }", "undefined": "{ M: undefined }", "void": "{ M: void 0 }", "left-out": "{}"}
_EMPTY_READS = {"spread": "state.M", "element": "state['M']", "or": "(state.M || {})", "nullish": "(state.M ?? {})"}
_EMPTY_WRITES = {
    "harmless": "state.M = { headers: { a: t } };",
    "built": "state.M = build(t);",
    "post": "state.M = { method: 'POST' };",
    "given": "state.M = t;",
    "merged": "state.M = { ...state.M, ...t };",
}
_EMPTY_ARGUMENTS = {"given": "{ method: 'POST' }", "merged": "{ method: 'POST' }"}
# How a second name of what is written takes a write of its own: the statements after `state.M` is made an object.
_EMPTY_WRITTEN_THROUGH = {
    "the-read": "state.M.method = 'POST';",
    "an-alias": "const a = state.M;\na.method = 'POST';",
    "an-optional-read": "const a = state?.M;\na.method = 'POST';",
    "a-default": "const a = state.M || {};\na.method = 'POST';",
    "a-conditional": "const a = true ? state.M : null;\na.method = 'POST';",
    "a-compound-assignment": "const a = (state.M ||= {});\na.method = 'POST';",
    "an-argument": "function patch(o) { o.method = 'POST'; }\npatch(state.M);",
    "a-getter": "const get = () => state.M;\nget().method = 'POST';",
    "a-pattern": "const { M } = state;\nM.method = 'POST';",
    "a-nested-pattern": "const box = { state };\nconst { state: { M } } = box;\nM.method = 'POST';",
    "an-assigned-pattern": "let a;\n({ M: a } = state);\na.method = 'POST';",
    "a-parameter-pattern": "const use = ({ M }) => { M.method = 'POST'; };\nuse(state);",
    "a-rest": "const { ...r } = state;\nr.M.method = 'POST';",
    "a-rest-parameter": "const use = ({ ...r }) => { r.M.method = 'POST'; };\nuse(state);",
    "a-copy": "const c = { ...state };\nc.M.method = 'POST';",
    "a-literal": "const box = { v: state.M };\nbox.v.method = 'POST';",
    "an-array": "[state.M].forEach((o) => { o.method = 'POST'; });",
    "an-element": "const all = [state];\nall[0].M.method = 'POST';",
    "a-map": "const all = new Map([['s', state]]);\nall.get('s').M.method = 'POST';",
    "a-loop": "const all = [state];\nfor (const s of all) { const a = s.M; a.method = 'POST'; }",
    "a-find": "const a = [state].find(Boolean).M;\na.method = 'POST';",
    "a-computed-key": "const k = [...'M'].join('');\nstate[k].method = 'POST';",
    "object-values": "Object.values(state).forEach((v) => { v.method = 'POST'; });",
    "object-entries": "for (const [, v] of Object.entries(state)) v.method = 'POST';",
    "object-assign": "Object.assign(state.M, { method: 'POST' });",
    "a-method-of-its-own": "state.M = { set() { this.method = 'POST'; } };\nstate.M.set();",
}
# Writes that give the member without naming it in a way the scan reads.
_EMPTY_UNREAD = {
    "the-object-assigned-onto": "Object.assign(state, { M: { method: 'POST' } });",
    "the-object-assigned-from-a-parameter": (
        "const set = (o) => Object.assign(state, o);\nset({ M: { method: 'POST' } });"
    ),
    "a-computed-key": "const k = [...'M'].join('');\nstate[k] = { method: 'POST' };",
    "a-class-field": (
        "class Client { constructor(c) { this.c = c; } use(v) { this.c.M = v; } }\n"
        "new Client(state).use({ method: 'POST' });"
    ),
    "a-constructor": "class Client { constructor(c) { c.M = { method: 'POST' }; } }\nnew Client(state);",
    "a-callback": "await Promise.resolve(state).then((c) => { c.M = { method: 'POST' }; });",
    "a-box": "const ref = { current: null };\nref.current = state;\nref.current.M = { method: 'POST' };",
}


def _empty_cases() -> list[Case]:
    bodies: list[tuple[str, str, bool]] = []
    for start, read, write in product(_EMPTY_STARTS, _EMPTY_READS, _EMPTY_WRITES):
        body = (
            f"const state = {_EMPTY_STARTS[start]};\nconst build = (t) => ({{ headers: {{ a: t }} }});\n"
            f"function login(t) {{ {_EMPTY_WRITES[write]} }}\nlogin({_EMPTY_ARGUMENTS.get(write, repr('x'))});\n"
            f"/*call*/fetch('/a', {{ ...{_EMPTY_READS[read]}, headers: {{}} }});"
        )
        bodies.append((f"{start} {read} {write}", body, write in ("harmless", "built")))
    request = "/*call*/fetch('/a', { ...state.M, headers: {} });"
    for shape, statements in _EMPTY_WRITTEN_THROUGH.items():
        body = f"const state = {{ M: null }};\nstate.M = {{}};\n{statements}\n{request}"
        bodies.append((f"written-through {shape}", body, False))
    for shape, statements in _EMPTY_UNREAD.items():
        bodies.append((f"unread {shape}", f"const state = {{ M: null }};\n{statements}\n{request}", False))
    cases = []
    for number, (name, body, kept) in enumerate(bodies):
        case = use(name, re.sub(r"\bM\b", f"m{number}", body))
        cases.append(replace(case, kept=kept))
    # A class's own `this` is its instance.
    own = "const state = { own: null };\nclass Other { constructor() { this.own = 1; } }\nnew Other();\n"
    cases.append(replace(use("a-write-on-its-own-instance", own + request.replace("M", "own")), kept=True))
    # A wrapper's callers, as the token store is usually written.
    api = (
        "const store = { token: null };\nexport function login(t) { store.token = { headers: { a: t } }; }\n"
        "export const api = (url, init) => fetch(url, { ...store.token, ...init });"
    )
    body = "import { api, login } from './api.js';\nlogin('x');\n/*call*/api('/a');"
    cases.append(replace(use("a-wrapper", body, others={"api.js": api}), kept=True))
    typed = (
        "const kept: { req: RequestInit | null } = { req: null };\n"
        "function login(t: string) { kept.req = { headers: { a: t } }; }\n"
        "login('x');\n/*call*/fetch('/a', { ...kept.req });"
    )
    cases.append(replace(use("a-typed-store", typed, ts=True), kept=True))
    return cases


def test_a_member_that_starts_empty_is_read_from_what_is_written(
    typescript_toolchain: ts_bridge.Toolchain, tmp_path: Path
) -> None:
    table = _empty_cases()
    repo = git_init(tmp_path / "repo")
    write_tree(repo, tree(table))
    wrappers = tuple(
        ClientSpec(kind="call", module=f"frontend/cases/c{n}/api.js", export="api", url_arg=0, init_arg=1)
        for n, case in enumerate(table)
        if "api.js" in case.files
    )
    scan = route_map.scan_frontend(repo, replace(JS_FRONTEND, clients=CLIENTS + wrappers), typescript_toolchain)
    assert isinstance(scan, route_map.FrontendScan), scan
    ran = run_cases(tmp_path, repo, table, typescript_toolchain)
    assert not ran["errors"]
    result = judge(table, scan.calls, scan.problems, ran)
    shown = "\n".join(f"{name}: {kind}\n{result.shown[name]}" for name, kind in list(result.violations.items())[:6])
    wrong = sorted(f"{name}: {kind}" for name, kind in result.violations.items())
    assert not wrong, "\n".join([str(len(wrong)), *wrong, shown])


# A function handed an object writes a member of one of its members: {C} the object it is handed, {O} that member.
_HANDED_WRITES = {
    "method": "{O}.method = 'POST';",
    "whole": "{C}.options = { method: 'POST' };",
    "assign": "Object.assign({O}, { method: 'POST' });",
    "another-member": "{O}.headers = { a: '1' };",
    "read": "const read = {O}.method;",
}
_HARMLESS_HANDED = ("another-member", "read")
# (the functions, the call that hands `ctx` to them), {W} the write.
_HANDED_TO = {
    "a-helper": "function set(c) { {W} }\nset(ctx);",
    "an-arrow": "const set = (c) => { {W} };\nset(ctx);",
    "an-async-helper": "async function set(c) { await 0; {W} }\nawait set(ctx);",
    "a-method": "const api = { set(c) { {W} } };\napi.set(ctx);",
    "a-class-method": "class Api { set(c) { {W} } }\nnew Api().set(ctx);",
    "a-constructor": "class Api { constructor(c) { {W} } }\nnew Api(ctx);",
    "an-inherited-constructor": "class Base { constructor(c) { {W} } }\nclass Api extends Base {}\nnew Api(ctx);",
    "super": (
        "class Base { constructor(c) { {W} } }\nclass Api extends Base { constructor(c) { super(c); } }\nnew Api(ctx);"
    ),
    "handed-on": "function last(c) { {W} }\nfunction set(c) { last(c); }\nset(ctx);",
    "a-pattern-parameter": "const set = ({ options }) => { {P} };\nset(ctx);",
    "a-pattern-in-the-body": "function set(c) { const { options } = c; {P} }\nset(ctx);",
    "an-alias-in-the-body": "function set(c) { const o = c.options; {A} }\nset(ctx);",
    "another-file": "import { set } from './set.js';\nset(ctx);",
    "its-member-handed-on": "function put(o) { {A} }\nfunction set(c) { put(c.options); }\nset(ctx);",
    "its-member-handed-twice": (
        "function put(o) { {A} }\nfunction mid(o) { put(o); }\nfunction set(c) { mid(c.options); }\nset(ctx);"
    ),
    "its-member-handed-by-a-method": (
        "class Api { set(c) { this.put(c.options); } put(o) { {A} } }\nnew Api().set(ctx);"
    ),
    "its-member-taken-by-a-pattern": "function put(o) { {A} }\nconst set = ({ options }) => put(options);\nset(ctx);",
    "its-member-handed-to-a-constructor": (
        "class Put { constructor(o) { {A} } }\nfunction set(c) { new Put(c.options); }\nset(ctx);"
    ),
    "a-fallback": "function set(c) { const o = c.options || {}; {A} }\nset(ctx);",
    "an-assigned-fallback": "function set(c) { {F} }\nset(ctx);",
    "a-handed-fallback": "function put(o) { {A} }\nfunction set(c) { put(c.options ?? {}); }\nset(ctx);",
}
_HANDED_READS = {
    "spread": ("", "ctx.options"),
    "alias": ("const read = ctx.options;\n", "read"),
    "copy": ("const copy = { ...ctx };\n", "copy.options"),
    "factory": ("const make = () => ctx;\nconst made = make();\n", "made.options"),
}
# Objects further in, a list, and a class's own `this`.
_HANDED_ELSEWHERE = {
    "two-members-in": (
        "const req = { a: { options: {} } };\nfunction set(c) { c.a.options.method = 'POST'; }\nset(req);\n",
        "req.a.options",
    ),
    "handed-from-the-middle": (
        "const req = { a: { options: {} } };\nfunction set(c) { c.options.method = 'POST'; }\nset(req.a);\n",
        "req.a.options",
    ),
    "a-whole-member-two-in": (
        "const req = { a: { options: {} } };\nfunction set(c) { c.a.options = { method: 'POST' }; }\nset(req);\n",
        "req.a.options",
    ),
    "its-member-handed-on-two-in": (
        (
            "const req = { a: { options: {} } };\nfunction put(a) { a.options.method = 'POST'; }\n"
            "function set(c) { put(c.a); }\nset(req);\n"
        ),
        "req.a.options",
    ),
    "a-circle": (
        (
            "const ctx = { options: {} };\nfunction set(c, n) { if (n) set(c.options, 0); else c.method = 'POST'; }\n"
            "set(ctx, 1);\n"
        ),
        "ctx.options",
    ),
    "an-element": ("const list = [{}];\nfunction set(c) { c[0].method = 'POST'; }\nset(list);\n", "list[0]"),
    "an-unread-key": (
        (
            "const ctx = { options: {} };\nfunction set(c, k) { c.options[k] = 'POST'; }\n"
            "set(ctx, [...'method'].join(''));\n"
        ),
        "ctx.options",
    ),
    "an-unread-source": (
        (
            "const ctx = { options: {} };\nfunction set(c, o) { Object.assign(c.options, o); }\n"
            "set(ctx, { method: 'POST' });\n"
        ),
        "ctx.options",
    ),
}
_HANDED_THIS = {
    "this-handed": "patch(this);",
    "a-member-of-this-handed": "patch(this.holder);",
}


def _handed_cases() -> list[Case]:
    cases = []
    for shape, write, read in product(_HANDED_TO, _HANDED_WRITES, _HANDED_READS):
        program = _HANDED_TO[shape]
        # A name a pattern or a variable takes cannot replace the member.
        if write == "whole" and any(mark in program for mark in ("{P}", "{A}", "{F}")):
            continue

        def written(owner: str, member: str, write: str = write) -> str:
            return _HANDED_WRITES[write].replace("{C}", owner).replace("{O}", member)

        statements = (
            program.replace("{W}", written("c", "c.options"))
            .replace("{P}", written("c", "options"))
            .replace("{A}", written("c", "o"))
            .replace("{F}", written("c", "(c.options ||= {})"))
        )
        before, given = _HANDED_READS[read]
        body = (
            f"const ctx = {{ options: {{ credentials: 'include' }} }};\n{statements}\n{before}"
            f"/*call*/fetch('/a', {{ ...{given}, headers: {{}} }});"
        )
        others = {"set.js": f"export const set = (c) => {{ {written('c', 'c.options')} }};"}
        case = use(f"{shape} {write} {read}", body, others=others if shape == "another-file" else None)
        cases.append(replace(case, kept=write in _HARMLESS_HANDED))
    for name, (statements, given) in _HANDED_ELSEWHERE.items():
        cases.append(use(name, f"{statements}/*call*/fetch('/a', {{ ...{given}, headers: {{}} }});"))
    for name, handed in _HANDED_THIS.items():
        owner = "c" if name == "a-member-of-this-handed" else "c.holder"
        body = (
            f"function patch(c) {{ {owner}.options.method = 'POST'; }}\nclass Api {{ holder = {{ options: {{}} }}; "
            f"run() {{ {handed} /*call*/fetch('/a', {{ ...this.holder.options, headers: {{}} }}); }} }}\n"
            "new Api().run();"
        )
        cases.append(use(name, body))
    return cases


def test_a_member_written_by_a_function_handed_the_object_is_not_read_as_it_was(
    typescript_toolchain: ts_bridge.Toolchain, tmp_path: Path
) -> None:
    table = _handed_cases()
    repo = git_init(tmp_path / "repo")
    write_tree(repo, tree(table))
    scan = route_map.scan_frontend(repo, replace(JS_FRONTEND, clients=CLIENTS), typescript_toolchain)
    assert isinstance(scan, route_map.FrontendScan), scan
    ran = run_cases(tmp_path, repo, table, typescript_toolchain)
    assert not ran["errors"]
    result = judge(table, scan.calls, scan.problems, ran)
    shown = "\n".join(f"{name}: {kind}\n{result.shown[name]}" for name, kind in list(result.violations.items())[:6])
    wrong = sorted(f"{name}: {kind}" for name, kind in result.violations.items())
    assert not wrong, "\n".join([str(len(wrong)), *wrong, shown])


# Writes docs/configuration.md says do not count: {x} the object, {m} its member, {v} another value for it.
_NOT_COUNTED = {
    "or-assign": "{x}.{m} ||= {v};",
    "nullish-assign": "{x}.{m} ??= {v};",
    "or": "{x}.{m} = {x}.{m} || {v};",
    "nullish": "{x}.{m} = {x}.{m} ?? {v};",
    "if-not": "if (!{x}.{m}) {x}.{m} = {v};",
    "if-undefined": "if ({x}.{m} === undefined) {x}.{m} = {v};",
    "if-nullish": "if (null == {x}.{m}) {x}.{m} = {v};",
    "another-member": "{x}.other = {v};",
}
_COUNTED = "{x}.{m} = {v};"
# The statements around the write of `cfg.api`; {W:x} is the write on the object `x` names there.
_WRITTEN_WHERE = {
    "on-itself": "{W:cfg.api}",
    "on-a-parameter": "function f(c) { {W:c} }\nf(cfg.api);",
    "on-a-member-of-a-parameter": "function f(c) { {W:c.api} }\nf(cfg);",
    "through-a-pattern": "function f({ api }) { {W:api} }\nf(cfg);",
    "through-a-variable": "function f(c) { const api = c.api; {W:api} }\nf(cfg);",
    "a-helper-further": "function g(a) { {W:a} }\nfunction f(c) { g(c.api); }\nf(cfg);",
    "two-helpers-further": "function h(a) { {W:a.api} }\nfunction g(c) { h(c); }\nfunction f(c) { g(c); }\nf(cfg);",
    "in-a-constructor": "class App { constructor(c) { {W:c.api} } }\nnew App(cfg);",
    "on-an-entry-picked-by-a-key": "const all = { a: cfg.api };\nconst key = ['a'].join('');\n{W:all[key]}",
    "on-a-fallback": "function f(c) { const api = c.api || {}; {W:api} }\nf(cfg);",
    "on-a-nullish-assignment": "{W:(cfg.api ??= {})}",
    "on-an-or-assignment-named": "const api = (cfg.api ||= {});\n{W:api}",
    "on-an-and-assignment": "{W:(cfg.api &&= cfg.api)}",
    "handed-an-assignment": "function f(c) { {W:c} }\nf(cfg.api ??= {});",
    "in-a-loop": "for (const c of [cfg]) { {W:c.api} }",
    "in-another-file": "import { f } from './f.js';\nf(cfg);",
}
# (the member, its value, another value, the request)
_WRITTEN_READS = {
    "url": ("base", "'/api'", "'/zz'", "fetch(cfg.api.{m} + '/a');"),
    "method": ("method", "'PUT'", "'POST'", "fetch('/a', { method: cfg.api.{m} });"),
    "copy": ("base", "'/api'", "'/zz'", "fetch({ ...cfg.api }.{m} + '/a');"),
    "spread": ("method", "'PUT'", "'POST'", "fetch('/a', { ...cfg.api });"),
    "whole": ("method", "'PUT'", "'POST'", "fetch('/a', cfg.api);"),
}
# A written object spread or handed whole is not read member by member, so its row may be UNKNOWN. So may one of an
# object that ``&&=`` itself assigns.
_WRITTEN_UNREAD = ("spread", "whole", "on-an-and-assignment")


def _written_case(name: str, where: str, write: str, read: str, *, kept: bool, held: str | None = None) -> Case:
    """``held``: the object ``cfg.api`` is, where not one that gives the member."""
    member, first, other, request = _WRITTEN_READS[read]

    def on(owner: str) -> str:
        return write.replace("{x}", owner).replace("{m}", member).replace("{v}", other)

    statements = re.sub(r"\{W:((?:\{\}|[^}])*)\}", lambda found: on(found[1]), _WRITTEN_WHERE[where])
    held = held or f"{{ {member}: {first} }}"
    body = f"const cfg = {{ api: {held} }};\n{statements}\n/*call*/{request.replace('{m}', member)}"
    others = {"f.js": f"export const f = (c) => {{ {on('c.api')} }};"} if where == "in-another-file" else None
    return replace(use(name, body, others=others), kept=kept)


def _written_cases() -> list[Case]:
    cases = []
    for where, read in product(_WRITTEN_WHERE, _WRITTEN_READS):
        member = _WRITTEN_READS[read][0]
        for form, write in _NOT_COUNTED.items():
            kept = not {where, read} & set(_WRITTEN_UNREAD)
            cases.append(_written_case(f"{where} {form} {read}", where, write, read, kept=kept))
            # Without the member the write is what gives it; with one that is nothing, unless the form asks only
            # whether it is ``null`` or ``undefined``.
            lacking = _written_case(f"{where} {form} {read} lacking", where, write, read, kept=False, held="{ k: 1 }")
            cases.append(lacking)
            if member == "base":
                nothing = kept and form in ("nullish-assign", "nullish", "if-undefined", "if-nullish")
                empty, null = f"{where} {form} {read} empty", f"{where} {form} {read} null"
                cases.append(_written_case(empty, where, write, read, kept=nothing, held="{ base: '' }"))
                cases.append(_written_case(null, where, write, read, kept=False, held="{ base: null }"))
        cases.append(_written_case(f"{where} counted {read}", where, _COUNTED, read, kept=False))
        if read == "method" and where not in _WRITTEN_UNREAD:
            upper = "{x}.{m} = {x}.{m}.toUpperCase();"
            cases.append(_written_case(f"{where} upper-cased {read}", where, upper, read, kept=True))
    return cases


def test_a_write_counts_the_same_wherever_it_is_made(typescript_toolchain: ts_bridge.Toolchain, tmp_path: Path) -> None:
    table = _written_cases()
    repo = git_init(tmp_path / "repo")
    write_tree(repo, tree(table))
    scan = route_map.scan_frontend(repo, replace(JS_FRONTEND, clients=CLIENTS), typescript_toolchain)
    assert isinstance(scan, route_map.FrontendScan), scan
    ran = run_cases(tmp_path, repo, table, typescript_toolchain)
    assert not ran["errors"]
    result = judge(table, scan.calls, scan.problems, ran)
    shown = "\n".join(f"{name}: {kind}\n{result.shown[name]}" for name, kind in list(result.violations.items())[:4])
    wrong = sorted(f"{name}: {kind}" for name, kind in result.violations.items())
    assert not wrong, "\n".join([str(len(wrong)), *wrong, shown])


# A member a constructor assigns, read through a `const` that holds the instance: {M} is the member.
_INSTANCE = (
    "class Store {{ constructor() {{ this.{M} = {{ credentials: 'include' }}; }} {members} }}\n"
    "const store = new Store();\n"
)
# Writes that change what `store.{M}` gives, from outside the class.
_INSTANCE_WRITES = {
    "replaced": "store.{M} = { method: 'POST' };",
    "member": "store.{M}.method = 'POST';",
    "alias": "const d = store.{M};\nd.method = 'POST';",
    "pattern": "const { {M} } = store;\n{M}.method = 'POST';",
    "handed": "function f(s) { s.{M}.method = 'POST'; }\nf(store);",
    "handed-value": "function g(o) { o.method = 'POST'; }\nfunction f(s) { g(s.{M}); }\nf(store);",
    "handed-pattern": "function f({ {M} }) { {M}.method = 'POST'; }\nf(store);",
    "a-list": "const list = [store];\nlist[0].{M} = { method: 'POST' };",
    "a-box": "const app = { store };\napp.store.{M}.method = 'POST';",
    "an-entry": "const all = { a: store };\nall[['a'].join('')].{M}.method = 'POST';",
    "an-indexed-entry": "const all = [store];\nall[Number('0')].{M}.method = 'POST';",
    "over-values": "const all = { a: store };\nfor (const s of Object.values(all)) s.{M}.method = 'POST';",
    "over-keys": "for (const k in store) store[k].method = 'POST';",
    "over-a-list": "for (const s of [store]) s.{M}.method = 'POST';",
    "a-rest": "const { ...copy } = store;\ncopy.{M}.method = 'POST';",
    "returned": "const get = () => store;\nget().{M}.method = 'POST';",
}
# The same from inside: the class's members, then what runs them.
_INSTANCE_CLASSES = {
    "a-method-replaces": ("set() { this.{M} = { method: 'POST' }; }", "store.set();"),
    "a-method-writes": ("set() { this.{M}.method = 'POST'; }", "store.set();"),
    "a-method-hands-this": ("set() { put(this); }", "function put(s) { s.{M}.method = 'POST'; }\nstore.set();"),
    "this-kept": ("set() { const self = this; self.{M}.method = 'POST'; }", "store.set();"),
    "a-key-of-this": ("set(k) { this[k] = { method: 'POST' }; }", "store.set([...'{M}'].join(''));"),
    "assigned-onto-this": ("set(o) { Object.assign(this, o); }", "store.set({ {M}: { method: 'POST' } });"),
    "an-accessor": ("get {M}() { return { method: 'POST' }; } set {M}(v) {}", ""),
    "a-prototype": ("", "Store.prototype.set = function () { this.{M} = { method: 'POST' }; };\nstore.set();"),
    "an-added-method": ("", "store.set = function () { this.{M} = { method: 'POST' }; };\nstore.set();"),
    "a-function-called-on-it": ("", "function set() { this.{M} = { method: 'POST' }; }\nset.call(store);"),
    "returning-itself": ("me() { return this; }", "store.me().{M}.method = 'POST';"),
}
# Whole programs that declare the class themselves.
_INSTANCE_PROGRAMS = {
    "a-subclass-assigns": (
        "class B { constructor() { this.{M} = {}; } }\nclass S extends B { constructor() { super(); "
        "this.{M} = { method: 'POST' }; } }\nconst store = new S();"
    ),
    "the-base-assigns-in-a-method": (
        "class B { set() { this.{M} = { method: 'POST' }; } }\nclass Store extends B { constructor() { super(); "
        "this.{M} = {}; this.set(); } }\nconst store = new Store();"
    ),
    "the-constructor-returns-another": (
        "const other = { {M}: { method: 'POST' } };\nclass Store { constructor() { this.{M} = {}; return other; } }\n"
        "const store = new Store();"
    ),
    "a-constructor-parameter": (
        "class Store { constructor(d) { this.{M} = d; } }\nconst store = new Store({ method: 'POST' });"
    ),
    "a-second-object": (
        "class Store { constructor(p) { this.{M} = {}; if (p) this.{M} = { a: 1 }; this.{M}.method = 'POST'; } }\n"
        "const store = new Store(true);"
    ),
    "a-let-given-another": (
        "class Store { constructor() { this.{M} = {}; } }\nlet store = new Store();\n"
        "store = { {M}: { method: 'POST' } };"
    ),
    "exported": (
        "class Store { constructor() { this.{M} = {}; } }\nexport const store = new Store();\n"
        "store.{M}.method = 'POST';"
    ),
}
# Other ways a class gives the member, and reads of the instance: the row stays. (the program, typed)
_INSTANCE_GIVEN = {
    "declared": ("class Store {{ {M}: any; constructor() {{ this.{M} = {{ k: 1 }}; }} }}", True),
    "declared-never-assigned": ("class Store {{ {M}?: any; }}", True),
    "field": ("class Store {{ {M} = {{ k: 1 }}; }}", False),
    "typed-field": ("class Store {{ {M}: object = {{ k: 1 }}; }}", True),
    "a-field-merged": ("class Store {{ {M} = {{ k: 1 }}; set() {{ this.{M} = {{ ...this.{M}, a: 1 }}; }} }}", False),
    "declared-merged": (
        (
            "class Store {{ {M}: any; constructor() {{ this.{M} = {{ k: 1 }}; }} "
            "set() {{ this.{M} = {{ ...this.{M}, a: 1 }}; }} }}"
        ),
        True,
    ),
    "nothing-at-first": ("class Store {{ constructor() {{ this.{M} = null; }} }}", False),
    "declared-nothing-at-first": ("class Store {{ {M}: object | null = null; }}", True),
}
# The same class shapes take every write of ``_INSTANCE_WRITES``. (the class, typed)
_INSTANCE_SHAPES = {
    "assigned": ("class Store {{ constructor() {{ this.{M} = {{ k: 1 }}; }} }}", False),
    "field": _INSTANCE_GIVEN["field"],
    "declared": _INSTANCE_GIVEN["declared"],
}
# Nothing changes the member: its row stays.
_INSTANCE_KEPT = {
    "as-made": ("", ""),
    "a-field-declared": ("{M};", ""),
    "another-class-assigns-its-own": (
        "",
        "class Other { constructor() { this.{M} = { method: 'POST' }; } }\nnew Other();",
    ),
    "another-member-assigned": ("set() { this.other = { method: 'POST' }; }", "store.set();"),
    "a-method-reads-it": ("get() { return this.{M}.method; }", "store.get();"),
    "read-through-a-second-name": ("", "const s = store;\nconst m = s.{M}.method;"),
}


# The class shapes each of ``_INSTANCE_TAKEN`` and ``_INSTANCE_SEEN`` is judged with: {X} the class's members.
# (the classes, typed)
_INSTANCE_TAKING_SHAPES = {
    "field": ("class Store { {M} = { k: 1 }; {X} }", False),
    "made-by-a-function": ("const make = () => ({ k: 1 });\nclass Store { {M} = make(); {X} }", False),
    "nothing-filled-later": ("class Store { {M} = null; constructor() { this.{M} ??= { k: 1 }; } {X} }", False),
    "declared": ("class Store { {M}: any; constructor() { this.{M} = { k: 1 }; } {X} }", True),
    "given-by-the-subclass": ("class Base { {X} }\nclass Store extends Base { {M} = { k: 1 }; }", False),
    "overridden": ("class Base { {M} = { a: 1 }; {X} }\nclass Store extends Base { {M} = { k: 1 }; }", False),
    "abstract": ("abstract class Base { abstract {M}: any; {X} }\nclass Store extends Base { {M} = { k: 1 }; }", True),
    "expression": ("const Store = class { {M} = { k: 1 }; {X} };", False),
}
_PATCH = "function patch(o) { o.method = 'POST'; }\n"
# Writes reached by taking the member somewhere. (the class's members, what follows ``const store = new Store()``)
_INSTANCE_TAKEN = {
    "alias": ("set() { const o = this.{M}; o.method = 'POST'; }", "store.set();"),
    "handed": ("set() { patch(this.{M}); }", _PATCH + "store.set();"),
    "filled-handed": ("set() { this.{M} ??= {}; patch(this.{M}); }", _PATCH + "store.set();"),
    "handed-assignment": ("set() { patch(this.{M} ??= {}); }", _PATCH + "store.set();"),
    "or-assignment-named": ("set() { const o = (this.{M} ||= {}); o.method = 'POST'; }", "store.set();"),
    "handed-on": ("set() { pass(this.{M}); }", _PATCH + "function pass(o) { patch(o); }\nstore.set();"),
    "handed-to-a-thrower": (
        "set() { raise(this.{M}); }",
        "function raise(o) { try { throw o; } catch (e) { e.method = 'POST'; } }\nstore.set();",
    ),
    "handed-and-kept": (
        "set() { this.keep(this.{M}); this.other.method = 'POST'; } keep(o) { this.other = o; }",
        "store.set();",
    ),
    "alias-kept": ("set() { const o = this.{M}; this.other = o; this.other.method = 'POST'; }", "store.set();"),
    "kept-on-this": ("set() { this.other = this.{M}; this.other.method = 'POST'; }", "store.set();"),
    "arrow-field": ("get = () => this.{M};", "store.get().method = 'POST';"),
    "function-field": ("get = function () { return this.{M}; };", "store.get().method = 'POST';"),
    "getter": ("get cur() { return this.{M}; } set() { this.cur.method = 'POST'; }", "store.set();"),
    "returned-and-listed": ("get() { return this.{M}; }", "for (const o of [store.get()]) o.method = 'POST';"),
    "yielded": ("*get() { yield this.{M}; }", "store.get().next().value.method = 'POST';"),
    "thrown": ("set() { try { throw this.{M}; } catch (o) { o.method = 'POST'; } }", "store.set();"),
    "listed": ("set() { [this.{M}].forEach((o) => { o.method = 'POST'; }); }", "store.set();"),
    "a-copy": ("", "const copy = { ...store };\ncopy.{M}.method = 'POST';"),
    "a-copy-pattern": ("", "const copy = { ...store };\nconst { {M} } = copy;\n{M}.method = 'POST';"),
    "an-assigned-copy": ("", "const copy = Object.assign({}, store);\ncopy.{M}.method = 'POST';"),
    "a-loop-pattern": ("", "for (const { {M} } of [store]) {M}.method = 'POST';"),
    "a-callback-pattern": ("", "[store].forEach(({ {M} }) => { {M}.method = 'POST'; });"),
    "a-nested-pattern": ("", "const { store: { {M} } } = { store };\n{M}.method = 'POST';"),
    "a-returned-member": ("", "const get = () => store.{M};\nget().method = 'POST';"),
    "on-a-new-one": ("", "new Store().{M}.method = 'POST';"),
    "read-of-a-new-one": ("", "const n = new Store().{M};"),
}
# The member taken where no write can go unseen: its row stays, where the member itself is read.
_INSTANCE_SEEN = {
    "aliased": ("", "const d = store.{M};\nconst k = d.k;"),
    "handed-to-a-merge": ("", "function merge(a, b) { return { ...a, ...(b || {}) }; }\nmerge(store.{M});"),
}
_INSTANCE_SEEN_SHAPES = (
    "field",
    "nothing-filled-later",
    "declared",
    "given-by-the-subclass",
    "overridden",
    "expression",
)


def _instance_cases() -> list[Case]:
    cases: list[Case] = []

    def add(name: str, program: str, *, kept: bool, typed: bool = False) -> None:
        member = f"d{len(cases)}"
        body = f"{program}\n/*call*/fetch('/a', {{ ...store.{{M}} }});".replace("{M}", member)
        cases.append(replace(use(name, body, ts=typed), kept=kept))

    for (shape, (cls, typed)), (name, write) in product(_INSTANCE_SHAPES.items(), _INSTANCE_WRITES.items()):
        add(f"{shape} {name}", f"{cls.format(M='{M}')}\nconst store = new Store();\n{write}", kept=False, typed=typed)
    for name, (cls, typed) in _INSTANCE_GIVEN.items():
        add(name, f"{cls.format(M='{M}')}\nconst store = new Store();", kept=True, typed=typed)
    for typed, cls in ((False, "field"), (True, "declared")):
        member = f"n{len(cases)}"
        ext = "ts" if typed else "js"
        module = f"export {_INSTANCE_GIVEN[cls][0].format(M=member)}\nexport const store = new Store();\n"
        body = f"import * as S from './s.{ext}';\n/*call*/fetch('/a', {{ ...S.store.{member} }});"
        cases.append(replace(use(f"{cls} through a namespace", body, ts=typed, others={f"s.{ext}": module}), kept=True))
    for kept, table in ((False, _INSTANCE_TAKEN), (True, _INSTANCE_SEEN)):
        for (shape, (cls, typed)), (name, (members, after)) in product(_INSTANCE_TAKING_SHAPES.items(), table.items()):
            if kept and shape not in _INSTANCE_SEEN_SHAPES:
                continue
            program = f"{cls.replace('{X}', members)}\nconst store = new Store();\n{after}"
            add(f"{shape} {name}", program, kept=kept, typed=typed)
    for name, (members, after) in _INSTANCE_CLASSES.items():
        add(name, _INSTANCE.format(M="{M}", members=members) + after, kept=False)
    for name, program in _INSTANCE_PROGRAMS.items():
        add(name, program, kept=False)
    for name, (members, after) in _INSTANCE_KEPT.items():
        add(name, _INSTANCE.format(M="{M}", members=members) + after, kept=True)
    return cases


def test_a_member_a_constructor_assigns_is_read_through_the_instance(
    typescript_toolchain: ts_bridge.Toolchain, tmp_path: Path
) -> None:
    table = _instance_cases()
    repo = git_init(tmp_path / "repo")
    write_tree(repo, tree(table))
    scan = route_map.scan_frontend(repo, replace(JS_FRONTEND, clients=CLIENTS), typescript_toolchain)
    assert isinstance(scan, route_map.FrontendScan), scan
    ran = run_cases(tmp_path, repo, table, typescript_toolchain)
    assert not ran["errors"]
    result = judge(table, scan.calls, scan.problems, ran)
    shown = "\n".join(f"{name}: {kind}\n{result.shown[name]}" for name, kind in list(result.violations.items())[:4])
    wrong = sorted(f"{name}: {kind}" for name, kind in result.violations.items())
    assert not wrong, "\n".join([str(len(wrong)), *wrong, shown])


# A class whose own method spreads a member of its field: {F} the field, {I} the member, {D} and {C} other names, each
# unique in its case. Only a ``#private`` field holding an object literal is read; no case may give a silent row.
# (before the class, the field)
_FIELD_HOLDERS = {
    "literal": ("", "{F} = { {I}: { credentials: 'include' }, headers: {} };"),
    "constant": ("const {D} = { {I}: { credentials: 'include' }, headers: {} };", "{F} = {D};"),
}
# Nothing writes the field's objects: a ``#private`` literal keeps its row. (the class's members, what follows
# ``const x = new Api()``)
_FIELD_KEPT = {
    "as-made": ("", ""),
    "a-token": ("login() { this.{F}.headers.a = 't'; }", "x.login();"),
    "read": ("mode() { return this.{F}.{I}.credentials; }", "x.mode();"),
}
# The method stays, and may not be read: the field's object is written, or a take of it is not followed.
_FIELD_UNREAD = {
    "another-member": ("login() { this.{F}.{I}.credentials = 'omit'; }", "x.login();"),
    "given-again": ("login() { this.{F}.{I} = { credentials: 'omit' }; }", "x.login();"),
    "aliased": ("mode() { const i = this.{F}.{I}; return i.credentials; }", "x.mode();"),
}
# Writes that change the method, of the class itself.
_FIELD_WRITES = {
    "replaced-member": ("set() { this.{F}.{I} = { method: 'POST' }; }", "x.set();"),
    "replaced-field": ("set() { this.{F} = { {I}: { method: 'POST' } }; }", "x.set();"),
    "written": ("set() { this.{F}.{I}.method = 'POST'; }", "x.set();"),
    "a-variable": ("set() { const c = this.{F}; c.{I}.method = 'POST'; }", "x.set();"),
    "handed": ("set() { put(this.{F}); }", "function put(c) { c.{I}.method = 'POST'; }\nx.set();"),
    "handed-member": ("set() { put(this.{F}.{I}); }", "function put(c) { c.method = 'POST'; }\nx.set();"),
    "assigned-onto": ("set(o) { Object.assign(this.{F}.{I}, o); }", "x.set({ method: 'POST' });"),
    "a-key-of-the-member": ("set(k) { this.{F}.{I}[k] = 'POST'; }", "x.set(['meth', 'od'].join(''));"),
    "a-copy-of-the-field": ("set() { const c = Object.assign({}, this.{F}); c.{I}.method = 'POST'; }", "x.set();"),
    "another-instance": ("static patch(s) { s.{F}.{I}.method = 'POST'; }", "Api.patch(x);"),
    "kept-on-this": ("set() { this.other = this.{F}.{I}; this.other.method = 'POST'; }", "x.set();"),
    "thrown": ("set() { try { throw this.{F}.{I}; } catch (e) { e.method = 'POST'; } }", "x.set();"),
    "listed": (
        "set() { each(this.{F}); }",
        "function each(o) { for (const c of [o]) c.{I}.method = 'POST'; }\nx.set();",
    ),
    "returned": ("get() { return this.{F}.{I}; }", "x.get().method = 'POST';"),
    "a-getter": ("get cur() { return this.{F}; }", "x.cur.{I}.method = 'POST';"),
    "an-arrow": ("get = () => this.{F}.{I};", "x.get().method = 'POST';"),
}
# Those only a field other code can name takes.
_FIELD_OPEN_WRITES = {
    "outside": ("", "x.{F}.{I}.method = 'POST';"),
    "outside-replaced": ("", "x.{F} = { {I}: { method: 'POST' } };"),
    "by-a-key": ("set(k) { this[k] = { {I}: { method: 'POST' } }; }", "x.set(['{F}'].join(''));"),
    "onto-this": ("set(o) { Object.assign(this, o); }", "x.set({ {F}: { {I}: { method: 'POST' } } });"),
    "handed-the-instance": ("", "function put(a) { a.{F}.{I}.method = 'POST'; }\nput(x);"),
    "by-its-values": ("", "Object.values(x)[0].{I}.method = 'POST';"),
}
# An object a ``#private`` field is given later, written through the field and sent under its own name.
_FIELD_GIVEN_LATER = {
    "written": "set() { this.{F} = {D}; this.{F}.method = 'POST'; }",
    "aliased": "set() { this.{F} = {D}; const o = this.{F}; o.method = 'POST'; }",
    "handed": "set() { this.{F} = {D}; put(this.{F}); }",
    "filled": "set() { this.{F} = null; this.{F} ??= {D}; this.{F}.method = 'POST'; }",
}


def _field_cases() -> tuple[list[Case], list[ClientSpec]]:
    cases: list[Case] = []
    clients: list[ClientSpec] = []

    def named(text: str, private: bool) -> str:
        number = len(cases)
        names = {"{F}": f"#f{number}" if private else f"f{number}", "{I}": f"i{number}"}
        for mark, name in (names | {"{D}": f"D{number}", "{C}": f"c{number}"}).items():
            text = text.replace(mark, name)
        return text

    def add(name: str, before: str, members: str, after: str, *, private: bool, kept: bool, typed: bool) -> None:
        for client in (False, True):
            if client:
                send = "send(url, o = {}) { return fetch(url, { ...this.{F}.{I}, ...o }); }"
                last = "/*call*/x.send('/a');"
            else:
                send = "send() { return /*call*/fetch('/a', { ...this.{F}.{I} }); }"
                last = "x.send();"
            body = f"{before}\nexport class Api {{ {members} {send} }}\nconst x = new Api();\n{after}\n{last}"
            number = len(cases)
            body = named(body, private)
            case = replace(use(f"{name} {'client' if client else 'direct'} {number}", body, ts=typed), kept=kept)
            if client:
                [file] = case.files
                module = f"frontend/cases/c{number}/{file}"
                clients.append(
                    ClientSpec(kind="method", module=module, export="Api", member="send", url_arg=0, init_arg=1)
                )
            cases.append(case)

    for typed, private, (holder, (before, field)) in product((False, True), (False, True), _FIELD_HOLDERS.items()):
        kind = f"{'ts' if typed else 'js'} {'private ' if private else ''}{holder}"
        read = private and holder == "literal"
        tables = [(read, _FIELD_KEPT), (False, _FIELD_UNREAD), (False, _FIELD_WRITES)]
        if not private:
            tables.append((False, _FIELD_OPEN_WRITES))
        for kept, table in tables:
            for name, (members, after) in table.items():
                add(f"{kind} {name}", before, f"{field} {members}", after, private=private, kept=kept, typed=typed)
    for typed, (name, members) in product((False, True), _FIELD_GIVEN_LATER.items()):
        number = len(cases)
        body = (
            "const {D} = { method: 'GET' };\nfunction put(c) { c.method = 'POST'; }\n"
            f"class Api {{ {{F}} = {{}}; {members} }}\nnew Api().set();\n/*call*/fetch('/a', {{D}});"
        )
        cases.append(use(f"given later, {name} {number}", named(body, True), ts=typed))
    return cases, clients


def test_a_member_of_a_field_is_read_only_from_a_private_one_nothing_writes(
    typescript_toolchain: ts_bridge.Toolchain, tmp_path: Path
) -> None:
    table, clients = _field_cases()
    repo = git_init(tmp_path / "repo")
    write_tree(repo, tree(table))
    scan = route_map.scan_frontend(repo, replace(JS_FRONTEND, clients=(*CLIENTS, *clients)), typescript_toolchain)
    assert isinstance(scan, route_map.FrontendScan), scan
    ran = run_cases(tmp_path, repo, table, typescript_toolchain)
    assert not ran["errors"]
    result = judge(table, scan.calls, scan.problems, ran)
    shown = "\n".join(f"{name}: {kind}\n{result.shown[name]}" for name, kind in list(result.violations.items())[:4])
    wrong = sorted(f"{name}: {kind}" for name, kind in result.violations.items())
    assert not wrong, "\n".join([str(len(wrong)), *wrong, shown])


# An object further inside what a field holds, {H} the way to it, then every way to write its member {I} and to spell
# the read. No rule follows each write through the field, so the method is never read as the object was made with.
# (what declares it, the object of the field, what holds the field)
_INNER_HOLDERS = {
    "static": ("class {C} {{ static {K} = {value}; }}", "{C}"),
    "static-constant": ("const {D} = {value};\nclass {C} {{ static {K} = {D}; }}", "{C}"),
    "static-call": ("function {D}() {{ return {value}; }}\nclass {C} {{ static {K} = {D}(); }}", "{C}"),
    "static-assigned-copy": ("const {D} = {value};\nclass {C} {{ static {K} = Object.assign({{}}, {D}); }}", "{C}"),
    "instance": ("class {C} {{ {K} = {value}; }}\nconst {S} = new {C}();", "{S}"),
    "assigned": ("class {C} {{ constructor() {{ this.{K} = {value}; }} }}\nconst {S} = new {C}();", "{S}"),
}
# {R} what holds the field, {O} the object that holds {I}.
_INNER_WRITES = {
    "param": "function put(c) {{ c.{I}.method = 'PUT'; }}\nput({O});",
    "pattern": "const {{ {I}: i }} = {O};\ni.method = 'PUT';",
    "assigned-onto": "function put(c) {{ Object.assign(c.{I}, {{ method: 'PUT' }}); }}\nput({O});",
    "values": "Object.values({O})[0].method = 'PUT';",
    "list": "for (const c of [{O}]) c.{I}.method = 'PUT';",
    "computed": "const k = ['{I}'].join('');\n{O}[k].method = 'PUT';",
    "thrown": "try {{ throw {O}; }} catch (e) {{ e.{I}.method = 'PUT'; }}",
    "root-list": "for (const x of [{R}]) x.{K}{deep}.{I}.method = 'PUT';",
    "root-key": "const k = ['{K}'].join('');\n{R}[k]{deep}.{I}.method = 'PUT';",
}
# (what stands before the request, what it spreads)
_INNER_READS = {
    "direct": ("", "{O}.{I}"),
    "variable": ("const a = {O};", "a.{I}"),
    "picked": ("const {{ {K}: b }} = {R};\nconst a = b{deep};", "a.{I}"),
}


_CONSTANT_WRITES = {
    "param": "function put(c) {{ c.method = 'PUT'; }}\nput({F});",
    "alias": "const a = {F};\na.method = 'PUT';",
    "direct": "{F}.method = 'PUT';",
}


def _inner_field_cases() -> list[Case]:
    cases: list[Case] = []
    depths = {"one": ("{{ {I}: {{}} }}", ""), "two": ("{{ {A}: {{ {I}: {{}} }} }}", ".{A}")}
    for (holder, (declared, root)), (depth, (value, deep)), (write, written), (read, (before, spread)) in product(
        _INNER_HOLDERS.items(), depths.items(), _INNER_WRITES.items(), _INNER_READS.items()
    ):
        number = len(cases)
        names = {mark: f"{mark.lower()}{number}" for mark in ("A", "C", "D", "I", "K", "S")}
        names["deep"] = deep.format(**names)
        names["R"] = root.format(**names)
        names["O"] = "{R}.{K}{deep}".format(**names)
        body = "\n".join(
            [declared.format(value=value.format(**names), **names), before.format(**names), written.format(**names)]
        )
        body += f"\n/*call*/fetch('/a', {{ ...{spread.format(**names)} }});"
        cases.append(use(f"{holder} {depth} {write} {read}", body))
    # A constant a static field holds is written through the field as under its own name.
    for write, written in _CONSTANT_WRITES.items():
        number = len(cases)
        body = f"const d{number} = {{}};\nclass c{number} {{ static k{number} = d{number}; }}\n"
        body += written.format(F=f"c{number}.k{number}") + f"\n/*call*/fetch('/a', {{ ...d{number} }});"
        cases.append(use(f"a static field's constant {write}", body))
    return cases


_GO = "go() {{ return /*call*/fetch('/y', {{ ...{of} }}); }}"
_SENDS = "go() {{ this.{I}({D}); return /*call*/fetch('/y', {D}); }}"
_EXTENDS = "\nclass {K} extends {C} {{ {members} }}\n"
# A method of a class that something else may stand for when it is called: what it returns, or what it writes on the
# object it is handed. (the program, typed, whether the row is kept)
_OVERRIDDEN = {
    "returned": (
        "class {C} {{ {I}() {{ return {{}}; }} " + _GO.replace("{of}", "this.{I}()") + " }}"
        "\nclass {K} extends {C} {{ {I}() {{ return {{ method: 'POST' }}; }} }}\nnew {K}().go();",
        False,
        False,
    ),
    "returned-to-a-member": (
        (
            "class {C} {{ constructor() {{ this.{A} = this.{I}(); }} {I}() {{ return {{}}; }} }}"
            "\nclass {K} extends {C} {{ {I}() {{ return {{ method: 'POST' }}; }} }}\nconst {S} = new {K}();"
            "\n/*call*/fetch('/y', {{ ...{S}.{A} }});"
        ),
        False,
        False,
    ),
    "returned-by-an-arrow-field": (
        "class {C} {{ {I}() {{ return {{}}; }} " + _GO.replace("{of}", "this.{I}()") + " }}"
        "\nclass {K} extends {C} {{ {I} = () => ({{ method: 'POST' }}); }}\nnew {K}().go();",
        False,
        False,
    ),
    "returned-by-an-assigned-one": (
        "class {C} {{ {I}() {{ return {{}}; }} " + _GO.replace("{of}", "this.{I}()") + " }}"
        "\nclass {K} extends {C} {{ constructor() {{ super(); this.{I} = () => ({{ method: 'POST' }}); }} }}"
        "\nnew {K}().go();",
        False,
        False,
    ),
    "returned-by-the-instance's": (
        "class {C} {{ {I}() {{ return {{}}; }} " + _GO.replace("{of}", "this.{I}()") + " }}"
        "\nconst {S} = new {C}();\n{S}.{I} = () => ({{ method: 'POST' }});\n{S}.go();",
        False,
        False,
    ),
    "returned-by-a-static": (
        "class {C} {{ static {I}() {{ return {{}}; }} static " + _GO.replace("{of}", "this.{I}()") + " }}"
        "\nclass {K} extends {C} {{ static {I}() {{ return {{ method: 'POST' }}; }} }}\n{K}.go();",
        False,
        False,
    ),
    "returned-abstract": (
        "abstract class {C} {{ abstract {I}(): object; " + _GO.replace("{of}", "this.{I}()") + " }}"
        "\nclass {K} extends {C} {{ {I}() {{ return {{ method: 'POST' }}; }} }}\nnew {K}().go();",
        True,
        False,
    ),
    "hook": (
        "const {D} = {{}};\nclass {C} {{ {I}(o) {{}} " + _SENDS + " }}"
        "\nclass {K} extends {C} {{ {I}(o) {{ o.method = 'POST'; }} }}\nnew {K}().go();",
        False,
        False,
    ),
    "hook-of-a-grandchild": (
        "const {D} = {{}};\nclass {C} {{ {I}(o) {{}} " + _SENDS + " }}\nclass {A} extends {C} {{}}"
        "\nclass {K} extends {A} {{ {I}(o) {{ o.method = 'POST'; }} }}\nnew {K}().go();",
        False,
        False,
    ),
    "hook-on-a-member": (
        "class {C} {{ constructor() {{ this.{A} = {{}}; this.{I}(this.{A}); }} {I}(o) {{}} "
        + _GO.replace("{of}", "this.{A}")
        + " }}\nclass {K} extends {C} {{ {I}(o) {{ o.method = 'POST'; }} }}\nnew {K}().go();",
        False,
        False,
    ),
    "hook-arrow-field": (
        "const {D} = {{}};\nclass {C} {{ {I} = (o) => {{}}; " + _SENDS + " }}"
        "\nclass {K} extends {C} {{ {I} = (o) => {{ o.method = 'POST'; }}; }}\nnew {K}().go();",
        False,
        False,
    ),
    "hook-arrow-field-alone": (
        "const {D} = {{}};\nclass {C} {{ {I} = (o) => {{ o.method = 'POST'; }}; " + _SENDS + " }}\nnew {C}().go();",
        False,
        False,
    ),
    "hook-assigned": (
        "const {D} = {{}};\nclass {C} {{ {I}(o) {{}} " + _SENDS + " }}\nclass {K} extends {C} {{ "
        "constructor() {{ super(); this.{I} = (o) => {{ o.method = 'POST'; }}; }} }}\nnew {K}().go();",
        False,
        False,
    ),
    "hook-of-the-instance": (
        (
            "class {C} {{ constructor() {{ this.{A} = {{}}; }} {I}(o) {{}} go() {{ this.{I}(this.{A}); "
            "return /*call*/fetch('/y', {{ ...this.{A} }}); }} }}\nconst {S} = new {C}();"
            "\n{S}.{I} = (o) => {{ o.method = 'POST'; }};\n{S}.go();"
        ),
        False,
        False,
    ),
    "hook-abstract": (
        "const {D}: any = {{}};\nabstract class {C} {{ abstract {I}(o: any): void; " + _SENDS + " }}"
        "\nclass {K} extends {C} {{ {I}(o: any) {{ o.method = 'POST'; }} }}\nnew {K}().go();",
        True,
        False,
    ),
    "hook-abstract-field": (
        "const {D}: any = {{}};\nabstract class {C} {{ abstract {I}: (o: any) => void; " + _SENDS + " }}"
        "\nclass {K} extends {C} {{ {I} = (o: any) => {{ o.method = 'POST'; }}; }}\nnew {K}().go();",
        True,
        False,
    ),
    "hook-optional": (
        (
            "const {D}: any = {{}};\nclass {C} {{ {I}?(o: any): void; go() {{ this.{I}?.({D}); "
            "return /*call*/fetch('/y', {D}); }} }}"
            "\nclass {K} extends {C} {{ {I}(o: any) {{ o.method = 'POST'; }} }}\nnew {K}().go();"
        ),
        True,
        False,
    ),
    "a-replaced-member-handed": (
        (
            "function noop(o) {{}}\nfunction patch(o) {{ o.method = 'POST'; }}\nconst {A} = {{ {I}: noop }};"
            "\n{A}.{I} = patch;\nclass {C} {{ constructor() {{ this.{K} = {{}}; }} }}\nconst {S} = new {C}();"
            "\n{A}.{I}({S}.{K});\n/*call*/fetch('/y', {{ ...{S}.{K} }});"
        ),
        False,
        False,
    ),
    "handed-after-a-spread": (
        (
            "class {C} {{ constructor() {{ this.{A} = {{}}; }} }}\nconst {S} = new {C}();"
            "\nfunction put(x, y, z) {{ z.method = 'POST'; }}\nconst xs = [1, 2];\nput(...xs, {S}.{A});"
            "\n/*call*/fetch('/y', {{ ...{S}.{A} }});"
        ),
        False,
        False,
    ),
    "another-method-overridden": (
        "class {C} {{ {I}() {{ return {{}}; }} " + _GO.replace("{of}", "this.{I}()") + " }}"
        "\nclass {K} extends {C} {{ {A}() {{}} }}\nnew {K}().go();",
        False,
        True,
    ),
    "super-called": (
        (
            "class {C} {{ {I}() {{ return {{}}; }} }}\n"
            "class {K} extends {C} {{ {I}() {{ return {{ method: 'POST' }}; }} "
            "go() {{ return /*call*/fetch('/y', {{ ...super.{I}() }}); }} }}\nnew {K}().go();"
        ),
        False,
        True,
    ),
    "bound-to-itself": (
        "class {C} {{ constructor() {{ this.{I} = this.{I}.bind(this); }} {I}() {{ return {{}}; }} "
        + _GO.replace("{of}", "this.{I}()")
        + " }}\nnew {C}().go();",
        False,
        True,
    ),
    "only-declared-again": (
        "class {C} {{ {I}() {{ return {{}}; }} " + _GO.replace("{of}", "this.{I}()") + " }}"
        "\nclass {K} extends {C} {{ declare {I}: () => object; }}\nnew {K}().go();",
        True,
        True,
    ),
    "a-hook-the-class-leaves-empty": (
        "const {D} = {{}};\nclass {C} {{ {I}(o) {{}} " + _SENDS + " }}"
        "\nclass {K} extends {C} {{ {A}(o) {{ o.method = 'POST'; }} }}\nnew {K}().go();",
        False,
        True,
    ),
}


_POSTS = "{{ return {{ method: 'POST' }}; }}"
_POSTING = "() => ({{ method: 'POST' }})"
# A class whose method `go` spreads what its method returns, and a mixin that declares that method again.
_PLAIN = "class {C} {{ {I}() {{ return {{}}; }} " + _GO.replace("{of}", "this.{I}()") + " }}\n"
# A class that hands `go`'s init object to its hook before the call.
_HOOKED = "const {D} = {{}};\nclass {C} {{ {I}(o) {{}} " + _SENDS + " }}\n"
_MIXIN = _PLAIN + "const {K} = (Base) => class extends Base {{ {I}() " + _POSTS + " }};\n"
_OVERRIDDEN.update(
    {
        "mixed-in": (_MIXIN + "new ({K}({C}))().go();", False, False),
        "mixed-into-a-const": (_MIXIN + "const {S} = {K}({C});\nnew {S}().go();", False, False),
        "mixed-into-an-extends": (_MIXIN + "class {A} extends {K}({C}) {{}}\nnew {A}().go();", False, False),
        "mixed-into-a-subclass": (
            _MIXIN + "class {A} extends {C} {{}}\nconst {S} = {K}({A});\nnew {S}().go();",
            False,
            False,
        ),
        "mixed-in-through-a-list": (_MIXIN + "const [{S}] = [{C}].map({K});\nnew {S}().go();", False, False),
        "mixed-in-by-a-function": (
            _PLAIN + "function {K}(Base) {{ return class extends Base {{ {I}() " + _POSTS + " }}; }}"
            "\nnew ({K}({C}))().go();",
            False,
            False,
        ),
        "assigned-in-a-mixin": (
            _PLAIN
            + "const {K} = (Base) => class extends Base {{ constructor() {{ super(); this.{I} = "
            + _POSTING
            + "; }} }};\nnew ({K}({C}))().go();",
            False,
            False,
        ),
        "hook-of-a-mixin": (
            "const {D} = {{}};\nclass {C} {{ {I}(o) {{}} " + _SENDS + " }}"
            "\nconst {K} = (Base) => class extends Base {{ {I}(o) {{ o.method = 'POST'; }} }};\nnew ({K}({C}))().go();",
            False,
            False,
        ),
        "assigned-onto-the-prototype": (
            _PLAIN + "Object.assign({C}.prototype, {{ {I}() " + _POSTS + " }});\nnew {C}().go();",
            False,
            False,
        ),
        "assigned-onto-the-prototype-as-a-property": (
            _PLAIN + "Object.assign({C}.prototype, {{ {I}: " + _POSTING + " }});\nnew {C}().go();",
            False,
            False,
        ),
        "assigned-onto-the-prototype-by-name": (
            _PLAIN + "const {I} = " + _POSTING + ";\nObject.assign({C}.prototype, {{ {I} }});\nnew {C}().go();",
            False,
            False,
        ),
        "defined-on-the-prototype": (
            _PLAIN + "Object.defineProperty({C}.prototype, '{I}', {{ value: " + _POSTING + " }});\nnew {C}().go();",
            False,
            False,
        ),
        "defined-on-the-prototype-as-a-method": (
            _PLAIN + "Object.defineProperty({C}.prototype, '{I}', {{ value() " + _POSTS + " }});\nnew {C}().go();",
            False,
            False,
        ),
        "defined-on-the-prototype-as-a-getter": (
            _PLAIN + "Object.defineProperty({C}.prototype, '{I}', {{ get: () => " + _POSTING + " }});\nnew {C}().go();",
            False,
            False,
        ),
        "defined-among-others": (
            _PLAIN
            + "Object.defineProperties({C}.prototype, {{ {I}: {{ value: "
            + _POSTING
            + " }} }});\nnew {C}().go();",
            False,
            False,
        ),
        "assigned-onto-a-new-one": (
            _PLAIN + "Object.assign(new {C}(), {{ {I}() " + _POSTS + " }}).go();",
            False,
            False,
        ),
        "assigned-onto-the-instance": (
            _PLAIN + "const {S} = new {C}();\nObject.assign({S}, {{ {I}() " + _POSTS + " }});\n{S}.go();",
            False,
            False,
        ),
        "assigned-onto-a-literal-with-the-prototype": (
            _PLAIN + "Object.assign({{ __proto__: {C}.prototype }}, {{ {I}() " + _POSTS + " }}).go();",
            False,
            False,
        ),
        "written-on-a-literal-with-the-prototype": (
            _PLAIN + "const {S} = {{ __proto__: {C}.prototype }};\n{S}.{I} = " + _POSTING + ";\n{S}.go();",
            False,
            False,
        ),
        "assigned-onto-the-prototype-under-another-name": (
            _PLAIN + "const {A} = {C}.prototype;\nObject.assign({A}, {{ {I}() " + _POSTS + " }});\nnew {C}().go();",
            False,
            False,
        ),
        "defined-by-a-descriptor-held-elsewhere": (
            _PLAIN + "const {A} = {{ value: " + _POSTING + " }};\nObject.defineProperty({C}.prototype, '{I}', {A});"
            "\nnew {C}().go();",
            False,
            False,
        ),
        "defined-by-reflect": (
            _PLAIN + "Reflect.defineProperty({C}.prototype, '{I}', {{ value: " + _POSTING + " }});\nnew {C}().go();",
            False,
            False,
        ),
        "mixed-in-under-a-name": (
            _PLAIN + "function {K}(Base) {{ class {A} extends Base {{ {I}() " + _POSTS + " }} return {A}; }}"
            "\nnew ({K}({C}))().go();",
            False,
            False,
        ),
        "hook-given-by-a-getter": (
            _HOOKED
            + "class {K} extends {C} {{ get {I}() {{ return (o) => {{ o.method = 'POST'; }}; }} }}\nnew {K}().go();",
            False,
            False,
        ),
        "hook-a-getter-names": (
            _HOOKED
            + "function {A}(o) {{ o.method = 'POST'; }}\nclass {K} extends {C} {{ get {I}() {{ return {A}; }} }}"
            "\nnew {K}().go();",
            False,
            False,
        ),
        "hook-computed-as-a-text": (
            _HOOKED + "class {K} extends {C} {{ ['{I}'](o) {{ o.method = 'POST'; }} }}\nnew {K}().go();",
            False,
            False,
        ),
        "hook-computed-where-declared": (
            _HOOKED.replace("{I}(o) {{}}", "['{I}'](o) {{}}")
            + "class {K} extends {C} {{ {I}(o) {{ o.method = 'POST'; }} }}\nnew {K}().go();",
            False,
            False,
        ),
        "a-getter-only-declared": (
            _HOOKED + "declare class {K} extends {C} {{ get {I}(): any; }}\nnew {C}().go();",
            True,
            True,
        ),
        "computed-as-a-text": (
            _PLAIN + "class {K} extends {C} {{ ['{I}']() " + _POSTS + " }}\nnew {K}().go();",
            False,
            False,
        ),
        "computed-as-a-constant": (
            _PLAIN + "const {A} = '{I}';\nclass {K} extends {C} {{ [{A}]() " + _POSTS + " }}\nnew {K}().go();",
            False,
            False,
        ),
        "computed-unread": (
            _PLAIN + "let {A} = '{I}';\nclass {K} extends {C} {{ [{A}]() " + _POSTS + " }}\nnew {K}().go();",
            False,
            False,
        ),
    }
)
# A write under the method's name that gives the class's objects nothing: what it writes is no function, or what it
# writes on is no object of the class. The row is kept.
_UNRELATED = {
    "an-array": "export const {A} = (el) => {{ el.{I} = ['a']; }};",
    "a-text": "export const {A} = (el) => {{ el.{I} = `a${{1}}`; }};",
    "a-number": "export const {A} = (el) => {{ el.{I} = -1; }};",
    "an-object": "export const {A} = (el) => {{ el.{I} = {{ a: 1 }}; }};",
    "a-map": "export const {A} = (el) => {{ el.{I} = new Map(); }};",
    "a-choice": "export const {A} = (el, on) => {{ el.{I} = on ? [] : 'a'; }};",
    "a-comparison": "export const {A} = (el, v) => {{ el.{I} = v === 1; }};",
    "an-object-assigned-on": "export const {A} = (el) => {{ Object.assign(el, {{ {I}: [] }}); }};",
    "a-value-defined": "export const {A} = (el) => {{ Object.defineProperty(el, '{I}', {{ value: 'a' }}); }};",
    "onto-a-literal": "export const {A} = () => Object.assign({{}}, {{ {I}() {{}} }});",
    "onto-a-constant-literal": "const {S} = {{}};\nexport const {A} = (f) => {{ {S}.{I} = f; }};",
    "on-another-class": "class {K} {{}}\nexport const {A} = (f) => {{ new {K}().{I} = f; }};",
    "on-another-class's-instance": (
        "class {K} {{}}\nconst {S} = new {K}();\nexport const {A} = (f) => {{ {S}.{I} = f; }};"
    ),
    "on-another-prototype": "class {K} {{}}\nObject.assign({K}.prototype, {{ {I}() {{}} }});",
    "on-a-subclass-of-another": "class {K} {{}}\nclass {S} extends {K} {{}}\n{S}.prototype.{I} = () => 1;",
    "on-this-of-another": "class {K} {{ constructor(f) {{ this.{I} = f; }} }}\nnew {K}(1);",
    "a-mixin-of-another": (
        "class {K} {{}}\nconst {S} = (Base) => class extends Base {{ {I}() " + _POSTS + " }};\nnew ({S}({K}))();"
    ),
    "a-computed-other-name": "class {K} extends {C} {{ ['{A}']() " + _POSTS + " }}",
    "a-computed-other-constant": "const {A} = 'z';\nclass {K} extends {C} {{ [{A}]() " + _POSTS + " }}",
    "a-computed-symbol": "const {A} = Symbol('z');\nclass {K} extends {C} {{ [{A}]() " + _POSTS + " }}",
    "a-well-known-symbol": "class {K} extends {C} {{ [Symbol.iterator]() " + _POSTS + " }}",
}
_OVERRIDDEN.update(
    {f"unrelated-{name}": (_PLAIN + "new {C}().go();\n" + write, False, True) for name, write in _UNRELATED.items()}
)
# The declared type of what is written says it is no object of the class. The names are the ones a page often has.
_OVERRIDDEN.update(
    {
        "unrelated-typed-element": (
            _PLAIN.replace("{I}", "options")
            + "new {C}().go();\nexport const {A} = (el: HTMLSelectElement, v: any) => {{ el.options = v; }};",
            True,
            True,
        ),
        "unrelated-typed-class": (
            _PLAIN.replace("{I}", "defaults") + "new {C}().go();\nclass {K} {{ defaults: any; }}\n"
            "export const {A} = (o: {K}, v: any) => {{ o.defaults = v; }};",
            True,
            True,
        ),
        "typed-as-the-class": (
            _PLAIN.replace("{I}", "headers")
            + "const {S} = new {C}();\nconst {A} = (o: {C}, v: any) => {{ o.headers = v; }};"
            "\n{A}({S}, " + _POSTING + ");\n{S}.go();",
            True,
            False,
        ),
    }
)


# A class expression with a method `go`, and a mixin of the method it spreads.
_EXPRESSED = "class {M} {{ {I}() {{ return {{}}; }} " + _GO.replace("{of}", "this.{I}()") + " }}"
_MIX = "const {K} = (Base) => class extends Base {{ {I}() " + _POSTS + " }};\n"
_PUTS = "const {A} = {{ {I}: " + _POSTING + " }};\n"
# A method replaced: (the program, typed, whether the row is kept)
_REPLACED = {
    "mixed-into-a-named-expression": _MIX + "const {A} = " + _EXPRESSED + ";\nnew ({K}({A}))().go();",
    "mixed-into-an-assigned-expression": _MIX + "let {A};\n{A} = " + _EXPRESSED + ";\nnew ({K}({A}))().go();",
    "mixed-into-a-held-expression": _MIX + "const {A} = {{ held: " + _EXPRESSED + " }};\nnew ({K}({A}.held))().go();",
    "mixed-into-an-expression-where-it-is-written": _MIX + "new ({K}(" + _EXPRESSED + "))().go();",
    "mixed-into-a-returned-expression": _MIX + "const {S} = () => " + _EXPRESSED + ";\nnew ({K}({S}()))().go();",
    "assigned-with-a-spread-after": _PLAIN
    + _PUTS
    + "Object.assign({C}.prototype, {{ {I}: 1, ...{A} }});\nnew {C}().go();",
    "assigned-with-a-spread-in-a-later-source": _PLAIN
    + _PUTS
    + "Object.assign({C}.prototype, {{ {I}: 1 }}, {{ ...{A} }});\nnew {C}().go();",
    "assigned-with-a-later-source": _PLAIN
    + _PUTS
    + "Object.assign({C}.prototype, {{ {I}: 1 }}, {A});\nnew {C}().go();",
    "defined-with-a-spread-after": _PLAIN + "const {A} = {{ value: " + _POSTING + " }};\n"
    "Object.defineProperty({C}.prototype, '{I}', {{ value: 1, ...{A} }});\nnew {C}().go();",
    "and-assigned": _PLAIN + "const {S} = new {C}();\n{S}.{I} &&= " + _POSTING + ";\n{S}.go();",
    "and-assigned-by-element": _PLAIN + "const {S} = new {C}();\n{S}['{I}'] &&= " + _POSTING + ";\n{S}.go();",
    "hook-and-assigned": _HOOKED + "const {K} = new {C}();\n{K}.{I} &&= (o) => {{ o.method = 'POST'; }};\n{K}.go();",
    "written-on-this-by-a-prototype-function": _PLAIN.replace("go()", "constructor() {{ this.init(); }} go()")
    + "{C}.prototype.init = function () {{ this.{I} = "
    + _POSTING
    + "; }};\nnew {C}().go();",
    "written-through-a-constructor-that-returns-another": _PLAIN
    + "function {A}() {{ return new {C}(); }}\nconst {S} = new {A}();\n{S}.{I} = "
    + _POSTING
    + ";\n{S}.go();",
}
_OVERRIDDEN.update({name: (program, False, False) for name, program in _REPLACED.items()})
# The same forms where nothing replaces the method of the class that is run: the row is kept.
_UNREPLACED = {
    "a-mixin-of-another-beside-an-expression": _MIX
    + "const {A} = "
    + _EXPRESSED
    + ";\nclass {S} {{}}\nnew ({K}({S}))();\nnew {A}().go();",
} | {
    name: _PLAIN + "new {C}().go();\n" + write
    for name, write in {
        "a-spread-before": "export const {A} = (el, more) => Object.assign(el, {{ ...more, {I}: [] }});",
        "a-source-before": "export const {A} = (el, more) => Object.assign(el, more, {{ {I}: [] }});",
        "a-described-value-after": (
            "export const {A} = (el, more) => Object.defineProperty(el, '{I}', {{ ...more, value: [] }});"
        ),
        "a-list-and-assigned": "export const {A} = (el) => {{ el.{I} &&= []; }};",
        "this-by-another-prototype-function": "class {K} {{}}\n{K}.prototype.set = function (f) {{ this.{I} = f; }};",
        "on-what-a-constructor-function-makes": (
            "function {K}() {{ return; }}\nconst {S} = new {K}();\n{S}.{I} = (v) => v;"
        ),
    }.items()
}
_OVERRIDDEN.update({f"unrelated-{name}": (program, False, True) for name, program in _UNREPLACED.items()})


def _overridden_cases() -> list[Case]:
    cases = []
    for number, (name, (program, typed, kept)) in enumerate(_OVERRIDDEN.items()):
        names = {mark: f"{mark.lower()}{number}" for mark in ("A", "C", "D", "I", "K", "M", "S")}
        cases.append(replace(use(name, program.format(**names), ts=typed), kept=kept))
    # The class and the mixin in other modules; {N} keeps one case's names from another's.
    plain = (
        "export class C{N} {{ m{N}() {{ return {{}}; }} go() {{ return /*call*/fetch('/y', {{ ...this.m{N}() }}); }} }}"
    )
    mixin = "export const x{N} = (Base) => class extends Base {{ m{N}() {{ return {{ method: 'POST' }}; }} }};"
    # (the class's module, what use.js does, whether the row is kept)
    imported = "import {{ C{N} }} from './lib.js';\nimport {{ x{N} }} from './mix.js';\n"
    crossed = {
        "mixed-in-from-another-module": (plain, imported + "new (x{N}(C{N}))().go();", False),
        "mixed-in-under-an-import's-name": (
            plain,
            imported.replace("C{N} }}", "C{N} as D{N} }}") + "new (x{N}(D{N}))().go();",
            False,
        ),
        "mixed-in-from-a-default-export": (
            plain.replace("export class", "export default class"),
            imported.replace("{{ C{N} }}", "D{N}") + "new (x{N}(D{N}))().go();",
            False,
        ),
        "mixed-into-another-class-only": (
            plain,
            imported + "class O{N} {{}}\nnew (x{N}(O{N}))();\nnew C{N}().go();",
            True,
        ),
    }
    for number, (name, (module, body, kept)) in enumerate(crossed.items()):
        others = {"lib.js": module.format(N=number), "mix.js": mixin.format(N=number)}
        cases.append(replace(use(name, body.format(N=number), others=others), kept=kept))
    return cases


@pytest.mark.parametrize("table", [_inner_field_cases, _overridden_cases], ids=["inside-a-field", "overridden"])
def test_a_write_through_a_field_or_an_overriding_method_is_not_missed(
    table: Callable[[], list[Case]], typescript_toolchain: ts_bridge.Toolchain, tmp_path: Path
) -> None:
    cases = table()
    assert len({case.name for case in cases}) == len(cases)
    repo = git_init(tmp_path / "repo")
    write_tree(repo, tree(cases))
    scan = route_map.scan_frontend(repo, replace(JS_FRONTEND, clients=CLIENTS), typescript_toolchain)
    assert isinstance(scan, route_map.FrontendScan), scan
    ran = run_cases(tmp_path, repo, cases, typescript_toolchain)
    assert not ran["errors"]
    result = judge(cases, scan.calls, scan.problems, ran)
    assert result.requested == {case.name for case in cases}
    shown = "\n".join(f"{name}: {kind}\n{result.shown[name]}" for name, kind in list(result.violations.items())[:4])
    wrong = sorted(f"{name}: {kind}" for name, kind in result.violations.items())
    assert not wrong, "\n".join([str(len(wrong)), *wrong, shown])
