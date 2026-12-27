"use strict";
// `routes` mode: one hermetic Program and checker over the frontend. Finds every
// call to a configured API client, every call to a URL builder outside a client
// URL, and every string expression naming a WebSocket path, and evaluates each
// URL to path variants. Matching against backend routes happens in Python.
//
// Every question to the checker is a request to the compiler process, so
// whatever may ask one is async and awaited where it is called: the analysis
// runs one step at a time, in source order, and that order is the order of the
// output. Only requests are grouped (CheckerView.prefetchSymbols), never steps.

const path = require("path");
const { openCompiler } = require("./tsapi.cjs");
const { MemberWrites } = require("./member_writes.cjs");
const { SecondSenders } = require("./second_senders.cjs");
const {
  ProtocolError,
  unwrap: unwrapTypes,
  unwrapValue: unwrap,
  wrappedValue,
  calledMember,
  choicesOf,
  givesValue,
  isTransparent,
  valuesOf,
  isFreeze,
  nameText,
  memberNameText,
  lineColumn,
  callerName,
  callerPlace,
  isComponentName,
  containsJsxOutsideNestedFunctions,
  utf8DecodeError,
  readSourceText,
  identifiersIn,
  identifiersNamed,
  walkNodes,
  walkNodesAsync,
  wellFormed,
  truncate,
} = require("./common.cjs");

const DEFAULT_LIMITS = { max_url_variants: 16, max_eval_depth: 32 };
const RAW_MAX = 300;
const HOOK_NAME_RE = /^use[A-Z0-9]/;
// How far a reader of one value goes through its branches and names, or calls around a method; the walk over an init's
// copies has MAX_COPY_LINKS.
const MAX_COPY_HOPS = 8;
// The links of an init's copy walk, each a copy or a name handed on: far past what people write, and on every way
// round the walk's recursion, so it bounds the stack too.
const MAX_COPY_LINKS = 64;
const HTTP_METHODS = new Set(["GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS", "TRACE"]);
// Every kind of node that renameEdgesOf or heldAs answers for: they are shown no other. tests/test_rename_kinds.py
// fails on an edge from a kind left out.
const RENAMING_KINDS = [
  "ImportSpecifier", "ExportSpecifier", "ImportClause", "ExportAssignment", "ImportEqualsDeclaration", "BinaryExpression",
  "CallExpression", "PropertyAssignment", "ShorthandPropertyAssignment", "PropertyDeclaration", "GetAccessor",
  "FunctionDeclaration", "ClassDeclaration", "BindingElement", "VariableDeclaration", "Parameter",
];
const CLIENT_KINDS = ["call", "options", "instance", "global", "method"];
// The packages whose instances take a request as `(url, config)` as well as one object.
const URL_FIRST_PACKAGES = new Set(["axios", "ky"]);

function packageName(specifier) {
  return specifier.split("/").slice(0, specifier.startsWith("@") ? 2 : 1).join("/");
}
// The members of an `instance` client that make a request, each to the method it
// sends; axios's `…Form` ones send a form body. `request` reads its method from
// its config object and is not listed.
const INSTANCE_VERBS = new Map([
  ...["get", "post", "put", "patch", "delete", "head", "options"].map((verb) => [verb, verb.toUpperCase()]),
  ...["post", "put", "patch"].map((verb) => [`${verb}Form`, verb.toUpperCase()]),
]);
// The built-in `fetch`, for a call of it in a client that no config names.
const BUILTIN_FETCH = Object.freeze({ kind: "global", label: "fetch", urlArg: 0, initArg: 1, basePath: "", defaultMethod: "GET" });
const GLOBAL_OBJECTS = new Set(["window", "globalThis", "self", "global"]);
const INSTANCE_REQUEST = "request";
// The member of an instance that a call names by a key nobody can read: `api[method](url)`. Written as the method it
// sends, since every reader takes a member's name for that.
const UNREAD_MEMBER = "unknown";
const URL_WRAPPERS = new Set(["URL", "Request", "String", "encodeURI"]);
// String members that leave a URL sent where its text says.
const URL_RESHAPERS = new Set(["replace", "replaceAll", "trim", "trimStart", "trimEnd", "toString"]);
const MENTIONS_FETCH = /\bfetch\b/;
// How many writes may be applied while reading what one write of a URL adds to it. A query built in another variable
// has one application for each of its writes; a URL that adds itself applies every earlier write again, so twice as
// many for each.
const MAX_NESTED_WRITES = 256;
// How many values, writes and sets of a method may be read to learn what a client, or one call in it, does to an init.
// Each variable is read once, so only variables that take each other in a circle, or methods handed on through many of
// them, whose sets multiply, come near it.
const MAX_INIT_STEPS = 20000;
const ASSIGNS_FETCH = /\bfetch\s*(?:\|\||\?\?)?=(?![=>])/;
// What an expression holds of the built-in `fetch`: it, so a call of it is a request, or it beside something else.
const IS_FETCH = "is";
const MAY_FETCH = "may";
// What a replacement of `fetch` does to its caller's method, worst last: the two above UNPROVEN are certain.
const [KEPT, UNPROVEN, FORCED, DROPPED] = [0, 1, 2, 3];
const SENDS = {
  [FORCED]: "sends the requests of a replaced global `fetch` with another method than its caller gave",
  [DROPPED]: "sends the requests of a replaced global `fetch` without the method its caller gave",
};
// The options of a client entry, each with its default, which an entry that does not set it holds too; `base_path` has
// `baseGiven` instead. An option that the entry's kind does not have holds its default or null.
const UNSET_OPTIONS = [["defaultMethod", "GET"], ["urlArg", 0], ["initArg", 1], ["optionsArg", 0], ["urlProperty", "url"], ["methodProperty", null], ["sameOriginOnly", false]];
const WRITES_BASE_URL = /\.baseURL\s*(?:\?\?=|\|\|=|=(?![=>]))/;
// What a client puts before a URL it is given: `path`, null where not all of it is known, and `adds` where something is
// certainly put there. OPEN stands for one that is being read.
const PATH_NOT_KNOWN = Object.freeze({ adds: false, path: null });
const OPEN = Symbol("open");
// The methods of a string that read it and give no part of it.
const STRING_TESTS = new Set(["startsWith", "endsWith", "includes", "indexOf", "lastIndexOf", "search", "charAt", "charCodeAt"]);
// Methods a client may send beside its request, as a preflight.
const PROBE_METHODS = new Set(["HEAD", "OPTIONS"]);
// A path, also behind an origin, that has not reached its query.
const PATH_BEFORE = /^(?:(?:[a-z][a-z\d+.-]*:)?\/\/[^/?#]*)?\/[^?#]*$/i;
const GLOBAL_BASES = new Set([
  "Error", "TypeError", "RangeError", "SyntaxError", "ReferenceError", "EvalError", "URIError", "AggregateError",
  "Element", "Node", "EventTarget", "Event", "CustomEvent", "Array", "Map", "Set", "WeakMap", "WeakSet", "Promise", "Object",
]);
const HTML_ELEMENTS = new Set([
  "HTMLAnchorElement", "HTMLAreaElement", "HTMLAudioElement", "HTMLBaseElement", "HTMLBodyElement", "HTMLBRElement",
  "HTMLButtonElement", "HTMLCanvasElement", "HTMLDataElement", "HTMLDataListElement", "HTMLDetailsElement",
  "HTMLDialogElement", "HTMLDirectoryElement", "HTMLDivElement", "HTMLDListElement", "HTMLElement",
  "HTMLEmbedElement", "HTMLFieldSetElement", "HTMLFontElement", "HTMLFormElement", "HTMLFrameElement",
  "HTMLFrameSetElement", "HTMLHeadElement", "HTMLHeadingElement", "HTMLHRElement", "HTMLHtmlElement",
  "HTMLIFrameElement", "HTMLImageElement", "HTMLInputElement", "HTMLLabelElement", "HTMLLegendElement",
  "HTMLLIElement", "HTMLLinkElement", "HTMLMapElement", "HTMLMarqueeElement", "HTMLMediaElement", "HTMLMenuElement",
  "HTMLMetaElement", "HTMLMeterElement", "HTMLModElement", "HTMLObjectElement", "HTMLOListElement",
  "HTMLOptGroupElement", "HTMLOptionElement", "HTMLOutputElement", "HTMLParagraphElement", "HTMLParamElement",
  "HTMLPictureElement", "HTMLPreElement", "HTMLProgressElement", "HTMLQuoteElement", "HTMLScriptElement",
  "HTMLSelectElement", "HTMLSlotElement", "HTMLSourceElement", "HTMLSpanElement", "HTMLStyleElement",
  "HTMLTableCaptionElement", "HTMLTableCellElement", "HTMLTableColElement", "HTMLTableElement",
  "HTMLTableRowElement", "HTMLTableSectionElement", "HTMLTemplateElement", "HTMLTextAreaElement", "HTMLTimeElement",
  "HTMLTitleElement", "HTMLTrackElement", "HTMLUListElement", "HTMLUnknownElement", "HTMLVideoElement",
]);
const PLATFORM_NAMES = new Set([
  "Response", "Request", "Headers", "URL", "URLSearchParams", "FormData", "Blob", "ReadableStream", "AbortController", "AbortSignal", "fetch",
  ...GLOBAL_BASES,
]);
// A URL another service serves: it has a scheme, or starts with `//`.
const ABSOLUTE_URL_RE = /^(?:[a-z][a-z0-9+.-]*:|\/\/)/i;
// An absolute URL of the machine the page runs on, where an app's own backend is developed.
const LOOPBACK_URL_RE = /^(?:[a-z][a-z0-9+.-]*:)?\/\/(?:[^/@?#]*@)?(?:localhost|127\.0\.0\.1|0\.0\.0\.0|\[::1\])(?=[:/?#]|$)/i;
// Highest first: a variant's origin is the strongest source that shaped it.
const ORIGIN_RANK = ["prop_flow", "builder", "conditional", "const", "literal"];
// Wrappers whose first argument is the component itself.
const COMPONENT_WRAPPERS = new Set(["memo", "forwardRef"]);
const OBJECT_WRITERS = new Set(["Object.assign", "Object.defineProperty", "Object.defineProperties", "Reflect.set", "Reflect.defineProperty", "Reflect.deleteProperty"]);
// A callee whose name may denote a client but whose declaration the checker
// cannot find: reported, never silently skipped.
const UNRESOLVED = Symbol("unresolved client");
const ANY_PROPERTY = Symbol("any property name");
// A computed property key the evaluator cannot read: it may be any name.
const UNKNOWN_KEY = Symbol("unknown key");
const WHITESPACE_RE = /\s/;
// A text before a URL that names a server and leaves the URL's own path: a scheme or none, `//` and what follows, or the
// port after a host nobody can read.
const ORIGIN_RE = /^(?:(?:[a-z][a-z0-9+.-]*:)?\/\/|:\d*(?=\/|$))[^?#]*$/i;

function requireString(request, key, { nullable = false } = {}) {
  const value = request[key];
  if (nullable && (value === null || value === undefined)) return null;
  if (typeof value !== "string" || value === "") {
    throw new ProtocolError(`${key} must be a non-empty string, got ${JSON.stringify(value)}`);
  }
  return value;
}

function optionalIndex(spec, key, where) {
  if (!(key in spec) || spec[key] === null) return null;
  if (!Number.isInteger(spec[key]) || spec[key] < 0) {
    throw new ProtocolError(`${where}.${key} must be a non-negative integer, got ${JSON.stringify(spec[key])}`);
  }
  return spec[key];
}

function validateClients(raw) {
  if (!Array.isArray(raw)) throw new ProtocolError("clients must be an array");
  return raw.map((spec, i) => {
    const where = `clients[${i}]`;
    if (!spec || typeof spec !== "object") throw new ProtocolError(`${where} must be an object`);
    if (!CLIENT_KINDS.includes(spec.kind)) {
      throw new ProtocolError(`${where}.kind must be one of ${CLIENT_KINDS.join(", ")}, got ${JSON.stringify(spec.kind)}`);
    }
    const named =
      spec.kind === "global"
        ? ["name"]
        : [spec.package === undefined ? "module" : "package", "export", ...(spec.kind === "method" ? ["member"] : [])];
    for (const key of [...named, "default_method"]) {
      if (typeof spec[key] !== "string" || spec[key] === "") {
        throw new ProtocolError(`${where}.${key} must be a non-empty string`);
      }
    }
    const basePath = spec.base_path === undefined ? "" : spec.base_path;
    if (typeof basePath !== "string" || (basePath !== "" && !basePath.startsWith("/"))) {
      throw new ProtocolError(`${where}.base_path must be a string starting with "/", got ${JSON.stringify(spec.base_path)}`);
    }
    if (spec.method_property !== undefined && (typeof spec.method_property !== "string" || spec.method_property === "")) {
      throw new ProtocolError(`${where}.method_property must be a non-empty string`);
    }
    if (spec.same_origin_only !== undefined && typeof spec.same_origin_only !== "boolean") {
      throw new ProtocolError(`${where}.same_origin_only must be a boolean, got ${JSON.stringify(spec.same_origin_only)}`);
    }
    const out = {
      kind: spec.kind,
      module: spec.kind === "global" || spec.package !== undefined ? null : spec.module,
      package: spec.package === undefined ? null : spec.package,
      export: spec.kind === "global" ? null : spec.export,
      member: spec.kind === "method" ? spec.member : null,
      label:
        spec.kind === "global"
          ? spec.name
          : spec.kind === "method"
            ? `${spec.export}.${spec.member}`
            : spec.package !== undefined && spec.export === "default"
              ? spec.package
              : spec.export,
      defaultMethod: spec.default_method.toUpperCase(),
      urlArg: optionalIndex(spec, "url_arg", where),
      initArg: optionalIndex(spec, "init_arg", where),
      optionsArg: optionalIndex(spec, "options_arg", where),
      urlProperty: typeof spec.url_property === "string" ? spec.url_property : null,
      methodProperty: typeof spec.method_property === "string" ? spec.method_property : null,
      basePath: basePath.replace(/\/+$/, ""),
      // `base_path = ""` is set: the backend gets the URL as the client is given it.
      baseGiven: spec.base_path !== undefined,
      sameOriginOnly: spec.same_origin_only === true,
    };
    if ((out.kind === "call" || out.kind === "global" || out.kind === "method") && out.urlArg === null) {
      throw new ProtocolError(`${where}: a ${out.kind} client needs url_arg`);
    }
    if (out.kind === "options" && (out.optionsArg === null || out.urlProperty === null)) {
      throw new ProtocolError(`${where}: an options client needs options_arg and url_property`);
    }
    return out;
  });
}

function validateLimits(raw) {
  const limits = { ...DEFAULT_LIMITS };
  if (raw === undefined || raw === null) return limits;
  if (typeof raw !== "object") throw new ProtocolError("limits must be an object");
  for (const key of Object.keys(DEFAULT_LIMITS)) {
    if (key in raw) {
      if (!Number.isInteger(raw[key]) || raw[key] < 1) {
        throw new ProtocolError(`limits.${key} must be a positive integer, got ${JSON.stringify(raw[key])}`);
      }
      limits[key] = raw[key];
    }
  }
  return limits;
}

function validate(request) {
  const files = request.files;
  if (
    !Array.isArray(files) ||
    !files.every((f) => f && typeof f.path === "string" && f.path !== "" && typeof f.is_test === "boolean")
  ) {
    throw new ProtocolError('files must be an array of {"path": non-empty string, "is_test": boolean}');
  }
  const builderModules = request.builder_modules === undefined ? [] : request.builder_modules;
  if (!Array.isArray(builderModules) || !builderModules.every((m) => typeof m === "string" && m !== "")) {
    throw new ProtocolError("builder_modules must be an array of non-empty strings");
  }
  const packages = request.packages === undefined ? [] : request.packages;
  if (!Array.isArray(packages) || !packages.every((n) => typeof n === "string" && n !== "")) {
    throw new ProtocolError("packages must be an array of non-empty strings");
  }
  const marker = request.websocket_marker;
  if (marker !== null && marker !== undefined && (typeof marker !== "string" || marker === "")) {
    throw new ProtocolError("websocket_marker must be a non-empty string or null");
  }
  const propose = request.propose_wrappers === undefined ? false : request.propose_wrappers;
  if (typeof propose !== "boolean") throw new ProtocolError("propose_wrappers must be a boolean");
  const setAside = request.set_aside_replaced === undefined ? false : request.set_aside_replaced;
  if (typeof setAside !== "boolean") throw new ProtocolError("set_aside_replaced must be a boolean");
  const testRule = request.test_rule;
  if (!testRule || !Array.isArray(testRule.dirs) || typeof testRule.name !== "string") {
    throw new ProtocolError('test_rule must be {"dirs": array of strings, "name": string}');
  }
  return {
    testDirs: new Set(testRule.dirs),
    testName: new RegExp(testRule.name),
    repoRoot: path.resolve(requireString(request, "repo_root")),
    frontendRoot: path.resolve(requireString(request, "frontend_root")),
    tsconfig: requireString(request, "tsconfig", { nullable: true }),
    files,
    clients: validateClients(request.clients),
    builderModules,
    packages: new Set(packages),
    marker: marker || null,
    limits: validateLimits(request.limits),
    proposeWrappers: propose,
    setAsideReplaced: setAside,
  };
}

// One line: the compiler process reports a failure with its Go stack.
function errorText(err) {
  const text = err && typeof err.message === "string" ? `${err.name || "Error"}: ${err.message}` : String(err);
  return text.split("\n", 1)[0];
}

// What the test of a branch may name for loading a CommonJS file to run it: `typeof module !== "undefined"`, a UMD's
// `define.amd`.
const MODULE_SYSTEM_NAMES = new Set(["module", "exports", "require", "define", "amd", "undefined"]);

const isWellFormed = (s) => s === wellFormed(s);

// Where a reply names the first of several places, or reads one of several declarations of a name, "first" is by
// path: nothing may follow from the order the request lists the files in.
const byPath = (a, b) => (a.path < b.path ? -1 : a.path > b.path ? 1 : 0);

async function run(ts, request) {
  const req = validate(request);
  const t0 = Date.now();
  const failures = [];
  // The compiler takes requests as JSON, which cannot carry a lone surrogate,
  // so such a path stays out of the program (collectSources reports it).
  const readable = req.files.filter((f) => isWellFormed(f.path));
  // The program orders by its files the declarations of one name: a global two scripts declare, a union's member.
  const sorted = { ...req, files: [...readable].sort(byPath) };
  const { compiler, configReads } = await openCompiler(ts, sorted, failures, readSourceText);
  try {
    const tProgram = Date.now();
    const analyzer = new RoutesAnalyzer(ts, compiler, req, failures);
    await analyzer.analyze();
    const proposal = req.proposeWrappers ? await analyzer.proposeWrappers() : null;
    const tExtract = Date.now();
    return {
      protocol: 1,
      mode: "routes",
      typescript_version: ts.version,
      calls: analyzer.calls,
      unresolved: analyzer.unresolved,
      limitations: analyzer.limitations,
      missing_client_modules: analyzer.missingClientModules,
      fetch_sites: analyzer.fetchSites,
      // The name each entry of `clients` goes by, in the request's order.
      client_names: analyzer.req.clients.map((spec) => spec.label),
      ...(proposal === null ? {} : { wrappers: proposal.wrappers, refused_wrappers: proposal.refused, unproven_patches: proposal.unproven_patches }),
      files_failed: failures,
      program_reads: await compiler.programReads(readSourceText),
      config_reads: configReads(),
      timings_ms: { program: tProgram - t0, extract: tExtract - tProgram },
    };
  } finally {
    await compiler.close();
  }
}

const CODE_FILE_RE = /\.[cm]?[jt]sx?$/i;

// The options by which axios and ky take a prefix with the request.
const BASE_URL_KEYS = new Set(["baseURL", "prefix", "prefixUrl"]);

class RoutesAnalyzer {
  constructor(ts, compiler, req, failures) {
    this.ts = ts;
    this.compiler = compiler;
    this.program = compiler;
    this.checker = compiler.checker;
    this.req = req;
    this.canonical = compiler.canonical;
    this.failures = failures;
    this.calls = [];
    this.unresolved = [];
    this.limitations = [];
    this.missingClientModules = [];
    // Each call that is or may be of the global `fetch`, where it is written; a row may stand at a caller of the function it is in.
    this.fetchSites = [];
    this.clientByDecl = new Map(); // declaration node -> client spec
    this.configured = []; // [declaration node, spec] of every configured client: two may name one declaration
    this.madeClients = new Map(); // declaration of a client written as a call -> { fn, args }: the function that call makes, and its maker's parameters
    this.makerArgs = new Map(); // what initUses reads now: parameter of the client's maker -> what the client is made with
    this.clientModules = new Set(); // the file names of the configured clients' modules
    this.builderByDecl = new Map(); // declaration node -> exported builder name
    this.clientNames = new Set();
    this.fetchNames = new Map(); // name -> the nameKeys under it that may hold `fetch`, see heldFetchNames
    this.takers = new Map(); // name -> [from, to] ends where `to` takes what `from`, of that name, holds
    this.replacedInput = null; // replacementInput(), found on first use
    this.replacements = null; // fetchReplacements(), set with it
    this.fetchAnswers = new Map(); // expression -> fetchIn
    this.returnTests = new Map(); // return value -> testsAbove it in its function
    this.leavingIfCache = new WeakMap(); // block or `switch` clause -> leavingIfs
    this.firstLeavingCache = new WeakMap(); // statement list -> firstLeaving
    this.inputAt = new Map(); // a request a replacement makes, of whose URL only part is passed on -> the parameters that hold the input
    this.openClientNames = new Set(); // clientNames that no private method client alone accounts for
    this.forwarders = new Map(); // private method -> its call sites, or null
    this.fieldProofs = new Map(); // field declaration -> provenField result
    this.valueUseCache = new Map(); // class or function declaration -> valueUses
    this.identifierCache = new WeakMap(); // function or source file -> name -> its identifiers, for refsOf
    this.topValues = null; // name -> the top-level declarations that give it a value, built on first use
    this.sharedNames = new Map(); // name -> sharedDecls
    this.variableValues = new Map(); // declaration -> variableValue
    this.thisUses = new Map(); // class -> thisUse result
    this.classIndexValue = null;
    this.methodClasses = []; // [{spec, classes}] for each resolved method client
    this.subclassedSpecs = new Set(); // method specs whose calls are not read
    this.privateHosts = new Map(); // private member name -> the classes of the method clients declaring it
    this.globalClients = new Map(); // global function name -> client spec
    this.calledFetches = new Map(); // fetch spec -> the spec of it through `.call`
    this.noInits = new Map(); // client function with no parameter for an init -> what stands for that init
    this.helperRequests = new Map(); // helper read through no circle -> helperRequest
    this.circleRequests = new Map(); // any other -> helperRequest of a question that starts at it
    this.packageClients = []; // instance clients imported from an npm package
    this.packageNames = new Set(); // names that may hold one of them, see heldPackageNames
    this.builderNames = new Set();
    this.consumed = new Set(); // expression nodes read while evaluating a client or builder URL
    this.handledRefs = new Set(); // client identifiers that are the callee of a read call
    this.callSites = new Map(); // function node -> call and JSX sites, built on demand
    this.defaultPropsOf = new Map(); // component function -> whether its defaultProps are written
    this.namedSites = null; // siteIndex, built on demand
    this.sources = []; // [{sf, path, isTest}]
    this.sourcesByPath = []; // the same, for a walk whose reply names the first of what it finds
    // `sources` and sourcesByPath, each with what the clients read that is not scanned: for what a client does, not
    // for its calls.
    this.readSources = [];
    this.readByPath = [];
    this.limitationKeys = new Set();
    this.renameEdges = null; // [{from, to, wrapper, exported, copy, ends}], built on first use
    this.writtenProperties = null; // [{key, held}], built on first use
    this.rootNames = new WeakMap(); // aliasNames result -> the names it started from
    this.memberNameCache = new WeakMap(); // clientNames set -> the names that may be properties
    this.bareResolutions = new Map(); // importer directory and bare specifier -> the file it resolves to, or null
    this.resolvedReexports = new Map(); // the same key, for the default re-exports and default imports moduleNames reads
    this.importedModuleCache = new Map(); // directory, specifier and load kind -> the module when its default is a client
    this.writeTargetCache = new WeakMap(); // source file -> its assigned identifiers by name
    this.fileFactCache = new WeakMap(); // source file -> fileFacts
    this.boundNameCache = new WeakMap(); // scope node -> the names it binds
    this.scopeCache = new WeakMap(); // node -> the nearest scope at or above it
    this.exportedNameCache = new WeakMap(); // scope node -> the names it declares as exports
    this.localKeys = new WeakMap(); // scope node -> name -> its nameKey
    this.memberWrites = new MemberWrites(this);
    this.secondSenders = new SecondSenders(this);
    this.overrides = new Map(); // a class member -> readOverrides of it
    this.redeclared = new Map(); // a class member -> the class that calls it -> redeclaredAt
    this.comparing = new Set(); // the declarations agreedValue is comparing
    this.aroundWrites = new Map(); // a literal's property -> writtenAround of it
    this.writesByName = new Map(); // a member name -> writesNamed of it
    this.mixedByName = null; // the members of the classes of an opaque base, by name
    this.handedNames = null; // readHandedNames
    this.spreadAnswers = new Map(); // a member spread, the name and where it is asked -> whether it may give it
    this.openKeys = new Map(); // expression -> constantKey's open reading of it
    this.writtenKeys = new Map(); // a written computed key -> its constantKey
    this.keyReads = []; // the open readings, in the order they began
    this.keyReader = null; // the reading that is evaluating now
    this.initUseCache = new Map(); // client spec -> initUses; holds only for the clients known when it was read
    this.originCaches = null; // initUseCache, helperRequests and circleRequests of the reading behindOrigins
    this.readsOrigins = false;
    this.metOrigin = false; // whether a written origin stood before a client's URL anywhere
    this.helperClients = new Map(); // helper -> (its URL and init parameters and base path -> the client spec it is read as)
    this.prefixedOnce = new Map(); // client spec -> prefixesWhereMissing
    this.packageRequests = new Map(); // "axios" or "ky" -> the spec of its requests where no config names it
    // Of boundedInit's walk, else null: `steps` read, `deepest` (the most links it has been asked to follow since
    // perVariable last reset it), `deep` (that was more than it follows), `made` (declaration -> what perVariable kept
    // of it) and `met`, the variables and helpers it came to while their values were being read.
    this.initWalk = null;
    this.spreading = new Set(); // the variables whose own init is being read
    this.otherInits = new WeakMap(); // declaration of an init -> what mayBeOther and truthyWhenGiven answered
    this.assignments = new WeakMap(); // declaration of a variable -> assignmentsOf
    this.writeIds = new WeakMap(); // declaration of a variable -> writingNames
    this.methodsAt = new WeakMap(); // node -> init, property and caller's spelling -> methodAt
    this.initWriteCache = new WeakMap(); // init parameter -> property -> initWrites
    this.everyClientInit = null; // clientInits of every client, for asksFor
    this.openQuestions = new WeakMap(); // node -> question `asking` is answering about it -> its place among those
    this.openCount = 0;
    this.firstMet = Infinity; // the earliest place of a question met again
    this.askedAgain = 0; // how often `asking` met a question it was answering
    this.dynamicScopeFiles = new WeakMap(); // source file -> whether it has a direct `eval` or a `with`
    this.defaultClientCache = new WeakMap(); // clientNames set -> whether a module's default is a client
    this.failedFiles = new Set(); // files already reported by perFile
    this.baseClientFns = new Set(); // functions of the configured clients, while wrappers are proposed
    this.shiftedSpecs = new Map(); // global spec -> the spec of its `.call(thisArg, ...)`
    this.urlFirstSpecs = new Map(); // instance spec -> the spec of its `(url, config)` form
    this.baseUrlWritten = null; // whether the program writes a `baseURL`, once asked
  }

  async analyze() {
    await this.collectSources();
    await this.resolveBareReexports();
    await this.resolveClients();
    await this.refuseMethodClasses();
    await this.resolveBuilders();
    this.clientNames = await this.aliasNames(this.clientNames);
    this.fetchNames = await this.heldFetchNames();
    this.packageNames = await this.heldPackageNames();
    this.openClientNames = await this.aliasNames(this.openClientNames);
    this.builderNames = await this.aliasNames(this.builderNames);
    await this.perFile((src) => this.walkClientCalls(src));
    await this.perFile((src) => this.walkClientReferences(src));
    await this.perFile((src) => this.walkBuilderCalls(src));
    if (this.req.marker) await this.walkWebSockets();
    await this.reportMissingBasePaths();
  }

  // A `call` or `method` client that puts a path before its URL, and whose config sets no `base_path`, has rows without
  // that path: said once, at the client. The rows stay as the config reads them. The path is named where all of it is
  // known, what every client and helper under the client adds included, and where its ways put different paths, that
  // no one `base_path` fits.
  async reportMissingBasePaths() {
    const said = new Set(); // functions
    for (const [decl, spec] of this.configured) {
      if ((spec.kind !== "call" && spec.kind !== "method") || spec.baseGiven) continue;
      const fn = this.clientFunction(decl);
      if (!fn || !this.ts.bodyOf(fn) || said.has(fn)) continue;
      const sent = await this.guardedAt(decl, () => this.pathOfClient(spec, new Map()));
      if (!sent?.adds) continue;
      said.add(fn);
      const named = sent.differ ? { paths_differ: true } : sent.path === null ? {} : { base_path: sent.path };
      this.addUnresolved(this.sourceOf(decl), decl.name || decl, spec.label, "base_path_missing", null, named);
    }
  }

  declarationsOf(spec) {
    return this.configured.filter(([, each]) => each === spec).map(([decl]) => decl);
  }

  // pathBefore of every declaration of the client `spec`, for its URL parameter.
  async pathOfClient(spec, seen) {
    const ways = [];
    let open = false;
    for (const decl of this.declarationsOf(spec)) {
      const sent = await this.pathBefore(this.clientFunction(decl), spec.urlArg, seen);
      if (sent === OPEN) open = true;
      else if (sent) ways.push(sent);
    }
    return everyWay(ways) || (open ? OPEN : null);
  }

  // What `fn` puts before its parameter `index` on the way to a request, through every client and helper it hands it
  // to: null where no request carries it, OPEN where it is being read already. `seen`: each parameter's answer.
  async pathBefore(fn, index, seen) {
    const param = fn?.parameters[index];
    if (!param || !this.ts.isIdentifier(param.name) || !this.ts.bodyOf(fn)) return null;
    if (seen.has(param)) return seen.get(param);
    seen.set(param, OPEN);
    const ways = [];
    for (const call of this.fileFacts(fn.getSourceFile()).calls) {
      if (call.pos >= fn.pos && call.end <= fn.end) ways.push(...(await this.waysSent(call, param, seen)));
    }
    const sent = everyWay(ways);
    seen.set(param, sent);
    return sent;
  }

  // The ways `call` sends the parameter `param` to a request, each as the path put before it from there on.
  async waysSent(call, param, seen) {
    const request = await this.requestFrom(call);
    if (request) {
      const carried = request.url ? await this.carried(request.url, param) : [];
      return carried.length === 0 ? [] : pathsThrough(await this.pathUnder(request, seen), carried);
    }
    const helper = await this.helperOf(call);
    if (!helper) return [];
    const ways = [];
    for (const [index, arg] of call.arguments.entries()) {
      if (this.ts.isSpreadElement(arg)) break;
      const carried = await this.carried({ expr: arg, env: new Map() }, param);
      if (carried.length === 0) continue;
      const under = await this.pathBefore(helper.fn, index, seen);
      // A helper that sends none of it, as a logger, is no way to a request.
      if (under) ways.push(...pathsThrough(under, carried));
    }
    return ways;
  }

  // The request `call` makes: { url, known, receiver } of a client, the built-in `fetch` whether or not a config names
  // it, or { url, under } of an axios instance that no config names, `under` what it puts before its URL. Null for any
  // other call.
  async requestFrom(call) {
    const ts = this.ts;
    const callee = unwrap(ts, call.expression);
    const member = ts.isPropertyAccessExpression(callee) || ts.isElementAccessExpression(callee);
    const receiver = member ? callee.expression : callee;
    const known = await this.requestIn(call);
    if (known) {
      if (known.spec === UNRESOLVED) return null;
      return { url: await this.requestUrl(known.call, known.spec, known.verb), known, receiver };
    }
    const verb = member ? await this.requestMember(callee) : INSTANCE_REQUEST;
    const under = verb && call.arguments[0] && (await this.axiosPath(receiver));
    if (!under) return null;
    // `axios(url, config)` and `axios({ url })`
    const whole = await this.objectLiteralOf(call.arguments[0], new Map(), 0);
    return { url: await this.requestUrl(call, { kind: "instance" }, whole ? INSTANCE_REQUEST : "get"), under };
  }

  // What the client a request goes to puts before the URL it is given.
  async pathUnder({ under, known, receiver }, seen) {
    if (under) return under;
    const { spec } = known;
    if (spec.kind === "global") return pathAdded("");
    const entry = spec.of || spec;
    if (entry.baseGiven) return pathAdded(entry.basePath);
    const kind = spec.rowKind || spec.kind;
    if (kind === "instance") return this.instancePath(known, receiver, seen);
    if (kind === "options") return PATH_NOT_KNOWN;
    return (await this.pathOfClient(spec, seen)) || PATH_NOT_KNOWN;
  }

  // What an instance without a `base_path` puts before its URL: the `baseURL` of axios or of what `create` made, or
  // what the request member adds where the instance is written as an object.
  async instancePath({ spec, verb }, receiver, seen) {
    const instance = spec.of || spec;
    if (instance.package !== null) {
      return (await this.axiosPath(receiver)) || (instance.package === "axios" ? this.axiosDefaultPath() : pathAdded(""));
    }
    const ways = [];
    for (const decl of this.declarationsOf(instance)) {
      const value = this.ts.isExportAssignment(decl) ? decl.expression : decl.initializer;
      const made = value && (await this.axiosPath(value));
      const member = made ? null : this.instanceMembers(decl).find((m) => m.name === (verb || INSTANCE_REQUEST));
      const sent = made || (member ? await this.pathBefore(member.fn, 0, seen) : null);
      if (sent === OPEN) return OPEN;
      ways.push(sent || PATH_NOT_KNOWN);
    }
    return everyWay(ways) || PATH_NOT_KNOWN;
  }

  // What axios puts before the URL of a request of `expr`, which is axios itself or what its `create` made; null where
  // it is neither.
  async axiosPath(expr) {
    const origin = await this.instanceOrigin(expr);
    if (origin?.from !== "axios") return null;
    let path = this.axiosDefaultPath();
    for (const call of origin.made) {
      if (unwrap(this.ts, call.expression).name.text !== "create") return null;
      const [options] = call.arguments;
      if (options && (await this.maySetBaseUrl(options))) path = await this.createdPath(options);
    }
    return path;
  }

  // axios, and what `create` makes with no `baseURL`, take the URL as it is, unless the program writes a `baseURL`.
  axiosDefaultPath() {
    return this.writesBaseUrl() ? PATH_NOT_KNOWN : pathAdded("");
  }

  // Whether the program writes a `baseURL`, as `axios.defaults.baseURL = …` or an interceptor does: which requests take
  // it is not followed.
  writesBaseUrl() {
    this.baseUrlWritten ??= this.readSources.some((src) => !src.isTest && WRITES_BASE_URL.test(src.sf.text));
    return this.baseUrlWritten;
  }

  // The path that the `baseURL` in these options of `axios.create` puts before a URL, where they write one.
  async createdPath(options) {
    const ts = this.ts;
    const object = await this.constValue(options);
    if (this.writesBaseUrl() || !ts.isObjectLiteralExpression(object) || (await this.writeOf(options, "baseURL", false))) return PATH_NOT_KNOWN;
    if (!object.properties.every((p) => !ts.isSpreadAssignment(p) && nameText(ts, p.name) !== null)) return PATH_NOT_KNOWN;
    const property = object.properties.find((p) => nameText(ts, p.name) === "baseURL");
    let value = null;
    if (property && ts.isPropertyAssignment(property)) value = property.initializer;
    else if (property && ts.isShorthandPropertyAssignment(property)) value = property.name;
    const texts = value && (await this.literalTexts({ expr: value, env: new Map() }));
    const [text] = texts?.length === 1 ? texts : [];
    // Another host's, or a path relative to the page's, is no path to name.
    if (text === undefined || (text !== "" && (!text.startsWith("/") || text.startsWith("//")))) return PATH_NOT_KNOWN;
    return pathAdded(text.replace(/\/+$/, ""));
  }

  // The ways the URL `url` carries the parameter `param`: the path put before it for each way that can be read, null
  // for one that starts with the parameter, or with what is made of it, and cannot be.
  async carried(url, param) {
    const ctx = this.newContext({ propFlow: false, record: false });
    const variants = (await this.evalExpr(url.expr, url.env, ctx, 0)).map((v) => compress(v.parts));
    const found = [];
    for (const parts of variants) {
      const shape = this.forwardShape([parts]);
      const [head] = parts;
      if (shape?.param === param) found.push(shape.prefix);
      else if (head?.hole !== undefined && (head.param ? head.param === param : (await this.mentionedParams(url.expr, new Set([param]))).size > 0)) {
        found.push(null);
      }
    }
    if (found.length === 0 || !this.assignmentTo(param.parent, new Set([param.name.text]))) return found;
    const assigned = await this.assignedPrefix(url.expr, param);
    return assigned === null ? [null] : found.map((prefix) => (prefix === null ? null : assigned + prefix));
  }

  // Whether the `call` or `method` client `spec` puts its `base_path` before the URL it is given only where that lacks
  // it, in every request it makes of that URL.
  async prefixesWhereMissing(spec) {
    const entry = spec.of || spec;
    if ((entry.kind !== "call" && entry.kind !== "method") || !entry.basePath) return false;
    let proven = this.prefixedOnce.get(entry);
    if (proven === undefined) {
      const decls = this.declarationsOf(entry);
      proven = decls.length > 0;
      for (const decl of decls) proven &&= Boolean((await this.clientUses(decl, entry))?.sends);
      this.prefixedOnce.set(entry, proven);
    }
    return proven;
  }

  // urlUses of the URL the function of `decl` is given as the client `entry`; falsy where nothing is proven of it.
  async clientUses(decl, entry, listed = null) {
    const fn = this.clientFunction(decl);
    // A function written as an argument of a call, as in `wrap(fn)`, is given what that makes of the caller's URL.
    if (!fn || this.ts.isCallExpression(parentThroughTransparent(this.ts, fn).parent)) return null;
    return this.guardedAt(decl, () => this.urlUses(fn, entry.urlArg, "raw", entry.basePath, { raw: new Map(), done: new Map(), based: new Map() }, listed));
  }

  // How `fn` uses its parameter `index`, which holds what `state` says, as for allowsUse: { sends, done, based } where
  // the proof allows every use of it, `sends` where one requests it, `done` where `fn` returns it prefixed and `based`
  // where that is behind a value of the environment; else null. `seen`: each parameter's answer, by `state`.
  // With `listed`, the proof is that nothing is sent but what the client's callers are listed with: the parameter is
  // never assigned, only `fetch` requests it, and "done" is the URL behind the `base_path`, which `listed.once` says is
  // added only where missing, else always.
  async urlUses(fn, index, state, basePath, seen, listed = null) {
    const ts = this.ts;
    const param = fn.parameters[index];
    if (!param || !ts.isIdentifier(param.name) || !ts.bodyOf(fn)) return null;
    const answers = seen[state];
    if (answers.has(param)) return answers.get(param);
    if (listed && this.assignmentTo(fn, new Set([param.name.text]))) return null;
    // What a function hands itself proves nothing of what is sent.
    answers.set(param, listed ? null : { sends: false, done: false });
    const use = { fn, param, basePath, seen, listed, sends: false, based: false, returned: new Set() };
    let allowed = true;
    for (const ref of await this.refsOf(param, fn)) allowed &&= await this.allowsUse(ref, state, use);
    const whole = use.returned.size === 0 || this.returnsOf(fn).every((returned) => use.returned.has(returned));
    const answer = allowed && whole ? { sends: use.sends, done: use.returned.size > 0, based: use.based } : null;
    answers.set(param, answer);
    return answer;
  }

  // The names in `fn` that read what `decl` declares, or may, as `arguments` does.
  async refsOf(decl, fn) {
    // Walked once: onlyCalledAs asks a whole file for each of its helpers.
    let byName = this.identifierCache.get(fn);
    if (!byName) {
      this.identifierCache.set(fn, (byName = new Map()));
      for (const id of identifiersIn(this.ts, fn)) {
        if (!byName.has(id.text)) byName.set(id.text, []);
        byName.get(id.text).push(id);
      }
    }
    const refs = [...(byName.get("arguments") || [])];
    for (const id of byName.get(decl.name.text) || []) if (id !== decl.name && (await this.declsOf(id)).includes(decl)) refs.push(id);
    return refs;
  }

  // Whether the proof allows what `node` holds to go where it goes. `state`: "raw", the URL as given; "added", it behind
  // the `base_path` or another text; "done", prefixed where it lacked it; "based", with `use.listed` only, that behind a
  // value of the environment, which takes no other. `held`: it was read from a `const`, from where
  // only a request takes it.
  async allowsUse(node, state, use, held = false) {
    const ts = this.ts;
    if (this.isLogged(node)) return true;
    const { node: at, parent } = parentThroughTransparent(ts, node);
    const joined = await this.allowsJoined(at, state, use, held);
    if (joined !== null) return joined;
    // A client that always adds the `base_path` has no use for a test of it.
    const mayTest = !use.listed || use.listed.once;
    const prefixed = state === "done" || state === "based";
    if (ts.isConditionalExpression(parent) && parent.condition !== at) {
      return mayTest && !prefixed && (await this.testedUrl(parent, use.basePath))?.param === use.param && (await this.allowsUse(parent, "done", use, held));
    }
    if (ts.isReturnStatement(parent) || (ts.isArrowFunction(parent) && parent.body === at)) {
      const fn = ts.isArrowFunction(parent) ? parent : this.enclosingFunction(parent);
      if (fn !== use.fn) return false;
      if (!prefixed) {
        const choice = mayTest && this.returnChoice(fn);
        if ((at !== choice?.whenTrue && at !== choice?.whenFalse) || (await this.testedUrl(choice, use.basePath))?.param !== use.param) return false;
      }
      use.returned.add(at);
      use.based ||= state === "based";
      return true;
    }
    if (state === "added") return false;
    if (ts.isCallExpression(parent) && parent.expression !== at) return this.allowsArgument(parent, at, state, use, held);
    if (state === "raw") {
      if (ts.isPropertyAccessExpression(parent)) return this.isConditionRead(parent);
      // `url += "?v=1"`
      const appends = ts.isBinaryExpression(parent) && parent.left === at && parent.operatorToken.kind === ts.SyntaxKind.PlusEqualsToken;
      // Inside another expression its value is the URL, going who knows where.
      return appends && ts.isExpressionStatement(parent.parent) && (await this.isQuery([{ expr: parent.right }]));
    }
    if (held || !ts.isVariableDeclaration(parent) || !ts.isIdentifier(parent.name) || !this.isConstDeclaration(parent)) return false;
    for (const ref of await this.refsOf(parent, use.fn)) if (!(await this.allowsUse(ref, state, use, true))) return false;
    return true;
  }

  // allowsUse of a value handed to `call`: a request of it where it is prefixed, or a helper that uses it as allowed.
  async allowsArgument(call, at, state, use, held) {
    const ts = this.ts;
    // Options beside the URL may give it a base of its own, which would come on top.
    for (const arg of call.arguments) if (await this.namesBaseUrl(arg, 0)) return false;
    const request = (state === "done" || state === "based") && (await this.requestFrom(call));
    const requested = Boolean(request) && Boolean(request.url) && unwrap(ts, request.url.expr) === unwrap(ts, at) && (!use.listed || (await this.isPlainFetch(call)));
    // What the client under it puts before the URL would come on top.
    if (requested && (await this.pathUnder(request, new Map())).path !== "") return false;
    use.sends ||= requested;
    const helper = !held && (await this.helperOf(call));
    if (!helper) return requested;
    const index = call.arguments.indexOf(at);
    if (call.arguments.slice(0, index).some((arg) => ts.isSpreadElement(arg))) return false;
    const under = await this.urlUses(helper.fn, index, state, use.basePath, use.seen, use.listed);
    if (!under || (use.listed && under.sends)) return false;
    use.sends ||= under.sends;
    return !under.done || (await this.allowsUse(call, under.based ? "based" : "done", use));
  }

  // Whether `expr` is an object literal that names a `baseURL`, also in a spread.
  async namesBaseUrl(expr, depth, seen = new Set()) {
    const ts = this.ts;
    const literal = await this.objectLiteralOf(expr, new Map(), depth);
    // Spreads that lead back into each other are followed once.
    if (!literal || seen.has(literal.object)) return false;
    seen.add(literal.object);
    for (const p of literal.object.properties) {
      if (ts.isSpreadAssignment(p)) {
        if (await this.namesBaseUrl(p.expression, depth + 1, seen)) return true;
      } else if (BASE_URL_KEYS.has(await this.propertyName(p))) return true;
    }
    return false;
  }

  // allowsUse of the templates and sums that `at` is a piece of, read as one: a query may be joined on in steps.
  async allowsJoined(at, state, use, held) {
    const ts = this.ts;
    let whole = at;
    for (let up = parentThroughTransparent(ts, at).parent; this.isSum(up) || ts.isTemplateSpan(up); up = parentThroughTransparent(ts, whole).parent) {
      whole = this.isSum(up) ? up : up.parent;
    }
    if (whole === at) return null;
    const items = this.joinedPieces(whole);
    const own = items.findIndex((item) => item.expr === unwrap(ts, at));
    if (!(await this.isQuery(items.slice(own + 1)))) return false;
    const read = await this.readPieces(items.slice(0, own));
    if (read.every((parts) => parts.length === 0)) return this.allowsUse(whole, state, use, held);
    const prefixed = state === "done" || state === "based";
    // Where it is added only where missing, a URL as given behind a text is for the test.
    if (use.listed && (prefixed || !use.listed.once)) {
      const after = await this.textAfterBase(items.slice(0, own));
      // One value of the environment at most, however many steps join the URL.
      if (!after || after.text !== (prefixed ? "" : use.basePath) || (after.based && state === "based")) return false;
      return this.allowsUse(whole, after.based || state === "based" ? "based" : "done", use, held);
    }
    // Behind a base that cannot be read a prefixed URL is still that. What stands before one as given is for the test.
    if (state !== "done") return this.allowsUse(whole, "added", use, held);
    return read.every((parts) => parts.every((part) => part.text === undefined)) && (await this.allowsUse(whole, state, use, held));
  }

  isSum(expr) {
    return this.ts.isBinaryExpression(expr) && expr.operatorToken.kind === this.ts.SyntaxKind.PlusToken;
  }

  // The pieces of a template or a sum in order, each a `text` or an `expr`.
  joinedPieces(expr) {
    const e = unwrap(this.ts, expr);
    if (this.isSum(e)) return [...this.joinedPieces(e.left), ...this.joinedPieces(e.right)];
    if (!this.ts.isTemplateExpression(e)) return [{ expr: e }];
    return [{ text: e.head.text }, ...e.templateSpans.flatMap((span) => [...this.joinedPieces(span.expression), { text: span.literal.text }])];
  }

  // { text, based }: the text of these pieces, read through consts, and whether one value of the environment stands
  // before it; null for anything else.
  async textAfterBase(items) {
    const queue = [...items];
    const met = new Set();
    let based = false;
    let text = "";
    while (queue.length > 0) {
      const item = queue.shift();
      const value = item.expr && (await this.constValue(item.expr));
      if (!value) text += item.text;
      else if (this.ts.isStringLiteralLike(value)) text += value.text;
      else if ((this.ts.isTemplateExpression(value) || this.isSum(value)) && !met.has(value)) {
        met.add(value);
        queue.unshift(...this.joinedPieces(value));
      } else if (based || text !== "" || !(await this.isEnvironmentValue(value))) return null;
      else based = true;
    }
    return { text, based };
  }

  // `process.env.X` or `import.meta.env.X`, also with `?? ""` or `|| ""`.
  async isEnvironmentValue(expr, met = new Set()) {
    const ts = this.ts;
    const e = await this.constValue(expr);
    // `const base = base || ""` falls back to itself, also through other consts.
    if (met.has(e)) return false;
    met.add(e);
    if (ts.isBinaryExpression(e) && (e.operatorToken.kind === ts.SyntaxKind.QuestionQuestionToken || e.operatorToken.kind === ts.SyntaxKind.BarBarToken)) {
      const other = await this.constValue(e.right);
      return ts.isStringLiteralLike(other) && other.text === "" && (await this.isEnvironmentValue(e.left, met));
    }
    const env = ts.isPropertyAccessExpression(e) && unwrap(ts, e.expression);
    if (!env || !ts.isPropertyAccessExpression(env) || env.name.text !== "env") return false;
    const root = unwrap(ts, env.expression);
    return ts.isMetaProperty(root) || (ts.isIdentifier(root) && root.text === "process" && (await this.isUnshadowed(root)));
  }

  // Whether `call` is `fetch` of a URL and an init, as they stand.
  async isPlainFetch(call) {
    const known = await this.knownClientCall(call);
    return Boolean(known) && !known.applied && !known.unsure && known.spec.kind === "global" && known.spec.label === "fetch" && known.spec.urlArg === 0;
  }

  // Whether `call`, a request of the URL of the `call` client around it, sends what that client's callers are listed
  // with: `fetch` of it behind the `base_path`, after a value of the environment at most, with the client's own init.
  // That the URL is sent no other way is proven over every use of it, not this one alone.
  async sendsListedRequest(call) {
    if (!(await this.isPlainFetch(call))) return false;
    for (const { owner, decl } of await this.clientsAround(call)) {
      const entry = owner.of || owner;
      if (entry.kind !== "call" || !entry.basePath) return false;
      const uses = await this.clientUses(decl, entry, { once: await this.prefixesWhereMissing(owner) });
      // A client that returns the URL leaves it to be sent anywhere.
      if (!uses || uses.done || !(await this.sendsGivenInit(call, this.clientFunction(decl), entry))) return false;
    }
    return true;
  }

  // Whether `call` passes on the init `fn` is given with the method its caller set: that object, or a copy that only
  // adds members under other names, where no use of it can have set one. A `fn` given none passes none. Callers that
  // name no method are listed with `defaultMethod`, which an init that names none sends only as GET.
  async sendsGivenInit(call, fn, { initArg, defaultMethod }) {
    const ts = this.ts;
    if (defaultMethod !== "GET") return false;
    const param = initArg === null ? undefined : fn.parameters[initArg];
    if (!param) return call.arguments.length === 1;
    const initial = param.initializer && unwrap(ts, param.initializer);
    if (!ts.isIdentifier(param.name) || (initial && !(ts.isObjectLiteralExpression(initial) && initial.properties.length === 0))) return false;
    if (call.arguments.length !== 2) return false;
    const isParam = async (expr) => {
      const e = unwrap(ts, expr);
      return ts.isIdentifier(e) && (await this.declsOf(e))[0] === param;
    };
    const sent = unwrap(ts, call.arguments[1]);
    if (!(await isParam(sent))) {
      if (!ts.isObjectLiteralExpression(sent)) return false;
      const [first, ...added] = sent.properties;
      const otherName = (p) => p.name && (ts.isIdentifier(p.name) || ts.isStringLiteralLike(p.name)) && p.name.text !== "method";
      if (!first || !ts.isSpreadAssignment(first) || !(await isParam(first.expression)) || !added.every(otherName)) return false;
    }
    for (const ref of await this.refsOf(param, fn)) {
      const { node: at, parent } = parentThroughTransparent(ts, ref);
      if (this.isLogged(ref) || ts.isSpreadAssignment(parent)) continue;
      if (ts.isPropertyAccessExpression(parent) && parent.expression === at && parent.name.text !== "method") continue;
      if (!ts.isCallExpression(parent) || parent.arguments[1] !== at || !(await this.isPlainFetch(parent))) return false;
    }
    return true;
  }

  // The values of the pieces of a template or a sum, each as compressed parts.
  async readPieces(items) {
    const ctx = this.newContext({ propFlow: false, record: false });
    return (await this.itemsValue(items, new Map(), ctx, 0)).map((v) => compress(v.parts));
  }

  // Whether these pieces add at most a query.
  async isQuery(items) {
    return (await this.readPieces(items)).every((parts) => parts.length === 0 || addsNoPath(parts[0]));
  }

  // Whether `node` is only reported: in an argument of `console.*` or of the built-in `Error`, with no other call, `new`
  // or function between.
  isLogged(node) {
    const ts = this.ts;
    for (let at = node; at.parent && !ts.isStatement(at.parent) && !ts.isFunctionLike(at); at = at.parent) {
      const up = at.parent;
      if (!ts.isCallExpression(up) && !ts.isNewExpression(up)) continue;
      const error = ts.isIdentifier(up.expression) && up.expression.text === "Error" && !this.isBound(up.expression);
      return at !== up.expression && (error || (ts.isCallExpression(up) && up.expression.getText().startsWith("console.")));
    }
    return false;
  }

  // Whether `access` calls a method that only reads a string, in a condition.
  isConditionRead(access) {
    const ts = this.ts;
    if (!STRING_TESTS.has(access.name.text) || !ts.isCallExpression(access.parent) || access.parent.expression !== access) return false;
    for (let at = access.parent; at.parent; at = at.parent) {
      const up = at.parent;
      if ((ts.isIfStatement(up) && up.expression === at) || (ts.isConditionalExpression(up) && up.condition === at)) return true;
      if (!ts.isParenthesizedExpression(up) && !ts.isPrefixUnaryExpression(up) && !ts.isBinaryExpression(up)) return false;
    }
    return false;
  }

  // `T ? A : B` of a function that returns by `if (T) return A; return B;`, also with an `else`, and nowhere else;
  // else null.
  returnChoice(fn) {
    const ts = this.ts;
    const body = ts.bodyOf(fn);
    if (!ts.isBlock(body)) return null;
    const returned = (statement) => {
      const [only, more] = statement && ts.isBlock(statement) ? statement.statements : [statement];
      return (!more && only && ts.isReturnStatement(only) && only.expression) || null;
    };
    const last = body.statements.at(-1);
    const test = last && ts.isIfStatement(last) ? last : body.statements.at(-2);
    if (!test || !ts.isIfStatement(test)) return null;
    const whenTrue = returned(test.thenStatement);
    const whenFalse = returned(test === last ? test.elseStatement : !test.elseStatement && last);
    let returns = 0;
    walkNodes(ts, body, (n) => {
      if (n !== body && ts.isFunctionLike(n)) return false;
      if (ts.isReturnStatement(n)) returns += 1;
      return true;
    });
    return whenTrue && whenFalse && returns === 2 ? { condition: test.expression, whenTrue, whenFalse } : null;
  }

  // { expr, param } of the `p` of `p.startsWith(B) ? p : B + p`, also negated with the branches swapped, where B is
  // `basePath`; else null, as for no choice.
  async testedUrl(choice, basePath) {
    if (!choice) return null;
    const ts = this.ts;
    let test = unwrap(ts, choice.condition);
    let [kept, added] = [choice.whenTrue, choice.whenFalse];
    while (ts.isPrefixUnaryExpression(test) && test.operator === ts.SyntaxKind.ExclamationToken) {
      test = unwrap(ts, test.operand);
      [kept, added] = [added, kept];
    }
    const callee = ts.isCallExpression(test) && unwrap(ts, test.expression);
    if (!callee || !ts.isPropertyAccessExpression(callee) || callee.name.text !== "startsWith" || test.arguments.length !== 1) return null;
    const literal = await this.constValue(test.arguments[0]);
    const [tested, same] = [unwrap(ts, callee.expression), unwrap(ts, kept)];
    if (!ts.isStringLiteralLike(literal) || literal.text !== basePath || !ts.isIdentifier(tested) || !ts.isIdentifier(same)) return null;
    const param = (await this.declsOf(tested))[0];
    const [parts, more] = await this.readPieces([{ expr: added }]);
    const prefixed = !more && parts.length === 2 && parts[0].text === basePath && parts[1].param === param && !parts[1].propPath?.length;
    return prefixed && (await this.declsOf(same))[0] === param ? { expr: tested, param } : null;
  }

  // The values of such a choice where B is ctx.once: those of `p`, behind B where they are not known to start with it,
  // as `/${id}` is not. Null for any other choice.
  async prefixedWhereMissing(choice, env, ctx, depth) {
    const tested = await this.testedUrl(choice, ctx.once);
    if (!tested) return null;
    return (await this.evalExpr(tested.expr, env, ctx, depth + 1)).map((v) =>
      startsWithText(compress(v.parts), ctx.once) === true ? v : { ...v, parts: [{ text: ctx.once }, ...v.parts] },
    );
  }

  // The files and their syntax errors are fetched together and read in request
  // order, which is the order of `failures` and `sources`.
  async collectSources() {
    const files = this.req.files;
    const sourceFiles = await Promise.all(
      files.map((file) => (isWellFormed(file.path) ? this.program.getSourceFile(file.path) : undefined)),
    );
    const diagnostics = await Promise.all(
      sourceFiles.map((sf) => (sf && !sf.isDeclarationFile ? this.program.getSyntacticDiagnostics(sf) : undefined)),
    );
    for (let i = 0; i < files.length; i += 1) {
      const file = files[i];
      const sf = sourceFiles[i];
      if (!sf) {
        const reason = readSourceText(file.path).readError || "file not found";
        this.failures.push({ file: file.path, step: "read file", message: wellFormed(`${file.path}: could not read file (${reason})`) });
        continue;
      }
      if (sf.isDeclarationFile) continue;
      const decodeError = utf8DecodeError(file.path);
      if (decodeError !== null) {
        this.failures.push({ file: file.path, step: "decode file", message: wellFormed(`${file.path}: ${decodeError}`) });
      }
      const syntax = diagnostics[i];
      if (syntax.length > 0) {
        const [line, column] = lineColumn(sf, syntax[0].pos || 0);
        this.failures.push({
          file: file.path,
          step: "parse file",
          message: wellFormed(
            `TypeScript reported ${syntax.length} syntax error${syntax.length === 1 ? "" : "s"} in ${file.path}; ` +
              `first at ${line}:${column}: ${wellFormed(syntax[0].text)}`,
          ),
        });
      }
      this.sources.push({ sf, path: file.path, isTest: file.is_test });
    }
    this.sourcesByPath = [...this.sources].sort(byPath);
    this.readSources = [...this.sources, ...(await this.unscanned())];
    this.readByPath = [...this.readSources].sort(byPath);
  }

  // The program's own files that are not scanned, as a gitignored generated client and whatever is beside it.
  async unscanned() {
    const scanned = new Set(this.sources.map((src) => src.sf));
    const names = await this.compiler.program.getSourceFileNames();
    const own = names.filter((name) => CODE_FILE_RE.test(name) && this.compiler.isInternal(name));
    const files = await Promise.all(own.map((name) => this.program.getSourceFile(name)));
    const unlisted = files.filter((sf) => sf && !sf.isDeclarationFile && !scanned.has(sf));
    return unlisted.map((sf) => ({ sf, path: sf.fileName, isTest: this.isTestPath(sf.fileName) }));
  }

  // `is_test_path` of code_paths.py for a script.
  isTestPath(file) {
    const parts = path.relative(this.req.repoRoot, file).split(path.sep);
    const name = parts.pop();
    return parts.some((part) => this.req.testDirs.has(part)) || this.req.testName.test(name);
  }

  async perFile(fn) {
    for (const src of this.sources) await this.guarded(src, () => fn(src));
  }

  // Runs `fn` for one file; an exception is that file's analysis_failed, once per file.
  async guarded(src, fn) {
    try {
      return await fn();
    } catch (err) {
      this.failed(src, err);
      return undefined;
    }
  }

  // `visit` for each of `sources`, for a pass that asks nothing of the compiler: it loses no more than the file that
  // fails it.
  eachSource(sources, visit) {
    for (const src of sources) {
      try {
        visit(src);
      } catch (err) {
        this.failed(src, err);
      }
    }
  }

  failed(src, err) {
    if (this.failedFiles.has(src.path)) return;
    this.failedFiles.add(src.path);
    this.failures.push({ file: src.path, step: "extract calls", message: wellFormed(`${src.path}: could not extract calls (${errorText(err)})`) });
  }

  async moduleSymbol(relModule) {
    const sf = await this.moduleFile(relModule);
    if (!sf) return { sf: null, symbol: null };
    return { sf, symbol: (await this.checker.getSymbolAtLocation(sf)) || null };
  }

  async exportedSymbols(moduleSym) {
    return moduleSym ? this.checker.getExportsOfModule(moduleSym) : [];
  }

  async resolveAlias(sym) {
    if (sym && sym.flags & this.ts.SymbolFlags.Alias) {
      const target = await this.checker.getAliasedSymbol(sym);
      return target && (await target.declarationNodes()).length ? target : null;
    }
    return sym;
  }

  async declsOf(node) {
    const parent = node.parent;
    // A shorthand `{ url }` names a property; its value is the variable `url`.
    const raw =
      parent && this.ts.isShorthandPropertyAssignment(parent) && parent.name === node
        ? await this.checker.getShorthandAssignmentValueSymbol(parent)
        : await this.checker.getSymbolAtLocation(node);
    const sym = await this.resolveAlias(raw);
    const decls = sym ? await sym.declarationNodes() : [];
    const shared = await this.sharedGlobal(node, decls[0]);
    if (shared === undefined) return decls;
    return shared.own ? [shared.own] : [];
  }

  // Global scripts share one scope, and the checker takes the first of the declarations they make of a name. For
  // `node`, a use of a name the checker gives `decl`: { own, first, differ }. `own` is the declaration it reads, the
  // `const`, `let` or `class` of its own file, since that file does not run where another has declared the name; null
  // without one, where the declarations `differ` as written. `first`, by path, is where a write of the name goes
  // without one. Else undefined, as for a function: a page's script declares the client it calls, and others do not
  // run on that page, so what calls it keeps the checker's declaration; evalCall reads no URL from one.
  async sharedGlobal(node, decl) {
    const ts = this.ts;
    if (!decl?.name || !ts.isIdentifier(decl.name)) return undefined;
    const found = await this.sharedDecls(decl.name.text);
    if (!found?.decls.includes(decl)) return undefined;
    const lexical = (d) => ts.isClassDeclaration(d) || (ts.isVariableDeclaration(this.declarationOf(d)) && (this.declarationOf(d).parent.flags & (ts.NodeFlags.Const | ts.NodeFlags.Let)) !== 0);
    // Declarations written alike may still read different things, so a file's own is taken even then.
    const own = found.decls.find((d) => d.getSourceFile() === node.getSourceFile() && lexical(d));
    const held = ts.isVariableDeclaration(decl) && decl.initializer ? unwrap(ts, decl.initializer) : decl;
    if (!own && (!found.differ || ts.isFunctionLike(held))) return undefined;
    return { own: own || null, first: found.decls[0], differ: found.differ };
  }

  // The variable declaration a binding element is part of; any other declaration itself.
  declarationOf(decl) {
    let d = decl;
    while (this.ts.isBindingElement(d)) d = d.parent.parent;
    return d;
  }

  // What a file imports or exports makes it a module, whose names are its own.
  hasModuleSyntax(sf) {
    const ts = this.ts;
    return sf.statements.some(
      (s) =>
        ts.isImportDeclaration(s) ||
        ts.isExportDeclaration(s) ||
        ts.isExportAssignment(s) ||
        (ts.isImportEqualsDeclaration(s) && ts.isExternalModuleReference(s.moduleReference)) ||
        hasModifier(ts, s, ts.SyntaxKind.ExportKeyword),
    );
  }

  // The declarations global scripts make of `name`, by path, where more than one file makes one, and whether they
  // `differ` as written: { decls, differ }; null otherwise. Enums are left out: their declarations add to one object.
  async sharedDecls(name) {
    const ts = this.ts;
    if (this.topValues === null) {
      this.topValues = new Map();
      const add = (decl, value) => {
        if (!value || !decl.name || !ts.isIdentifier(decl.name)) return;
        if (!this.topValues.has(decl.name.text)) this.topValues.set(decl.name.text, []);
        this.topValues.get(decl.name.text).push(decl);
      };
      const destructured = (pattern, value) => {
        for (const element of pattern.elements) {
          if (!element.name) continue;
          if (ts.isIdentifier(element.name)) add(element, value);
          else destructured(element.name, value);
        }
      };
      this.eachSource(this.sourcesByPath, (src) => {
        if (src.isTest || this.hasModuleSyntax(src.sf)) return;
        for (const statement of src.sf.statements) {
          if (statement.flags & ts.NodeFlags.Ambient) continue;
          if (ts.isVariableStatement(statement)) {
            for (const d of statement.declarationList.declarations) {
              if (ts.isIdentifier(d.name)) add(d, d.initializer);
              else destructured(d.name, d.initializer);
            }
          } else if (ts.isFunctionDeclaration(statement)) add(statement, statement.body);
          else if (ts.isClassDeclaration(statement)) add(statement, statement);
        }
      });
    }
    let shared = this.sharedNames.get(name);
    if (shared === undefined) {
      const all = this.topValues.get(name) || [];
      const inSeveralFiles = (decls) => new Set(decls.map((d) => d.getSourceFile())).size > 1;
      const scripts = [];
      // A source file with a symbol is a module, whose names are its own.
      if (inSeveralFiles(all)) for (const d of all) if (!(await this.checker.getSymbolAtLocation(d.getSourceFile()))) scripts.push(d);
      const value = (d) => {
        if (ts.isVariableDeclaration(d)) return unwrap(ts, d.initializer).getText();
        return this.declarationOf(d).getText();
      };
      shared = inSeveralFiles(scripts) ? { decls: scripts, differ: new Set(scripts.map(value)).size > 1 } : null;
      this.sharedNames.set(name, shared);
    }
    return shared;
  }

  // Wherever two entries could answer, the first by `byEntry` does: the order the config lists them in decides nothing.
  async resolveClients() {
    const entries = [...this.req.clients].sort(byEntry);
    for (const spec of entries) {
      if (spec.kind === "global") {
        if (!this.globalClients.has(spec.label)) this.globalClients.set(spec.label, spec);
      } else if (spec.package !== null) this.packageClients.push(spec);
      else await this.guardedAt(await this.moduleFile(spec.module), () => this.resolveClient(spec));
    }
    this.joinEntries(entries);
    this.nameClients(entries);
  }

  // What an entry names, one value for all that name it: its declaration, its package's export or the global. Undefined
  // where its module does not declare it.
  namedBy(spec) {
    if (spec.module !== null) return this.declarationsOf(spec)[0];
    return spec.kind === "global" ? `global ${spec.label}` : `package ${spec.package} ${spec.export}`;
  }

  // Entries of one kind that name one function are one client: an option that one of them sets holds for all, and where
  // two set it differently, as the first by `byEntry` has it.
  joinEntries(entries) {
    const clients = new Map(); // what they name -> kind -> entries
    for (const spec of entries) {
      const what = this.namedBy(spec);
      if (!what) continue;
      const kinds = clients.get(what) || clients.set(what, new Map()).get(what);
      (kinds.get(spec.kind) || kinds.set(spec.kind, []).get(spec.kind)).push(spec);
    }
    for (const same of [...clients.values()].flatMap((kinds) => [...kinds.values()])) {
      const based = same.find((spec) => spec.baseGiven);
      const set = UNSET_OPTIONS.map(([option, unset]) => [option, same.find((spec) => spec[option] !== null && spec[option] !== unset)?.[option]]);
      for (const spec of same) {
        if (based) Object.assign(spec, { basePath: based.basePath, baseGiven: true });
        for (const [option, value] of set) if (value !== undefined) spec[option] = value;
      }
    }
  }

  // A client goes by its `label`. Where two different functions have one, each is named with its module, the first of
  // the modules that configure it; entries for one declaration keep one name.
  nameClients(entries) {
    const named = new Map(); // label -> what has it (a declaration, or an entry of no module) -> its module
    const found = [];
    for (const spec of entries) {
      const what = this.namedBy(spec);
      if (!what) continue;
      const holders = named.get(spec.label) || named.set(spec.label, new Map()).get(spec.label);
      if (!holders.has(what)) holders.set(what, spec.module);
      found.push([spec, what, holders]);
    }
    for (const [spec, what, holders] of found) {
      if (holders.size > 1 && spec.module !== null) spec.label = `${spec.label} (${holders.get(what)})`;
    }
  }

  // `fn`, which reads `node`'s file, an exception being that file's analysis_failed where it is one of the sources.
  async guardedAt(node, fn) {
    const src = node && this.sourceOf(node);
    return src ? this.guarded(src, fn) : fn();
  }

  async moduleFile(relModule) {
    return this.program.getSourceFile(path.join(this.req.repoRoot, relModule));
  }

  // One configured client: its declarations and names, or the missing module
  // (`frontend/src/lib/api.ts`) or export (`frontend/src/lib/api.ts#apiJson`).
  async resolveClient(spec) {
    const { sf, symbol } = await this.moduleSymbol(spec.module);
    if (!sf) {
      if (!this.missingClientModules.includes(spec.module)) this.missingClientModules.push(spec.module);
      return;
    }
    this.clientModules.add(sf.fileName);
    const target = await this.clientSymbol(sf, symbol, spec.export);
    if (spec.kind === "method") {
      await this.resolveMethodClient(spec, target);
      return;
    }
    if (!target) {
      this.missingClientModules.push(`${spec.module}#${spec.export}`);
      return;
    }
    this.clientNames.add(spec.export);
    this.openClientNames.add(spec.export);
    if (spec.export === "default") {
      this.clientNames.add(this.defaultKey(sf.fileName));
      this.openClientNames.add(this.defaultKey(sf.fileName));
    }
    for (const decl of await target.declarationNodes()) {
      if (!this.clientByDecl.has(decl)) this.clientByDecl.set(decl, spec);
      this.configured.push([decl, spec]);
      const made = this.functionOfDecl(decl) ? null : await this.madeFunction(decl);
      if (made) this.madeClients.set(decl, made);
      // A default export written as an expression has no name of its own: the names importing it go by are found
      // from the module's default.
      const name = decl.name && this.ts.isIdentifier(decl.name) ? decl.name.text : null;
      const anonymous = !name && (this.ts.isExportAssignment(decl) || this.ts.isFunctionDeclaration(decl));
      for (const each of [name, anonymous ? this.defaultKey(decl.getSourceFile().fileName) : null]) {
        if (each === null) continue;
        this.clientNames.add(each);
        this.openClientNames.add(each);
      }
    }
  }

  // The function of a client declared as what a call gives: the one function written in that call, as in `cache(fn)`,
  // or else the one the called function returns, as a maker or a function called where it is written does.
  async madeFunction(decl) {
    const ts = this.ts;
    const value = this.instanceValue(decl);
    const call = value && unwrap(ts, value);
    // `export default (url, init) => …`
    if (call && (ts.isArrowFunction(call) || ts.isFunctionExpression(call))) return { fn: call, args: new Map() };
    if (!call || !ts.isCallExpression(call)) return null;
    const given = call.arguments.map((a) => unwrap(ts, a)).filter((a) => ts.isArrowFunction(a) || ts.isFunctionExpression(a));
    if (given.length === 1) {
      // `useMemo(() => (url, init) => …, [])`: a function of nothing that returns a function only makes the client.
      const [fn] = given;
      const returns = fn.parameters.length === 0 ? this.returnsOf(fn) : [];
      const made = returns.length === 1 ? this.functionOfDecl(unwrap(ts, returns[0])) : null;
      return { fn: made || fn, args: new Map() };
    }
    const callee = unwrap(ts, call.expression);
    const maker = ts.isArrowFunction(callee) || ts.isFunctionExpression(callee) ? { fn: callee, returns: this.returnsOf(callee) } : await this.helperOf(call);
    if (maker?.returns.length !== 1) return null;
    const returned = unwrap(ts, maker.returns[0]);
    const made = this.functionOfDecl(ts.isIdentifier(returned) ? (await this.declsOf(returned))[0] : returned);
    if (!made) return null;
    const args = this.bindParams(maker.fn, call.arguments, new Map());
    const spread = call.arguments.some((a) => ts.isSpreadElement(a));
    maker.fn.parameters.forEach((p, i) => {
      if (!spread && i >= call.arguments.length && !p.initializer && !p.dotDotDotToken) args.get(p).unset = true;
    });
    // A function written where it is called is used there and nowhere else.
    return { fn: made, args, maker: ts.isFunctionLike(callee) ? null : maker.fn };
  }

  clientFunction(decl) {
    return this.functionOfDecl(decl) || this.madeClients.get(decl)?.fn || null;
  }

  // A `method` client is the member of a class, not the class: only the
  // member's name denotes it. A class with both a static and an instance
  // member of that name resolves nothing, since a call cannot be told apart.
  async resolveMethodClient(spec, target) {
    const ts = this.ts;
    const classes = target ? (await target.declarationNodes()).filter((d) => ts.isClassDeclaration(d)) : [];
    if (classes.length === 0) {
      this.missingClientModules.push(`${spec.module}#${spec.export}`);
      return;
    }
    const members = classes.flatMap((cls) => cls.members.filter((m) => ts.isMethodDeclaration(m) && memberNameText(ts, m.name) === spec.member));
    const isStatic = (m) => hasModifier(ts, m, ts.SyntaxKind.StaticKeyword);
    const defined = members.filter((m) => m.body);
    if (defined.length === 0) {
      this.missingClientModules.push(`${spec.module}#${spec.export}.${spec.member}`);
      return;
    }
    if (defined.some(isStatic) && defined.some((m) => !isStatic(m))) {
      this.addUnresolved(this.sourceOf(classes[0]), classes[0].name, spec.label, "client_ambiguous");
      return;
    }
    this.methodClasses.push({ spec, classes });
    this.clientNames.add(spec.member);
    const isPrivate = (m) => ts.isPrivateIdentifier(m.name) || hasModifier(ts, m, ts.SyntaxKind.PrivateKeyword);
    if (members.every(isPrivate)) {
      const hosts = this.privateHosts.get(spec.member) || [];
      this.privateHosts.set(spec.member, [...hosts, ...classes]);
    } else this.openClientNames.add(spec.member);
    for (const m of members) {
      if (!this.clientByDecl.has(m)) this.clientByDecl.set(m, spec);
      this.configured.push([m, spec]);
    }
  }

  // A subclass may override the member, so a subclassed client's calls are
  // not read; a `this[key]` the analyzer cannot name may call the client.
  async refuseMethodClasses() {
    const subclasses = (await this.classIndex()).subclasses;
    for (const { spec, classes } of this.methodClasses) {
      for (const cls of classes) {
        await this.guardedAt(cls, () => this.refuseMethodClass(spec, cls, this.sourceOf(cls), subclasses));
      }
    }
  }

  async refuseMethodClass(spec, cls, src, subclasses) {
    const ts = this.ts;
    for (const sub of subclasses.get(cls) || []) {
      this.subclassedSpecs.add(spec);
      const clause = sub.heritageClauses.find((c) => c.token === ts.SyntaxKind.ExtendsKeyword);
      this.addUnresolved(this.sourceOf(sub), clause.types[0].expression, spec.label, "client_subclassed");
    }
    for (const use of await this.opaqueSubclassUses(cls)) {
      this.subclassedSpecs.add(spec);
      this.addUnresolved(this.sourceOf(use), use, spec.label, "client_subclassed");
    }
    walkNodes(ts, cls, (n) => {
      if (n.kind !== ts.SyntaxKind.ThisKeyword) return true;
      const access = n.parent;
      if (!ts.isElementAccessExpression(access) || access.expression !== n || this.memberNameNode(access)) return true;
      const container = this.thisContainer(n);
      if (container && container.parent === cls) this.addUnresolved(src, access, spec.label, "dynamic_member");
      return true;
    });
  }

  // The module's export of that name, else its top-level declaration of that
  // name: a client may be module-private and still be called inside the module.
  async clientSymbol(sf, moduleSym, name) {
    const exp = (await this.exportedSymbols(moduleSym)).find((s) => s.name === name);
    if (exp) return this.resolveAlias(exp);
    const ts = this.ts;
    for (const stmt of sf.statements) {
      let nameNode = null;
      if ((ts.isFunctionDeclaration(stmt) || ts.isClassDeclaration(stmt)) && stmt.name && stmt.name.text === name) nameNode = stmt.name;
      if (ts.isVariableStatement(stmt)) {
        const decl = stmt.declarationList.declarations.find((d) => ts.isIdentifier(d.name) && d.name.text === name);
        if (decl) nameNode = decl.name;
      }
      if (nameNode) return (await this.checker.getSymbolAtLocation(nameNode)) || null;
    }
    return this.literalExport(sf, name);
  }

  // The member `name` of the file's `module.exports = {…}`, which the checker lists no export for. One that only names
  // something is that, as `export { send as api }` is.
  async literalExport(sf, name) {
    const ts = this.ts;
    const literal = this.fileFacts(sf).wholeExports.at(-1);
    if (!literal || !ts.isObjectLiteralExpression(literal)) return null;
    const property = literal.properties.findLast((p) => p.name && nameText(ts, p.name) === name);
    if (!property) return null;
    const value = ts.isPropertyAssignment(property) ? unwrap(ts, property.initializer) : property;
    if (ts.isShorthandPropertyAssignment(value)) return this.resolveAlias(await this.checker.getShorthandAssignmentValueSymbol(value));
    if (ts.isIdentifier(value)) return this.resolveAlias(await this.checker.getSymbolAtLocation(value));
    return (await this.checker.getSymbolAtLocation(property.name)) || null;
  }

  async resolveBuilders() {
    for (const relModule of this.req.builderModules) {
      await this.guardedAt(await this.moduleFile(relModule), async () => {
        const { symbol } = await this.moduleSymbol(relModule);
        for (const exp of await this.exportedSymbols(symbol)) await this.resolveBuilder(exp);
      });
    }
  }

  // An export is a URL builder when it is a function with a body (not a
  // client or a builder already seen) whose every return is a path.
  async resolveBuilder(exp) {
    const target = await this.resolveAlias(exp);
    const decls = target ? await target.declarationNodes() : [];
    if (decls.some((d) => this.clientByDecl.has(d) || this.builderByDecl.has(d))) return;
    const decl = decls.find((d) => {
      const fn = this.functionOfDecl(d);
      return fn && this.ts.bodyOf(fn);
    });
    if (!decl || !(await this.returnsOnlyPaths(this.functionOfDecl(decl)))) return;
    for (const d of decls) this.builderByDecl.set(d, exp.name);
    this.builderNames.add(exp.name);
    if (decl.name && this.ts.isIdentifier(decl.name)) this.builderNames.add(decl.name.text);
  }

  // Every return must be a path: a function that sometimes returns a base URL
  // or "" (apiBaseUrl) is not a route builder.
  async returnsOnlyPaths(fn) {
    const ctx = this.newContext({ propFlow: false, record: false });
    const variants = await this.evalReturns(fn, new Map(), ctx, 0);
    return Boolean(variants) && variants.length > 0 && variants.every((v) => startsWithPath(compress(v.parts)));
  }

  // Names that may refer to a tracked symbol: the originals plus every import,
  // export, destructuring and `const x = y` rename of them. A default export is
  // tracked per module (`default:<file>`), so a default import adds its local
  // name only when that module's default is tracked. `wrapperCalls` also follows
  // `const X = hoc(Y)`. A text prefilter only; the checker decides. Without it
  // every identifier in the program would be resolved. Without `copies`, only
  // what may be an alias to the checker is followed: an import, an export or a
  // `require()`, and not a variable that takes what another name holds.
  async aliasNames(base, { wrapperCalls = false, copies = true } = {}) {
    this.renameEdges ??= await this.collectRenameEdges();
    const names = new Set(base);
    let grew = true;
    while (grew) {
      grew = false;
      for (const edge of this.renameEdges) {
        if ((edge.wrapper && !wrapperCalls) || (edge.copy && !copies)) continue;
        if (names.has(edge.from) && !names.has(edge.to)) {
          names.add(edge.to);
          grew = true;
        }
      }
    }
    this.rootNames.set(names, base);
    return names;
  }

  // Whether `x.name` or `x["name"]` could read a client from some object. A name made only by a local binding
  // (`import { apiJson as json }`, `const f = apiJson`, `{ apiJson: get } = ns`) is no property of anything, so
  // `response.json()` is not the client; a name is a property when it is a configured one, is exported under it
  // (`export { apiJson as json }`, `export const json = apiJson`), or is written as one that holds a client name
  // (`{ json }`, `{ json: apiJson }`, `o.json = apiJson`, `json={apiJson}`).
  isMemberAccess(nameNode) {
    const ts = this.ts;
    const parent = nameNode.parent;
    return Boolean(parent) && ((ts.isPropertyAccessExpression(parent) && parent.name === nameNode) || (ts.isElementAccessExpression(parent) && parent.argumentExpression === nameNode));
  }

  mayBeProperty(name) {
    let members = this.memberNameCache.get(this.clientNames);
    if (members === undefined) {
      members = this.propertyNames(this.clientNames);
      this.memberNameCache.set(this.clientNames, members);
    }
    return members.has(ANY_PROPERTY) || members.has(name);
  }

  // `x.default` names no client unless some module's default is one, and then only where `x` is proven to be that module.
  hasDefaultClient() {
    let has = this.defaultClientCache.get(this.clientNames);
    if (has === undefined) {
      has = [...this.clientNames].some((n) => n.startsWith("default:"));
      this.defaultClientCache.set(this.clientNames, has);
    }
    return has;
  }

  propertyNames(names) {
    const members = new Set(this.rootNames.get(names));
    for (const edge of this.renameEdges) if (edge.exported && names.has(edge.from)) members.add(edge.to);
    for (const { key, held } of this.propertyWrites()) if (!members.has(key) && [...held].some((h) => names.has(h))) members.add(key);
    return members;
  }

  // Every property written with a value, as { key, held }: the identifiers its value names.
  propertyWrites() {
    if (this.writtenProperties !== null) return this.writtenProperties;
    const ts = this.ts;
    const writes = [];
    // A key the analysis cannot read (`api[key] = x`, `{ [key]: x }`) may be any name.
    const keyOf = (key, bare) => {
      const k = ts.isComputedPropertyName(key) ? unwrap(ts, key.expression) : key;
      if (bare && ts.isIdentifier(key)) return key.text;
      return ts.isStringLiteral(k) || ts.isNoSubstitutionTemplateLiteral(k) || ts.isNumericLiteral(k) ? k.text : ANY_PROPERTY;
    };
    const identifiersOf = (expr) => {
      const held = new Set();
      if (expr) walkNodes(ts, expr, (n) => void (ts.isIdentifier(n) && held.add(n.text)));
      return held;
    };
    this.eachSource(this.sources, (src) => {
      walkNodes(ts, src.sf, (node) => {
        if (ts.isShorthandPropertyAssignment(node)) writes.push({ key: node.name.text, held: new Set([node.name.text]) });
        else if (ts.isPropertyAssignment(node) || ts.isPropertyDeclaration(node)) {
          writes.push({ key: keyOf(node.name, true), held: identifiersOf(node.initializer) });
        } else if (ts.isJsxAttribute(node)) {
          writes.push({ key: node.name.getText(), held: identifiersOf(node.initializer) });
        } else if (ts.isBinaryExpression(node) && node.operatorToken.kind === ts.SyntaxKind.EqualsToken) {
          const left = unwrap(ts, node.left);
          const key = ts.isPropertyAccessExpression(left) ? left.name.text : ts.isElementAccessExpression(left) ? keyOf(unwrap(ts, left.argumentExpression)) : null;
          if (key) writes.push({ key, held: identifiersOf(node.right) });
        }
      });
    });
    this.writtenProperties = writes;
    return writes;
  }

  // Whether what may hold `fetch` is followed: for the calls of a `fetch` client, and inside a client written in the
  // program, whose request it is whether or not a config names `fetch` (requestIn). Read from the request, not
  // globalClients: a client listed before `fetch` can ask for the renames while it is resolved.
  followsFetch() {
    return this.req.clients.some((spec) => (spec.kind === "global" ? spec.label === "fetch" : spec.package === null));
  }

  // What names follow, read from the nodes fileFacts lists as renaming: the renames and, where `fetch` is followed, what
  // takes a value from what (heldFetchNames).
  async collectRenameEdges() {
    const edges = [];
    const holds = this.followsFetch();
    for (const src of this.readSources) {
      // The walk that lists the file's facts lists these too: a second walk of every node costs more than all of this.
      await this.guarded(src, async () => {
        for (const node of this.fileFacts(src.sf).renameSites) {
          if (holds) for (const [to, from] of this.heldAs(node, src.sf)) this.addTaker(from, to);
          const waited = this.renameEdgesOf(node, src.sf, edges);
          if (waited) await waited;
        }
      });
    }
    return edges;
  }

  // Like declarationEdges and variableEdges below, returns a promise only for
  // a node whose edges need the checker: nearly every node of a file has none,
  // and the caller then moves on without waiting.
  renameEdgesOf(node, sf, edges) {
    const ts = this.ts;
    // An end that is a variable is given as the identifier that declares or reads it, any other as its text.
    const add = (from, to, wrapper = false, exported = false, copy = false) => {
      const [a, b] = [from?.text ?? from, to?.text ?? to];
      if (a !== null && b !== null) edges.push({ from: a, to: b, wrapper, exported, copy, ends: [from, to] });
    };
    if (ts.isImportSpecifier(node) || ts.isExportSpecifier(node)) return this.specifierEdge(node, sf, add);
    if (ts.isImportClause(node) && node.name) return this.defaultImportEdge(node, add);
    // `export default X`, `export default memo(X)`: the default is a rename of X.
    if (ts.isExportAssignment(node)) return this.variableEdges(unwrap(ts, node.expression), this.defaultKey(sf.fileName), add);
    // `import f = require("m")`
    if (ts.isImportEqualsDeclaration(node) && ts.isExternalModuleReference(node.moduleReference)) {
      return this.wholeEdge(node.moduleReference.expression, sf, node.name, add);
    }
    if (this.fileFacts(sf).exportsUses > 0) {
      const written = this.commonJsExports(node);
      if (written !== null) return this.commonJsEdges(written, sf, add);
    }
    return this.declarationEdges(node, sf, add);
  }

  // What `node` writes of its CommonJS file's exports: [[name, value]], the name null for the whole `module.exports`;
  // null where it writes none.
  commonJsExports(node) {
    const ts = this.ts;
    if (ts.isBinaryExpression(node)) {
      if (node.operatorToken.kind !== ts.SyntaxKind.EqualsToken) return null;
      const written = this.exportWritten(node);
      return written && written[0] !== null ? [[written[0] ?? null, assignedValue(ts, node.right)]] : null;
    }
    if (ts.isCallExpression(node)) {
      const object = this.keysWrittenBy(node).length > 0 ? this.accessPath(node.arguments[0]) : null;
      if (!object || this.ownExportPath(object)?.length !== 0) return null;
      return this.keysWrittenBy(node).filter((key) => key !== null).map((key) => [key, this.exportedValue(node, key)]);
    }
    if (!ts.isPropertyAssignment(node) && !ts.isGetAccessor(node)) return null;
    const written = this.exportWritten(node);
    return written ? [[written[0], this.exportedValue(node)]] : null;
  }

  // `exports.send = client`, `module.exports = client` and their like export the client under that name, as
  // `export { client as send }` does.
  async commonJsEdges(written, sf, add) {
    const ts = this.ts;
    for (const [name, value] of written) {
      if (!value) continue;
      const to = name === null ? this.wholeKey(sf.fileName) : this.exportKey(sf.fileName, name);
      const e = unwrap(ts, value);
      const access = ts.isPropertyAccessExpression(e) || ts.isElementAccessExpression(e) ? this.accessPath(e) : null;
      const own = access && this.ownExportPath(access);
      // `module.exports = exports.default` takes what the file wrote there, `exports.default = module.exports` the whole.
      if (own && own.length <= 1) add(own.length === 0 ? this.wholeKey(sf.fileName) : this.exportKey(sf.fileName, own[0]), to, false, true);
      else await this.variableEdges(e, to, (from, key, wrapper) => add(from, key, wrapper, true));
    }
  }

  // The rename-edge key of the export `name` of a module.
  exportKey(fileName, name) {
    return name === "default" ? this.defaultKey(fileName) : name;
  }

  // The rename-edge key of what a CommonJS file assigns to `module.exports`.
  wholeKey(fileName) {
    return `whole:${this.canonical(fileName)}`;
  }

  // What `require(specifier)` gives goes by the name `to` where the module assigns `module.exports`.
  async wholeEdge(specifier, sf, to, add) {
    const module = this.ts.isStringLiteralLike(specifier) && ((await this.asModule(await this.checker.getSymbolAtLocation(specifier))) || (await this.moduleNamed(specifier.text, sf)));
    const file = module && (await module.declarationNodes())[0];
    if (file) add(this.wholeKey(file.fileName), to);
  }

  async defaultImportEdge(clause, add) {
    const module = await this.importedModuleFile(clause.parent);
    if (!module) return;
    add(this.defaultKey(module), clause.name);
    add(this.wholeKey(module), clause.name);
  }

  // Renames made by a declaration: `export default function X`, a
  // destructured `{ a: b }`, or `const x = <expression naming y>`.
  declarationEdges(node, sf, add) {
    const ts = this.ts;
    if ((ts.isFunctionDeclaration(node) || ts.isClassDeclaration(node)) && node.name && this.isDefaultExport(node)) {
      add(node.name, this.defaultKey(sf.fileName));
    } else if (ts.isBindingElement(node) && ts.isObjectBindingPattern(node.parent) && ts.isIdentifier(node.name)) {
      let declaration = node.parent;
      while (ts.isBindingElement(declaration) || ts.isObjectBindingPattern(declaration) || ts.isArrayBindingPattern(declaration)) {
        declaration = declaration.parent;
      }
      const exported = ts.isVariableDeclaration(declaration) && this.isExportedDeclaration(declaration);
      const key = nameText(ts, node.propertyName || node.name);
      if (key === "default") {
        const source = node.parent.parent === declaration ? (ts.isParameter(declaration) ? declaration : declaration.initializer) : null;
        return source ? this.moduleDefaultEdge(source, node.name, (from, to) => add(from, to, false, exported)) : undefined;
      }
      const held = ts.isVariableDeclaration(declaration) && declaration.initializer;
      add(key, node.name, false, exported, !(held && this.readsRequire(held)));
    } else if (ts.isVariableDeclaration(node) && ts.isIdentifier(node.name) && node.initializer) {
      const exported = this.isExportedDeclaration(node);
      const copy = !this.readsRequire(node.initializer);
      return this.variableEdges(unwrap(ts, node.initializer), node.name, (from, to, wrapper) => add(from, to, wrapper, exported, copy));
    }
    return undefined;
  }

  // Whether `init` is what a `require` loads, or a member of it, which the checker may read as an alias.
  readsRequire(init) {
    const ts = this.ts;
    let e = unwrap(ts, init);
    while (ts.isPropertyAccessExpression(e) || ts.isElementAccessExpression(e)) e = unwrap(ts, e.expression);
    if (!ts.isCallExpression(e) || !ts.isIdentifier(e.expression)) return false;
    return e.expression.text === "require" || this.fileFacts(e.getSourceFile()).requireAliases.has(e.expression.text);
  }

  isExportedDeclaration(declaration) {
    const statement = declaration.parent.parent;
    return this.ts.isVariableStatement(statement) && (statement.modifiers || []).some((m) => m.kind === this.ts.SyntaxKind.ExportKeyword);
  }

  // The rename-edge key of a module's default export.
  defaultKey(fileName) {
    return `default:${this.canonical(fileName)}`;
  }

  // `export { x as default }` names this module's default; `{ default as x }`
  // reads the default of the module named in the declaration.
  async specifierEdge(node, sf, add) {
    const ts = this.ts;
    // An import declares a variable here, and an export without `from` reads one.
    const to = ts.isImportSpecifier(node) ? node.name : node.name.text === "default" ? this.defaultKey(sf.fileName) : node.name.text;
    const source = node.propertyName || node.name;
    let from = ts.isExportSpecifier(node) && ts.isIdentifier(source) && !node.parent.parent.moduleSpecifier ? source : nameText(ts, source);
    if (nameText(ts, source) === "default") {
      // ImportSpecifier -> NamedImports -> ImportClause -> ImportDeclaration;
      // ExportSpecifier -> NamedExports -> ExportDeclaration.
      const owner = ts.isImportSpecifier(node) ? node.parent.parent.parent : node.parent.parent;
      const module = await this.importedModuleFile(owner);
      from = module ? this.defaultKey(module) : null;
    }
    add(from, to, false, ts.isExportSpecifier(node));
  }

  // `x.default`, `x["default"]` and `{ default: g } = x` read a module's default only where `x` is that module.
  async moduleDefaultEdge(source, to, add) {
    const moduleSym = this.ts.isParameter(source) ? await this.moduleOfThenParameter(source, 0) : await this.moduleOf(source, 0);
    const file = moduleSym && (await moduleSym.declarationNodes())[0];
    if (file) add(this.defaultKey(file.fileName), to);
  }

  variableEdges(init, to, add) {
    const ts = this.ts;
    if (ts.isCallExpression(init) && ts.isIdentifier(init.expression) && init.expression.text === "require" && init.arguments.length > 0) {
      return this.wholeEdge(unwrap(ts, init.arguments[0]), init.getSourceFile(), to, add);
    }
    if (ts.isIdentifier(init)) add(init, to);
    else if (ts.isPropertyAccessExpression(init) || ts.isElementAccessExpression(init)) {
      const name = ts.isPropertyAccessExpression(init) ? init.name.text : nameText(ts, unwrap(ts, init.argumentExpression));
      if (name === "default") return this.moduleDefaultEdge(init.expression, to, add);
      add(name, to);
    }
    else if (ts.isCallExpression(init) && init.arguments.length > 0) return this.wrapperEdges(init, to, add);
    return undefined;
  }

  // `const X = hoc(Y)`, through nested wrappers (`memo(forwardRef(Y))`) and
  // to a named inline function (`forwardRef(function Y(...) {...})`), and
  // `dynamic(() => import("m"))` or `lazy(...)` naming the export they load.
  async wrapperEdges(call, to, add) {
    const ts = this.ts;
    const first = unwrap(ts, call.arguments[0]);
    if (ts.isCallExpression(first) && first.arguments.length > 0) await this.wrapperEdges(first, to, add);
    else add(inlineName(ts, first) || nameText(ts, first), to, true);
    for (const arg of call.arguments) {
      const loaded = await this.lazyLoadTarget(arg);
      if (!loaded || !loaded.moduleFile) continue;
      // An unreadable `.then` pick may load any export of the module.
      const members = loaded.member === null ? loaded.exportNames : [loaded.member];
      for (const member of members) add(member === "default" ? this.defaultKey(loaded.moduleFile) : member, to, true);
    }
  }

  isDefaultExport(node) {
    const mods = node.modifiers || [];
    return (
      mods.some((m) => m.kind === this.ts.SyntaxKind.ExportKeyword) &&
      mods.some((m) => m.kind === this.ts.SyntaxKind.DefaultKeyword)
    );
  }

  // For a loader `() => import("m")` or `() => import("m").then((mod) => mod.X)`:
  // { member: "default" | "X" | null, moduleFile, decls, exportNames }.
  // `member` is null when the `.then` callback picks the export in a way the
  // analysis cannot read; `moduleFile` and `decls` are null and [] when m is
  // outside the program. Null when `arg` is not such a loader.
  async lazyLoadTarget(arg) {
    const ts = this.ts;
    const fn = unwrap(ts, arg);
    if (!(ts.isArrowFunction(fn) || ts.isFunctionExpression(fn)) || !ts.bodyOf(fn)) return null;
    const returns = this.returnsOf(fn);
    if (returns.length !== 1) return null;
    let load = unwrap(ts, returns[0]);
    let member = "default";
    const isImport = (e) => ts.isCallExpression(e) && e.expression.kind === ts.SyntaxKind.ImportKeyword;
    if (ts.isCallExpression(load) && ts.isPropertyAccessExpression(load.expression) && load.expression.name.text === "then") {
      const inner = unwrap(ts, load.expression.expression);
      if (!isImport(inner)) return null;
      member = this.thenPickedExport(load.arguments[0]);
      load = inner;
    }
    if (!isImport(load)) return null;
    const moduleSym = await this.moduleOf(load, 0);
    const file = moduleSym && (await moduleSym.declarationNodes())[0];
    if (!file) return { member, moduleFile: null, decls: [], exportNames: [] };
    const exported = await this.exportedSymbols(moduleSym);
    let decls = [];
    if (member !== null) {
      const exp = exported.find((s) => s.name === member);
      const target = exp && (await this.resolveAlias(exp));
      decls = target ? await target.declarationNodes() : [];
    }
    return { member, moduleFile: file.fileName, decls, exportNames: exported.map((s) => s.name) };
  }

  // `(mod) => mod.X` picks export X; anything else is null.
  thenPickedExport(callback) {
    const ts = this.ts;
    const cb = callback && unwrap(ts, callback);
    if (!cb || !(ts.isArrowFunction(cb) || ts.isFunctionExpression(cb)) || cb.parameters.length !== 1) return null;
    const param = cb.parameters[0].name;
    const returns = ts.bodyOf(cb) ? this.returnsOf(cb) : [];
    if (!ts.isIdentifier(param) || returns.length !== 1) return null;
    const picked = unwrap(ts, returns[0]);
    if (ts.isPropertyAccessExpression(picked) && ts.isIdentifier(picked.expression) && picked.expression.text === param.text) {
      return picked.name.text;
    }
    return null;
  }

  // True when `node`, or the object it is a member of, is imported from a
  // module outside the program (a package): it cannot be a frontend client or
  // component, whose modules are all in the program.
  async importsFromOutside(node) {
    const ts = this.ts;
    const base = this.accessRoot(node);
    if (!ts.isIdentifier(base)) return false;
    const sym = await this.checker.getSymbolAtLocation(base);
    const decl = sym && sym.flags & ts.SymbolFlags.Alias ? (await sym.declarationNodes())[0] : null;
    let owner = decl || null;
    while (owner && !ts.isImportDeclaration(owner) && !ts.isImportEqualsDeclaration(owner)) owner = owner.parent;
    if (!owner || ts.isImportEqualsDeclaration(owner)) return false;
    return (await this.importedModuleFile(owner)) === null && ts.isStringLiteral(owner.moduleSpecifier) && this.isPackageImport(owner.moduleSpecifier.text);
  }

  // The object at the root of the member chain `node` is part of: `api` for the
  // `f` of `api.x.f` or `api["f"]`.
  accessRoot(node) {
    const ts = this.ts;
    const isAccess = (n) => n && (ts.isPropertyAccessExpression(n) || ts.isElementAccessExpression(n));
    let base = node;
    for (;;) {
      const parent = base.parent;
      if (isAccess(parent) && parent.expression !== base) base = unwrap(ts, parent.expression);
      else if (isAccess(base)) base = unwrap(ts, base.expression);
      else return base;
    }
  }

  // The file an import or export declaration's module specifier resolves to, or null.
  async importedModuleFile(decl) {
    const ts = this.ts;
    if (!decl || !(ts.isImportDeclaration(decl) || ts.isExportDeclaration(decl)) || !decl.moduleSpecifier) return null;
    const sym = await this.checker.getSymbolAtLocation(decl.moduleSpecifier);
    const target = sym && (await sym.declarationNodes())[0];
    return target && ts.isSourceFile(target) ? target.fileName : null;
  }

  isConstDeclaration(decl) {
    return (
      this.ts.isVariableDeclaration(decl) &&
      this.ts.isVariableDeclarationList(decl.parent) &&
      (decl.parent.flags & this.ts.NodeFlags.Const) !== 0
    );
  }

  functionOfDecl(decl) {
    const ts = this.ts;
    if (!decl) return null;
    if (ts.isFunctionDeclaration(decl) || ts.isMethodDeclaration(decl)) return decl;
    if (ts.isFunctionExpression(decl) || ts.isArrowFunction(decl)) return decl;
    if ((ts.isVariableDeclaration(decl) && this.isConstDeclaration(decl)) || ts.isPropertyAssignment(decl)) {
      const init = decl.initializer && unwrap(ts, decl.initializer);
      if (init && (ts.isArrowFunction(init) || ts.isFunctionExpression(init))) return init;
    }
    return null;
  }

  // Where the row of a callee with no name of its own points, as in `axios[method]` or `(0, fetch)`: the first name or
  // `this` written in it, types aside, or the callee itself where it holds none.
  firstName(callee) {
    const ts = this.ts;
    let first = null;
    walkNodes(ts, callee, (n) => {
      // `axios<T>` is a type node to the compiler, and names the value.
      if (ts.isTypeNode(n) && !ts.isExpressionWithTypeArguments(n)) return false;
      if ((ts.isIdentifier(n) || n.kind === ts.SyntaxKind.ThisKeyword) && (!first || n.pos < first.pos)) first = n;
      return true;
    });
    return first ?? callee;
  }

  // The node naming what a callee denotes: `f`, the `f` of `a.f`, or the
  // string literal of `a["f"]`.
  calleeName(callee) {
    const ts = this.ts;
    const e = unwrap(ts, callee);
    if (ts.isIdentifier(e)) return e;
    if (ts.isPropertyAccessExpression(e)) return e.name;
    if (ts.isElementAccessExpression(e)) {
      const arg = unwrap(ts, e.argumentExpression);
      if (ts.isStringLiteral(arg) || ts.isNoSubstitutionTemplateLiteral(arg)) return arg;
    }
    return null;
  }

  // The configured client a callee expression denotes, through imports,
  // namespaces (static, `await import()` or `require()`), destructuring and
  // `const f = client` aliases. UNRESOLVED when the name may denote a client
  // but no declaration can be found; null when it denotes something else.
  async clientOf(expr, depth = 0) {
    const spec = await this.resolveClientOf(expr, depth);
    if (!spec || spec === UNRESOLVED) return spec;
    // The checker follows `let { f } = require("m")` and `let c = require("m")` to the export, whatever is assigned
    // later, so a client found through a binding that is rewritten may be another value.
    const nameNode = this.calleeName(expr);
    // A load called where it stands was checked with the file it loads.
    if (!nameNode) return spec;
    const member = this.isMemberAccess(nameNode);
    if (member ? await this.isRewrittenReceiver(nameNode) : await this.isRewrittenBinding(await this.rawDeclOf(nameNode))) return UNRESOLVED;
    // The written `c.f` itself stays a reference.
    if (member && this.isWriteTarget(nameNode.parent)) return spec;
    return (await this.changedExport(await this.symbolAt(nameNode), nameNode)) ? UNRESOLVED : spec;
  }

  // The declarations that give a CommonJS export a value it may no longer hold when `read`, the name a call is made
  // by, or null where no `read` is known, takes it: those of `sym` or of any symbol its aliases name, one hop at a
  // time. null where every export on the way still holds its value.
  async changedExport(sym, read) {
    const ts = this.ts;
    let before = [];
    const met = new Set();
    while (sym && !met.has(sym)) {
      met.add(sym);
      const decls = await sym.declarationNodes();
      // The checker takes the whole `module.exports` for a `.default` that `require()` reads.
      if (sym.name === "export=" && (await this.requiresDefault(before)) && !this.defaultMayBeWhole(decls[0].getSourceFile())) return decls;
      for (const d of decls) if (await this.isChangedExport(d, sym.name, read)) return decls;
      // The compiler fails on an alias with no declaration to step from.
      if (!(sym.flags & ts.SymbolFlags.Alias) || decls.length === 0) return null;
      before = decls;
      sym = await this.checker.getImmediateAliasedSymbol(sym);
    }
    return null;
  }

  // Whether that whole is what `require(m).default` reads: the file writes a `default`, and none that it adds below
  // the whole assignment gives another value.
  defaultMayBeWhole(sf) {
    const ts = this.ts;
    const { ownWrites, wholeExports } = this.fileFacts(sf);
    if (!ownWrites.some((write) => sameMember(write.member, "default"))) return false;
    const added = this.addedExport(sf, "default");
    if (!added) return true;
    const value = assignedValue(ts, added.right);
    return isModuleExports(ts, value) || value.getText() === wholeExports[0].getText();
  }

  // Whether one of `decls` is the `f` of `const { default: f } = require(m)`.
  async requiresDefault(decls) {
    const ts = this.ts;
    for (const d of decls) {
      if (!ts.isBindingElement(d) || nameText(ts, d.propertyName) !== "default") continue;
      const holder = d.parent.parent;
      if (ts.isVariableDeclaration(holder) && holder.initializer && !(await this.isImported(holder.initializer))) return true;
    }
    return false;
  }

  // What `d` writes of its CommonJS file's exports: [member] for one export, [] for the whole `module.exports`, null
  // where it is no such write.
  exportWritten(d) {
    const ts = this.ts;
    if (ts.isBinaryExpression(d)) {
      const left = this.accessPath(d.left);
      const own = left && this.ownExportPath(left);
      return own && own.length <= 1 ? own : null;
    }
    if (ts.isCallExpression(d)) {
      const keys = this.keysWrittenBy(d);
      const object = keys.length > 0 ? this.accessPath(d.arguments[0]) : null;
      return object && this.ownExportPath(object)?.length === 0 ? [keys[0]] : null;
    }
    // `module.exports = { f }`; asked about literals only, so that no declaration file is walked for one.
    const name = d.parent && ts.isObjectLiteralExpression(d.parent) ? nameText(ts, d.name) : null;
    return name !== null && this.fileFacts(d.getSourceFile()).wholeExports.includes(d.parent) ? [name] : null;
  }

  // Whether the export `d` writes under `name` may not hold what it was given when `read` takes it.
  async isChangedExport(d, name, read) {
    return Boolean(await this.exportChange(d, name, read));
  }

  // What takes that from the export, as { at, file, how }, null where nothing does: it is written more than once, or
  // where loading its file may not run it (`unrun`), or below a `read` that runs as the file loads (`late`), or by
  // anything else.
  async exportChange(d, name, read) {
    const written = this.exportWritten(d);
    if (!written) return null;
    const sf = d.getSourceFile();
    const facts = this.fileFacts(sf);
    const whole = written.length === 0;
    const writes = whole ? facts.wholeExports : await this.ownWritesOf(facts, name);
    // The statement that writes: what is assigned and a written member both stand right below it.
    const change = (at, how = "written") => ({ at: this.ts.isBinaryExpression(at.parent) ? at.parent : at, file: this.pathOf(at), how });
    // Another `module.exports` takes a literal's members with it.
    const literal = !whole && facts.wholeExports.includes(d.parent);
    if (writes.length > 1) return change(writes[1]);
    if (literal && facts.wholeExports.length > 1) return change(facts.wholeExports.find((value) => value !== d.parent));
    const unrun = writes.find((at) => !this.runsAtLoad(at));
    if (unrun) return change(unrun, "unrun");
    const later = read && read.getSourceFile() === sf && writes.find((at) => read.pos < at.pos);
    if (later && this.runsAtLoad(read)) return change(later, "late");
    if (whole) return null;
    const write = await this.memberWrites.findWrite(await this.memberWrites.exportsOf(sf), name, { has: true });
    return write && { ...write, how: "written" };
  }

  // What leaves `expr`, a name or member a call or a use reads, unproven to be a client: the write of it or of what it
  // was taken from, or the export that may not run before it, as exportChange answers. Asked only for a diagnostic, so
  // it may look again where resolving a client stopped. null where none of these is found.
  async whyUnresolved(expr, depth = 0) {
    const ts = this.ts;
    let e = unwrap(ts, expr);
    while (ts.isAwaitExpression(e)) e = unwrap(ts, e.expression);
    if (depth > MAX_COPY_HOPS) return null;
    // A load through a `require` that is assigned again.
    if (ts.isCallExpression(e) && ts.isIdentifier(e.expression) && e.expression.text === "require") {
      const [id] = this.writeTargets(e.getSourceFile()).get("require") || [];
      return id ? this.assignmentAt(id) : null;
    }
    const nameNode = this.calleeName(e);
    if (!nameNode) return null;
    const member = this.isMemberAccess(nameNode);
    const symbols = [await this.symbolAt(nameNode)];
    if (member) {
      const object = nameNode.parent.expression;
      const write = await this.writeOf(object, nameNode.text);
      if (write) return { ...write, how: "written" };
      const module = await this.moduleOf(object, depth + 1);
      if (module) symbols.push(await this.listedExport(module, nameNode.text));
    } else {
      const write = await this.assignedAgain(await this.rawDeclOf(nameNode));
      if (write) return write;
    }
    for (let sym of symbols) {
      for (let hops = 0; sym && hops <= 16; hops += 1) {
        const decls = await sym.declarationNodes();
        for (const d of decls) {
          const change = await this.exportChange(d, sym.name, nameNode);
          if (change) return change;
          const why = await this.whyHeld(d, depth);
          if (why) return why;
        }
        if (!(sym.flags & ts.SymbolFlags.Alias) || decls.length === 0) break;
        sym = await this.checker.getImmediateAliasedSymbol(sym);
      }
    }
    return member ? this.whyUnresolved(nameNode.parent.expression, depth + 1) : null;
  }

  // whyUnresolved of what the declaration `d` takes its value from.
  async whyHeld(d, depth) {
    const ts = this.ts;
    if (ts.isBindingElement(d) && ts.isObjectBindingPattern(d.parent) && ts.isVariableDeclaration(d.parent.parent) && d.parent.parent.initializer) {
      const module = await this.moduleOf(d.parent.parent.initializer, depth + 1);
      const key = nameText(ts, d.propertyName || d.name);
      const exported = module && key !== null && (await this.listedExport(module, key));
      for (const inner of exported ? await exported.declarationNodes() : []) {
        const change = await this.exportChange(inner, key, d.name);
        if (change) return change;
      }
      return null;
    }
    let value = null;
    const written = this.exportWritten(d);
    if (written) value = this.exportedValue(d, written[0]);
    else if (this.isConstDeclaration(d) && ts.isIdentifier(d.name)) value = d.initializer;
    return value ? this.whyUnresolved(value, depth + 1) : null;
  }

  // The first assignment to the variable, parameter or binding `d` after its declaration, or null.
  async assignedAgain(d) {
    const ts = this.ts;
    const variable = d && (ts.isVariableDeclaration(d) || ts.isParameter(d) || ts.isBindingElement(d));
    if (!variable || !ts.isIdentifier(d.name)) return null;
    for (const id of this.writeTargets(d.getSourceFile()).get(d.name.text) || []) {
      if (id !== d.name && (await this.rawDeclOf(id)) === d) return this.assignmentAt(id);
    }
    return null;
  }

  // The write of the name `id`, as whyUnresolved answers.
  assignmentAt(id) {
    const c = parentThroughTransparent(this.ts, id);
    const at = c && this.ts.isBinaryExpression(c.parent) && c.parent.left === c.node ? c.parent : id;
    return { at, file: this.pathOf(at), how: "written" };
  }

  // The writes of the file's own export `name`, one under a computed key only where that key is this name: a compiled
  // `export *` writes under keys nothing can read, after the exports it must not take away.
  async ownWritesOf(facts, name) {
    const found = [];
    for (const { member, at } of facts.ownWrites) {
      const computed = member === null && (this.ts.isCallExpression(at) ? at.arguments[1] : at.argumentExpression);
      if (member === name || (computed && (await this.writtenKey(computed)) === name)) found.push(at);
    }
    return found;
  }

  // constantKey of a written key, once: every call of an export asks for every one its file writes.
  async writtenKey(expr) {
    let key = this.writtenKeys.get(expr);
    if (key === undefined) {
      const { cuts } = this.memberWrites;
      key = await this.constantKey(expr);
      // An answer a circle cut short holds only for who asked.
      if (this.memberWrites.cuts === cuts && this.openKeys.size === 0) this.writtenKeys.set(expr, key);
    }
    return key;
  }

  // Whether loading its file runs `node`: it stands in a statement of the file, or of a function the file calls where
  // it is written and reaches it without an `await`, under no branch but one whose test names only the module system.
  runsAtLoad(node) {
    const ts = this.ts;
    const K = ts.SyntaxKind;
    // A constant test says nothing of the module system: `if (false)` runs nothing.
    const namesModulesOnly = (test) => {
      const names = [];
      walkNodes(ts, test, (n) => {
        if (ts.isIdentifier(n)) names.push(n.text);
        return true;
      });
      return names.length > 0 && names.every((name) => MODULE_SYSTEM_NAMES.has(name));
    };
    const unsure = [K.CatchClause, K.CaseClause, K.DefaultClause, K.ForStatement, K.ForOfStatement, K.ForInStatement, K.WhileStatement, K.DoStatement];
    const logical = [K.AmpersandAmpersandToken, K.BarBarToken, K.QuestionQuestionToken];
    for (let n = node; n.parent; n = n.parent) {
      const p = n.parent;
      if (ts.isFunctionLike(p)) {
        if (!this.isCalledWhereWritten(p) || this.awaitsBefore(p, node)) return false;
      } else if (ts.isIfStatement(p) || ts.isConditionalExpression(p)) {
        const test = ts.isIfStatement(p) ? p.expression : p.condition;
        if (n !== test && !namesModulesOnly(test)) return false;
      } else if (ts.isBinaryExpression(p)) {
        if (n === p.right && logical.includes(p.operatorToken.kind) && !namesModulesOnly(p.left)) return false;
      } else if (unsure.includes(p.kind) || ts.isClassLike(p)) return false;
    }
    return true;
  }

  // Whether an `await` of `fn`'s own starts before `node` ends, so that `fn` may return to its caller without it.
  awaitsBefore(fn, node) {
    const ts = this.ts;
    let awaits = false;
    walkNodes(ts, fn.body, (n) => {
      if (ts.isFunctionLike(n) || n.pos >= node.end) return false;
      if (ts.isAwaitExpression(n) || (ts.isForOfStatement(n) && n.awaitModifier)) awaits = true;
      return !awaits;
    });
    return awaits;
  }

  // `(function () {})()`, `.call(this)` and `.apply(…)`.
  isCalledWhereWritten(fn) {
    const ts = this.ts;
    if (fn.asteriskToken) return false;
    let c = parentThroughTransparent(ts, fn);
    if (c && ts.isPropertyAccessExpression(c.parent) && c.parent.expression === c.node && ["call", "apply"].includes(c.parent.name.text)) {
      c = parentThroughTransparent(ts, c.parent);
    }
    return Boolean(c) && ts.isCallExpression(c.parent) && c.parent.expression === c.node;
  }

  async resolveClientOf(expr, depth) {
    const ts = this.ts;
    const nameNode = this.calleeName(expr);
    if (!nameNode) return depth > 8 ? UNRESOLVED : this.clientOfWhole(expr, depth);
    const own = unwrap(ts, expr);
    if (ts.isPropertyAccessExpression(own) && isModuleExports(ts, own) && this.isCommonJsName(own.expression)) return this.wholeClient(own.getSourceFile(), depth);
    if (nameNode.text === "default" && this.isMemberAccess(nameNode)) return this.clientOfDefaultMember(expr, depth);
    if (!this.clientNames.has(nameNode.text)) return null;
    if (this.isMemberAccess(nameNode) && !this.mayBeProperty(nameNode.text)) return null;
    // Nothing proves it is no client.
    if (depth > 8) return UNRESOLVED;
    const decls = await this.declsOf(nameNode);
    const direct = await this.clientOfExported(decls, depth);
    // A member that declarations of more than one class answer to (a receiver typed `A | B`) may be any of them.
    if (direct) {
      const access = unwrap(ts, expr);
      const held = ts.isPropertyAccessExpression(access) || ts.isElementAccessExpression(access) ? access.expression : null;
      return this.spansClasses(decls) || (held && (await this.instanceClasses(held, 0)).size > 1) ? UNRESOLVED : direct;
    }
    const e = unwrap(ts, expr);
    if (ts.isPropertyAccessExpression(e) || ts.isElementAccessExpression(e)) {
      const spec = await this.clientOfModuleMember(e, nameNode.text, depth);
      if (spec !== undefined) return spec;
    }
    // In a JavaScript file the checker resolves `const { f } = require("m")` to a property of the exported value;
    // what the module exports is read from the module.
    const written = this.isMemberAccess(nameNode) ? null : await this.rawDeclOf(nameNode);
    const d = written && ts.isBindingElement(written) ? written : decls[0];
    if (!d) return (await this.importsFromOutside(nameNode)) ? null : UNRESOLVED;
    // A name that an index signature answers to may be any member.
    if (ts.isIndexSignatureDeclaration(d)) return isUncallableType(ts, d.type) ? null : UNRESOLVED;
    if (ts.isBindingElement(d)) return this.clientOfBinding(d, depth + 1);
    if (this.isConstDeclaration(d) && d.initializer && ts.isIdentifier(d.name)) {
      const value = unwrap(ts, d.initializer);
      return this.clientOf(ts.isIdentifier(value) ? await this.handedOn(value) : d.initializer, depth + 1);
    }
    // The checker stops at what a CommonJS file writes under the name, so what that holds is read from the module.
    const exporting = this.exportWritten(d);
    if (!exporting) return null;
    const [name] = exporting;
    if (name === undefined) return this.clientOf(this.exportedValue(d), depth + 1);
    if (name === null) return null;
    const module = await this.asModule(await this.checker.getSymbolAtLocation(d.getSourceFile()));
    const spec = module ? await this.clientExport(module, name, depth + 1) : UNRESOLVED;
    // `import f from` takes the whole `module.exports`, whatever wrote its `default`.
    const imported = written && (ts.isImportClause(written) || ts.isImportSpecifier(written));
    return spec && imported && name === "default" && !(ts.isBinaryExpression(d) && d.getSourceFile().text.includes("__esModule")) ? UNRESOLVED : spec;
  }

  // The client `require(m)` gives where the CommonJS file `m` assigns it whole to `module.exports`.
  async clientOfWhole(expr, depth) {
    const ts = this.ts;
    const e = unwrap(ts, expr);
    if (!ts.isCallExpression(e) || e.expression.kind === ts.SyntaxKind.ImportKeyword) return null;
    const module = await this.moduleOfLoad(e);
    const sf = module && (await module.declarationNodes())[0];
    return sf ? this.wholeClient(sf, depth) : null;
  }

  // The client a CommonJS file assigns whole to `module.exports`.
  async wholeClient(sf, depth) {
    const wholes = this.fileFacts(sf).wholeExports;
    let spec = null;
    for (const value of wholes) spec ||= await this.clientOf(value, depth + 1);
    if (!spec) return null;
    return wholes.length > 1 || !this.runsAtLoad(wholes[0]) ? UNRESOLVED : spec;
  }

  async clientOfDefaultMember(expr, depth) {
    const access = unwrap(this.ts, expr);
    if (!this.hasDefaultClient() || !access.expression) return null;
    // A file's own `exports.default` loads nothing: its definition says what a call of it is.
    const read = this.accessPath(access);
    if (read && this.ownExportPath(read)?.length === 1) {
      const sym = await this.symbolAt(this.calleeName(access));
      if (sym) return this.clientOfSymbol(sym, depth);
      // Beside a `module.exports = …` the checker lists no member, so what the file wrote there is read.
      const [write, ...others] = this.fileFacts(access.getSourceFile()).ownWrites.filter((w) => w.member === "default");
      const value = write && this.exportedValue(this.ts.isCallExpression(write.at) ? write.at : write.at.parent, "default");
      const spec = value ? await this.clientOf(value, depth + 1) : null;
      return spec && others.length > 0 ? UNRESOLVED : spec;
    }
    return (await this.clientOfModuleMember(access, "default", depth)) ?? null;
  }

  // The client the member read `access` gives where its object is a module, undefined where it is none.
  async clientOfModuleMember(access, name, depth) {
    const moduleSym = await this.moduleOf(access.expression, depth + 1);
    if (!moduleSym) return undefined;
    // A file's own `exports.f = v` loads nothing, so only what the checker lists counts there.
    if ((await moduleSym.declarationNodes())[0] === access.getSourceFile()) return this.listedClient(moduleSym, name, depth + 1);
    return this.clientOfLoadedExport(moduleSym, name, access.expression, depth + 1);
  }

  // `clientExport` for the module `expr` loads. The checker takes `exports.default` for `default`, but to `import` that
  // is the whole `module.exports` unless the file writing it marks itself `__esModule`.
  async clientOfLoadedExport(moduleSym, name, expr, depth) {
    const spec = await this.clientExport(moduleSym, name, depth);
    if (name !== "default" || !spec || spec === UNRESOLVED || !(await this.isImported(expr))) return spec;
    const written = await this.listedExport(moduleSym, "default");
    // What the checker does not list was read from a literal, whose `default` is no default to `import`.
    if (!written) return UNRESOLVED;
    const [d] = await written.declarationNodes();
    return d && this.exportWritten(d) && !(this.ts.isBinaryExpression(d) && d.getSourceFile().text.includes("__esModule")) ? UNRESOLVED : spec;
  }

  // The name at the end of the constants that only hand one on (`const b = a;`): `id` itself where it is none.
  async handedOn(id) {
    const ts = this.ts;
    const met = new Set();
    let name = id;
    for (;;) {
      const d = (await this.declsOf(name))[0];
      if (!d || met.has(d) || !this.isConstDeclaration(d) || !ts.isIdentifier(d.name) || !d.initializer) return name;
      const value = unwrap(ts, d.initializer);
      if (!ts.isIdentifier(value)) return name;
      met.add(d);
      name = value;
    }
  }

  // Whether `expr` holds what `import * as` or `import()` gave, not what `require()` did.
  async isImported(expr, depth = 0) {
    const ts = this.ts;
    let e = unwrap(ts, expr);
    while (ts.isAwaitExpression(e)) e = unwrap(ts, e.expression);
    if (depth > 8) return false;
    if (ts.isCallExpression(e)) return e.expression.kind === ts.SyntaxKind.ImportKeyword;
    if (ts.isPropertyAccessExpression(e) || ts.isElementAccessExpression(e)) {
      // A member of a namespace holds what its own declaration gave, whatever gave the namespace.
      const { module, initializer } = await this.namespaceMember(e, depth);
      return Boolean(module) || (Boolean(initializer) && (await this.isImported(initializer, depth + 1)));
    }
    const d = ts.isIdentifier(e) ? await this.rawDeclOf(e) : null;
    if (!d) return false;
    if (ts.isNamespaceImport(d)) return true;
    if (ts.isImportSpecifier(d) || ts.isImportClause(d)) {
      // `import { users } from "./lib"` holds what `lib` exports under the name.
      const statement = ts.isImportClause(d) ? d.parent : d.parent.parent.parent;
      const module = await this.asModule(await this.checker.getSymbolAtLocation(statement.moduleSpecifier));
      return this.isImportedExport(module, ts.isImportClause(d) ? "default" : nameText(ts, d.propertyName || d.name), depth);
    }
    if (ts.isBindingElement(d)) {
      const { module, name } = await this.takenFromModule(d, depth);
      return this.isImportedExport(module, name, depth);
    }
    if (ts.isVariableDeclaration(d)) return Boolean(d.initializer) && (await this.isImported(d.initializer, depth + 1));
    const then = ts.isParameter(d) ? this.thenCallOf(d) : null;
    return Boolean(then) && (await this.isImported(unwrap(ts, then.expression).expression, depth + 1));
  }

  // isImported for what `module` exports as `name`.
  async isImportedExport(module, name, depth) {
    const ts = this.ts;
    const exported = module && (await this.listedExport(module, name));
    const target = exported && (await this.resolveAlias(exported));
    const d = target && (await target.declarationNodes())[0];
    if (!d) return false;
    if (ts.isSourceFile(d)) return true;
    const value = ts.isVariableDeclaration(d) ? d.initializer : ts.isExportAssignment(d) ? d.expression : null;
    return Boolean(value) && (await this.isImported(value, depth + 1));
  }

  // The module and export name `const { users } = await import("./lib")` takes `users` from, or a `.then` callback's
  // `({ users })`; {} where `element` is no such binding.
  async takenFromModule(element, depth) {
    const ts = this.ts;
    const pattern = element.parent;
    const holder = pattern.parent;
    if (depth > 8 || !ts.isObjectBindingPattern(pattern) || element.dotDotDotToken || !ts.isIdentifier(element.name)) return {};
    let module = null;
    if (ts.isVariableDeclaration(holder) && holder.initializer) module = await this.moduleOf(holder.initializer, depth + 1);
    else if (ts.isParameter(holder)) module = await this.moduleOfThenParameter(holder, depth + 1);
    return module ? { module, name: nameText(ts, element.propertyName || element.name) } : {};
  }

  // The classes a receiver expression may be an instance of, as written: `new K()`, a conditional or `||`/`??` of
  // them, or a const holding one. The checker's own union can hide a branch when two classes have the same shape.
  async instanceClasses(expr, depth) {
    const ts = this.ts;
    const out = new Set();
    if (depth > this.req.limits.max_eval_depth) return out;
    const e = unwrap(ts, expr);
    const addClassesOf = async (x) => {
      for (const c of await this.instanceClasses(x, depth + 1)) out.add(c);
    };
    if (ts.isNewExpression(e)) {
      const target = unwrap(ts, e.expression);
      if (ts.isIdentifier(target)) for (const d of await this.declsOf(target)) out.add(d);
      else await addClassesOf(target);
    } else if (ts.isConditionalExpression(e)) {
      await addClassesOf(e.whenTrue);
      await addClassesOf(e.whenFalse);
    } else if (ts.isBinaryExpression(e) && [ts.SyntaxKind.BarBarToken, ts.SyntaxKind.QuestionQuestionToken, ts.SyntaxKind.AmpersandAmpersandToken].includes(e.operatorToken.kind)) {
      await addClassesOf(e.left);
      await addClassesOf(e.right);
    } else if (ts.isIdentifier(e)) {
      for (const d of await this.declsOf(e)) {
        if (ts.isClassDeclaration(d)) out.add(d);
        else if (ts.isVariableDeclaration(d) && d.initializer && this.isConstDeclaration(d)) await addClassesOf(d.initializer);
      }
    }
    return out;
  }

  spansClasses(decls) {
    const ts = this.ts;
    const owners = new Set();
    for (const d of decls) {
      if (d.parent && (ts.isClassDeclaration(d.parent) || ts.isClassExpression(d.parent))) owners.add(d.parent);
    }
    return owners.size > 1;
  }

  // The module symbol an expression evaluates to: a namespace import, an
  // `import()` or `require()` of a module in the program (awaited or not), or a
  // const holding one. The checker cannot type `await import()` without lib
  // files, so the call is resolved here.
  async moduleOf(expr, depth) {
    const ts = this.ts;
    if (depth > 8) return null;
    let e = unwrap(ts, expr);
    while (ts.isAwaitExpression(e)) e = unwrap(ts, e.expression);
    if (ts.isCallExpression(e)) return this.moduleOfLoad(e);
    if (ts.isPropertyAccessExpression(e) || ts.isElementAccessExpression(e)) return this.moduleOfMember(e, depth);
    return ts.isIdentifier(e) ? this.moduleOfName(e, depth) : null;
  }

  async moduleOfMember(access, depth) {
    const { module, initializer } = await this.namespaceMember(access, depth);
    if (module) return module;
    return initializer ? this.moduleOf(initializer, depth + 1) : null;
  }

  // What `ns.inner` names where the module `ns` exports `inner`: a module (`export * as inner from "./m"` or
  // `export { inner }`), or the initializer of its const.
  async namespaceMember(access, depth) {
    const nameNode = this.calleeName(access);
    if (!nameNode || !this.moduleNames().names.has(nameNode.text)) return {};
    return this.memberOfModule(await this.moduleOf(access.expression, depth + 1), nameNode.text);
  }

  async memberOfModule(parentModule, name) {
    const ts = this.ts;
    const exported = parentModule && (await this.listedExport(parentModule, name));
    if (!exported) return {};
    const target = await this.resolveAlias(exported);
    const module = await this.asModule(target);
    if (module) return { module };
    const d = target && (await target.declarationNodes())[0];
    return d && ts.isVariableDeclaration(d) && this.isConstDeclaration(d) ? { initializer: d.initializer } : {};
  }

  // `import("m")` or `require("m")`, for a module in the program.
  async moduleOfLoad(call) {
    const ts = this.ts;
    const callee = call.expression;
    const loads = callee.kind === ts.SyntaxKind.ImportKeyword || (ts.isIdentifier(callee) && callee.text === "require" && (await this.isLoader(callee)));
    const arg = loads && call.arguments.length > 0 ? unwrap(ts, call.arguments[0]) : null;
    if (!arg || !ts.isStringLiteralLike(arg)) return null;
    return (
      (await this.asModule(await this.checker.getSymbolAtLocation(arg))) ||
      (await this.moduleNamed(arg.text, call.getSourceFile()))
    );
  }

  // Whether this `require` is the CommonJS loader: not declared and never assigned, or declared only ambiently, or a
  // const made by `createRequire(...)`. Any other binding of the name may load anything.
  async isLoader(id) {
    const ts = this.ts;
    const { declaresRequire, assignsRequire } = this.fileFacts(id.getSourceFile());
    if (assignsRequire) return false;
    if (!declaresRequire) return true;
    const sym = await this.symbolAt(id);
    const decls = sym ? await sym.declarationNodes() : [];
    if (decls.every((d) => d.flags & ts.NodeFlags.Ambient)) return true;
    const d = decls[0];
    const init = decls.length === 1 && this.isConstDeclaration(d) && d.initializer ? unwrap(ts, d.initializer) : null;
    return Boolean(init) && (await this.isCreateRequire(init));
  }

  // Whether a value is what a `require` that is not the loader gave, itself or held by a const. In a JavaScript file
  // the checker takes it for the module all the same.
  async isUnprovenLoad(expr, depth = 0) {
    const ts = this.ts;
    let e = unwrap(ts, expr);
    while (ts.isAwaitExpression(e) || ts.isPropertyAccessExpression(e) || ts.isElementAccessExpression(e)) e = unwrap(ts, e.expression);
    const { declaresRequire, assignsRequire } = this.fileFacts(e.getSourceFile());
    if (!declaresRequire && !assignsRequire) return false;
    if (ts.isCallExpression(e)) return ts.isIdentifier(e.expression) && e.expression.text === "require" && !(await this.isLoader(e.expression));
    if (!ts.isIdentifier(e) || depth > 8) return false;
    let holder = await this.rawDeclOf(e);
    while (holder && ts.isBindingElement(holder)) holder = holder.parent.parent;
    return Boolean(holder && ts.isVariableDeclaration(holder) && holder.initializer) && (await this.isUnprovenLoad(holder.initializer, depth + 1));
  }

  // `f("./x")` where `f` may load without being followed and `./x` default-exports a client: the load is reported.
  async reportUnprovenLoads(src) {
    // A client that is a whole `module.exports` is what an unproven load of its file gives, too.
    if (src.isTest || !(this.hasDefaultClient() || [...this.clientNames].some((n) => n.startsWith("whole:")))) return;
    const ts = this.ts;
    const { calls, requireAliases } = this.fileFacts(src.sf);
    for (const call of calls) {
      const callee = call.expression;
      const arg = ts.isIdentifier(callee) && call.arguments.length > 0 ? unwrap(ts, call.arguments[0]) : null;
      // `.` and `..` name a directory to many functions that load nothing.
      if (!arg || !ts.isStringLiteralLike(arg) || arg.text === "." || arg.text === "..") continue;
      if (!isRelative(arg.text) && callee.text !== "require" && !requireAliases.has(callee.text)) continue;
      if (!(await this.isUnfollowedLoader(callee, isRelative(arg.text)))) continue;
      if (await this.importedModule(src.sf, arg.text, "unproven", () => this.moduleNamed(arg.text, src.sf))) await this.addUnproven(src, call, callee.text, call);
    }
  }

  // A `require` that is not the loader, a variable that holds `require` or what `createRequire(…)` made, or, handed
  // a relative path, a parameter.
  async isUnfollowedLoader(callee, relative) {
    const ts = this.ts;
    if (callee.text === "require") return !(await this.isLoader(callee));
    const d = await this.rawDeclOf(callee);
    if (!d) return false;
    if (ts.isParameter(d)) return relative && ts.isIdentifier(d.name);
    const init = ts.isVariableDeclaration(d) && d.initializer ? unwrap(ts, d.initializer) : null;
    if (!init) return false;
    return ts.isIdentifier(init) ? init.text === "require" : await this.isCreateRequire(init);
  }

  // `createRequire(…)`, imported under any name.
  async isCreateRequire(expr) {
    const ts = this.ts;
    if (!ts.isCallExpression(expr)) return false;
    const callee = unwrap(ts, expr.expression);
    if (this.calleeName(callee)?.text === "createRequire") return true;
    const imported = ts.isIdentifier(callee) ? await this.rawDeclOf(callee) : null;
    return imported?.propertyName?.text === "createRequire";
  }

  // A namespace import, or a const or `.then` parameter holding a module.
  async moduleOfName(name, depth) {
    const ts = this.ts;
    // In a JavaScript file the checker takes `let d = require("m")` for an alias of the module, whatever `d` holds later.
    const raw = await this.symbolAt(name);
    const written = raw ? await raw.declarationNodes() : [];
    const variable = written.find((w) => ts.isVariableDeclaration(w) || ts.isParameter(w));
    const module = await this.moduleOfDeclared(name, written, variable, depth);
    // Whether a variable is rewritten is asked only where it would name a module: that reads every write of the name.
    if (!module || !variable) return module;
    return written.length > 1 || (await this.isRewritten(variable.name, variable)) ? null : module;
  }

  // What moduleOfName answers for a name nothing rewrites, declared by `written`.
  async moduleOfDeclared(name, written, variable, depth) {
    const ts = this.ts;
    const sym = await this.resolveAlias(await this.checker.getSymbolAtLocation(name));
    const module = await this.asModule(sym);
    if (module) return module;
    // A `module.exports = value` file resolves past its module to the value, so the load is read instead.
    const namespace = written.find((w) => ts.isNamespaceImport(w));
    if (namespace) return this.asModule(await this.checker.getSymbolAtLocation(namespace.parent.parent.moduleSpecifier));
    // A default import of such a file is its `module.exports`, as `require()` gives it.
    const clause = written.find((w) => ts.isImportClause(w) || (ts.isImportSpecifier(w) && nameText(ts, w.propertyName) === "default"));
    if (clause) {
      const statement = ts.isImportClause(clause) ? clause.parent : clause.parent.parent.parent;
      const loaded = await this.asModule(await this.checker.getSymbolAtLocation(statement.moduleSpecifier));
      const sf = loaded && (await loaded.declarationNodes())[0];
      if (sf && this.fileFacts(sf).wholeExports.length > 0 && !sf.text.includes("__esModule")) return loaded;
    }
    const d = variable && ts.isVariableDeclaration(variable) ? variable : sym && (await sym.declarationNodes())[0];
    if (!d) return null;
    if (ts.isBindingElement(d)) {
      const taken = await this.takenFromModule(d, depth);
      if (!taken.module || !this.moduleNames().names.has(taken.name) || (await this.isRewritten(d.name, d.parent.parent))) return null;
      const { module: member, initializer } = await this.memberOfModule(taken.module, taken.name);
      return member || (initializer ? await this.moduleOf(initializer, depth + 1) : null);
    }
    if (ts.isVariableDeclaration(d) && d.initializer && ts.isIdentifier(d.name)) {
      const held = await this.moduleOf(d.initializer, depth + 1);
      return !held || this.isConstDeclaration(d) || !(await this.isRewritten(d.name, d)) ? held : null;
    }
    return ts.isParameter(d) ? this.moduleOfThenParameter(d, depth + 1) : null;
  }

  // The module a `.then` callback receives as its first parameter, for
  // `import("m").then((mod) => ...)`; null for any other parameter.
  async moduleOfThenParameter(param, depth) {
    const call = this.thenCallOf(param);
    return call ? this.moduleOf(unwrap(this.ts, call.expression).expression, depth) : null;
  }

  // The `x.then(...)` call whose first callback has `param` as its first parameter, or null.
  thenCallOf(param) {
    const ts = this.ts;
    const fn = param.parent;
    if (!fn || fn.parameters[0] !== param || !(ts.isArrowFunction(fn) || ts.isFunctionExpression(fn))) return null;
    const c = parentThroughTransparent(ts, fn);
    const call = c && c.parent;
    if (!call || !ts.isCallExpression(call) || call.arguments[0] !== c.node) return null;
    const callee = unwrap(ts, call.expression);
    return ts.isPropertyAccessExpression(callee) && callee.name.text === "then" ? call : null;
  }

  // A module specifier the checker did not resolve (`require()` in a .ts file
  // is not an import to TypeScript), resolved with the program's own options.
  // Only files in the program count, as for every other import.
  async moduleNamed(specifier, sf) {
    const resolved = await this.compiler.resolveFileName(specifier, sf.fileName);
    const file = resolved && (await this.program.getSourceFile(resolved));
    return file && !file.isDeclarationFile ? this.asModule(await this.checker.getSymbolAtLocation(file)) : null;
  }

  async asModule(sym) {
    const d = sym && (await sym.declarationNodes())[0];
    return d && this.ts.isSourceFile(d) ? sym : null;
  }

  async clientExport(moduleSym, name, depth = 0) {
    const exported = await this.listedExport(moduleSym, name);
    return exported ? this.clientOfSymbol(exported, depth) : this.unlistedExport(moduleSym, name, depth);
  }

  async listedExport(moduleSym, name) {
    return (await this.exportedSymbols(moduleSym)).find((s) => s.name === name);
  }

  async listedClient(moduleSym, name, depth = 0) {
    return this.clientOfSymbol(await this.listedExport(moduleSym, name), depth);
  }

  // The client a module's `default` is or may be, where the module is taken whole. The checker lists no `default` of a
  // literal assigned to `module.exports`, so one in a module whose default is a client is read as a member of it is,
  // and counts where it is proven: a function of the file's own may only share a client's name.
  async defaultHeld(moduleSym) {
    const [sf] = await moduleSym.declarationNodes();
    const literal = this.clientNames.has(this.defaultKey(sf.fileName)) && this.fileFacts(sf).wholeExports.some((value) => this.literalKeys(value).includes("default"));
    const held = literal ? await this.clientExport(moduleSym, "default") : null;
    return held && held !== UNRESOLVED ? held : this.listedClient(moduleSym, "default");
  }

  // The checker lists no export for much of what CommonJS can write. A module has none of the name only where it
  // uses neither `module.exports` nor `exports`, or its one use assigns a literal that cannot hold it or that writes
  // a function of its own under it, which is no client outside a client's own module. What that literal otherwise
  // writes under the name is the client where the literal is sure to hold it.
  async unlistedExport(moduleSym, name, depth) {
    const ts = this.ts;
    const sf = (await moduleSym.declarationNodes())[0];
    const { exportsUses, wholeExports } = this.fileFacts(sf);
    if (exportsUses === 0) return null;
    const added = this.addedExport(sf, name);
    if (added) return (!(await this.isChangedExport(added, name, null)) && (await this.clientOf(this.exportedValue(added), depth + 1))) || UNRESOLVED;
    const relayed = name === "default" ? await this.relayedDefault(sf, depth) : undefined;
    if (relayed !== undefined) return relayed;
    const literal = wholeExports.find((v) => ts.isObjectLiteralExpression(v) && this.isOnlyModuleExports(v));
    const keys = literal ? this.literalKeys(literal) : [null];
    if (keys.includes(null)) return UNRESOLVED;
    const last = literal.properties[keys.lastIndexOf(name)];
    // Where the file uses its exports for more than the literal, another use may give the name.
    const sole = exportsUses === 1;
    if (!last) return sole ? null : UNRESOLVED;
    const value = ts.isPropertyAssignment(last) ? unwrap(ts, last.initializer) : last;
    if (sole && isFunctionValue(ts, value) && !this.clientModules.has(sf.fileName)) return null;
    if (await this.isChangedExport(last, name, null)) return UNRESOLVED;
    // A property that only holds a value says nothing of how a `call` client requests, save one that is its function.
    const own = this.clientOfDecls([last]);
    if (own && (own.kind === "instance" || (!ts.isGetAccessor(last) && this.clientFunction(last)))) return own;
    const given = ts.isShorthandPropertyAssignment(last) ? last.name : this.exportedValue(last);
    return (given && (await this.clientOf(given, depth + 1))) || UNRESOLVED;
  }

  // What the `default` of a module is whose one use of its exports hands on what `require` gives, undefined where it
  // does not. A declared package holds no client of the program unless an entry or the scan reads requests of that
  // package, or the program writes the member onto it. Other names stay unproven: what is copied onto the package
  // object is not all followed, and nothing else reports a named request.
  async relayedDefault(sf, depth) {
    const ts = this.ts;
    const { exportsUses, exportsPassedOn, wholeExports } = this.fileFacts(sf);
    if (exportsUses !== 1 || exportsPassedOn || wholeExports.length !== 1 || !this.runsAtLoad(wholeExports[0])) return undefined;
    const load = unwrap(ts, wholeExports[0]);
    if (!ts.isCallExpression(load) || !ts.isIdentifier(load.expression) || load.expression.text !== "require" || !(await this.isLoader(load.expression))) return undefined;
    const arg = load.arguments.length > 0 ? unwrap(ts, load.arguments[0]) : null;
    if (!arg || !ts.isStringLiteralLike(arg)) return undefined;
    const module = await this.moduleOfLoad(load);
    if (module && !(await module.declarationNodes())[0].isDeclarationFile) return depth > 8 ? UNRESOLVED : this.clientExport(module, "default", depth + 1);
    const samePackage = (specifier) => packageName(specifier) === packageName(arg.text);
    if (!this.isPackageImport(arg.text) || [...URL_FIRST_PACKAGES].some(samePackage) || this.packageClients.some((spec) => samePackage(spec.package))) return UNRESOLVED;
    // findWrite skips what is copied onto a package and keys that cannot be read, so the second are asked apart.
    const holders = await this.memberWrites.exportsOf(sf);
    for (const holder of holders) if ((await this.memberWrites.unreadableOn(holder)).length > 0) return UNRESOLVED;
    return (await this.memberWrites.findWrite(holders, "default", { has: true })) ? UNRESOLVED : null;
  }

  // The assignment of `name` onto the object `module.exports` already holds, which the checker lists no export for:
  // `module.exports.f = v` below the whole assignment, or `exports.f = v` where `exports` was joined to it. null where
  // there is none.
  addedExport(sf, name) {
    const ts = this.ts;
    const { ownWrites, wholeExports, exportsPassedOn, exportsRejoinedAt } = this.fileFacts(sf);
    const at = ownWrites.find((w) => w.member === name)?.at;
    if (!at || exportsPassedOn || wholeExports.length !== 1 || at.pos < wholeExports[0].end) return null;
    if (!(ts.isPropertyAccessExpression(at) || ts.isElementAccessExpression(at))) return null;
    if (!isModuleExports(ts, at.expression) && at.pos < exportsRejoinedAt) return null;
    return ts.isBinaryExpression(at.parent) && at.parent.left === at ? at.parent : null;
  }

  // The keys an object literal writes, null for what cannot be read: a spread, a computed key, or a value that is no literal.
  literalKeys(expr) {
    const ts = this.ts;
    const e = unwrap(ts, expr);
    if (!ts.isObjectLiteralExpression(e)) return [null];
    return e.properties.map((p) => (p.name && ts.isNumericLiteral(p.name) ? p.name.text : nameText(ts, p.name)));
  }

  // The client a symbol (through aliases) declares, or holds as a destructured binding or a const alias; null when none.
  async clientOfSymbol(sym, depth = 0) {
    // An export that may not hold what it was given may be anything, unless every value written to it is plainly the
    // file's own.
    const changed = await this.changedExport(sym, null);
    if (changed) {
      const writes = changed.filter((d) => this.ts.isBinaryExpression(d));
      if (writes.length === 0 || !(await this.writesOnlyOwnValues(writes))) return UNRESOLVED;
    }
    const target = sym && (await this.resolveAlias(sym));
    const decls = target ? await target.declarationNodes() : [];
    const exported = await this.clientOfExported(decls, depth);
    const d = decls[0];
    if (exported) {
      const written = target === sym ? null : (await sym.declarationNodes())[0];
      return written && (await this.isRewrittenBinding(written)) ? UNRESOLVED : exported;
    }
    if (!d) return null;
    // `exports.f = require("./m").f` exports what it assigns, as do a getter and a descriptor.
    const given = decls.length === 1 && (this.ts.isBinaryExpression(d) || this.exportWritten(d)) && this.exportedValue(d);
    if (given) return this.clientOf(given, depth + 1);
    if (this.ts.isBindingElement(d)) return this.clientOfBinding(d, depth + 1);
    if (this.isConstDeclaration(d) && d.initializer && this.ts.isIdentifier(d.name)) return this.clientOf(d.initializer, depth + 1);
    return null;
  }

  // The value `d`, which writes an export, gives it: what is assigned, a property's value, a getter's one return or a
  // descriptor's; `key` names the member of an `Object.assign`. null where none is spelled.
  exportedValue(d, key) {
    const ts = this.ts;
    if (ts.isBinaryExpression(d)) return assignedValue(ts, d.right);
    if (ts.isPropertyAssignment(d)) return d.initializer;
    if (ts.isGetAccessor(d)) return this.returnedValue(d);
    if (!ts.isCallExpression(d)) return null;
    if (this.calleeName(d.expression).text !== "defineProperty") return this.givenValue(d, key);
    const descriptor = d.arguments[2] && unwrap(ts, d.arguments[2]);
    if (!descriptor || !ts.isObjectLiteralExpression(descriptor)) return null;
    for (const prop of descriptor.properties) {
      const name = nameText(ts, prop.name);
      if (name === "value" && ts.isPropertyAssignment(prop)) return prop.initializer;
      if (name === "get") return this.returnedValue(ts.isPropertyAssignment(prop) ? unwrap(ts, prop.initializer) : prop);
    }
    return null;
  }

  returnedValue(fn) {
    const returns = this.ts.isFunctionLike(fn) && this.ts.bodyOf(fn) ? this.returnsOf(fn) : [];
    return returns.length === 1 ? returns[0] : null;
  }

  // Whether every write to an export is plainly the file's own value, so that taking it fetches nothing: a function,
  // class, literal, object or array written there, or a name the file declares as a function or class, or as a const
  // holding one. Nothing else is followed. In a client's own module any of these may be the client.
  async writesOnlyOwnValues(writes) {
    const ts = this.ts;
    const literals = [ts.SyntaxKind.TrueKeyword, ts.SyntaxKind.FalseKeyword, ts.SyntaxKind.NullKeyword];
    const isData = (v) =>
      literals.includes(v.kind) || ts.isLiteralExpression(v) || ts.isObjectLiteralExpression(v) || ts.isArrayLiteralExpression(v);
    const isCode = (v) => isFunctionValue(ts, v) || ts.isFunctionDeclaration(v) || ts.isClassDeclaration(v) || ts.isClassExpression(v);
    for (const write of writes) {
      const sf = write.getSourceFile();
      if (this.clientModules.has(sf.fileName) || this.clientByDecl.has(write)) return false;
      const value = assignedValue(ts, write.right);
      if (isUndefinedValue(ts, value)) continue;
      if (ts.isIdentifier(value)) {
        const decl = await this.rawDeclOf(value);
        if (!decl || decl.getSourceFile() !== sf || this.clientByDecl.has(decl)) return false;
        if (!isCode(this.isConstDeclaration(decl) && decl.initializer ? unwrap(ts, decl.initializer) : decl)) return false;
      } else if (!(isCode(value) || isData(value))) return false;
    }
    return true;
  }

  // clientOfDecls, and a CommonJS `module.exports = { apiJson }` too, which exports the function through a property
  // that names it. The property counts only as the one export of a JS file that names `module.exports` once, as the
  // left side of that assignment, and never `exports`, and has no other declaration: any other object holding the name may be reassigned, so it proves nothing (UNRESOLVED).
  async clientOfExported(decls, depth = 0) {
    const direct = this.clientOfDecls(decls);
    if (direct) return direct;
    const ts = this.ts;
    for (const d of decls) {
      const shorthand = ts.isShorthandPropertyAssignment(d);
      const named = shorthand || (ts.isPropertyAssignment(d) && ts.isIdentifier(unwrap(ts, d.initializer)));
      if (!named) continue;
      const value = shorthand
        ? await this.checker.getShorthandAssignmentValueSymbol(d)
        : await this.checker.getSymbolAtLocation(unwrap(ts, d.initializer));
      const through = await this.clientOfSymbol(value, depth + 1);
      if (!through) continue;
      return decls.length === 1 && this.isOnlyModuleExports(d.parent) ? through : UNRESOLVED;
    }
    return null;
  }

  // Whether `object` is the literal a JavaScript file assigns whole to `module.exports`, the file assigns it no other,
  // and no other code is handed it. Whether the literal still holds what it was written with is `isChangedExport`'s
  // question.
  isOnlyModuleExports(object) {
    const ts = this.ts;
    if (!isJavaScriptFile(object)) return false;
    const { wholeExports, exportsPassedOn } = this.fileFacts(object.getSourceFile());
    if (exportsPassedOn || wholeExports.length !== 1 || wholeExports[0] !== object) return false;
    // The assignments that give the two names the literal; a third name would hand it on.
    const names = (to) => isModuleExports(ts, to) || (ts.isIdentifier(to) && to.text === "exports");
    let { node, parent } = parentThroughTransparent(ts, object);
    while (ts.isBinaryExpression(parent) && parent.operatorToken.kind === ts.SyntaxKind.EqualsToken && parent.right === node && names(unwrap(ts, parent.left))) {
      ({ node, parent } = parentThroughTransparent(ts, parent));
    }
    return this.isDiscarded(node);
  }

  clientOfDecls(decls) {
    for (const d of decls) {
      const spec = this.clientByDecl.get(d);
      if (spec) return spec;
    }
    return null;
  }

  // `const { apiJson } = api`, `const { apiJson: get } = await import(...)`,
  // `import(...).then(({ apiJson }) => ...)` and a nested `const { a: { apiJson } } = holder`.
  async clientOfBinding(element, depth) {
    const ts = this.ts;
    if (depth > 8) return UNRESOLVED;
    const path = [];
    let holder = element;
    do {
      const pattern = holder.parent;
      if (!ts.isObjectBindingPattern(pattern) || holder.dotDotDotToken) return path.length === 0 ? null : UNRESOLVED;
      const key = holder.propertyName || holder.name;
      if (!(ts.isIdentifier(key) || ts.isStringLiteral(key))) return UNRESOLVED;
      path.unshift(key.text);
      holder = pattern.parent;
    } while (holder && ts.isBindingElement(holder));
    if (!holder) return null;
    const key = path[path.length - 1];
    if (key !== "default" && !this.mayBeProperty(key)) return null;
    if (await this.isRewritten(element.name, holder)) return UNRESOLVED;
    if (ts.isParameter(holder)) {
      // A destructured parameter: the module of a `.then` callback, else a
      // value the analysis cannot see, which may be the client.
      const moduleSym = path.length === 1 ? await this.moduleOfThenParameter(holder, depth) : null;
      if (!moduleSym) return key === "default" ? null : UNRESOLVED;
      return this.clientOfLoadedExport(moduleSym, key, unwrap(ts, this.thenCallOf(holder).expression).expression, depth + 1);
    }
    if (!ts.isVariableDeclaration(holder) || !holder.initializer) return null;
    if (path.length > 1) return this.clientAtPath(holder.initializer, path, depth + 1);
    const moduleSym = await this.moduleOf(holder.initializer, depth);
    if (moduleSym) return this.clientOfLoadedExport(moduleSym, key, holder.initializer, depth + 1);
    return key === "default" ? null : this.clientOfProperty(holder.initializer, key, depth + 1);
  }

  async isRewrittenReceiver(nameNode) {
    const root = this.accessRoot(nameNode);
    if (await this.isUnprovenLoad(root)) return true;
    // Nor is a member a load where `require` is rebound and the load was assigned to it.
    const { assignsRequire, memberWrites } = this.fileFacts(nameNode.getSourceFile());
    if (assignsRequire) {
      for (let e = nameNode.parent.expression; this.ts.isPropertyAccessExpression(e); e = e.expression) {
        for (const write of memberWrites) if (write.value && write.member === e.name.text && (await this.isUnprovenLoad(write.value))) return true;
      }
    }
    const sym = this.ts.isIdentifier(root) ? await this.symbolAt(root) : null;
    const decls = sym ? await sym.declarationNodes() : [];
    const holder = decls.find((d) => this.ts.isVariableDeclaration(d) || this.ts.isParameter(d));
    if (holder && (decls.length > 1 || (await this.isRewritten(holder.name, holder)))) return true;
    // The written `c.f` itself stays a reference.
    return !this.isWriteTarget(nameNode.parent) && (await this.isRewrittenMember(nameNode.parent.expression, nameNode.text));
  }

  // `a.b["c"]` as { root: a, path: ["b", "c"] }, a member that cannot be read as null; null when no name is at the root.
  accessPath(expr) {
    const { base, path } = this.accessChain(expr);
    return this.ts.isIdentifier(base) ? { root: base, path } : null;
  }

  // accessPath of anything: { base, path }.
  accessChain(expr) {
    const ts = this.ts;
    const path = [];
    let base = unwrap(ts, expr);
    while (ts.isPropertyAccessExpression(base) || ts.isElementAccessExpression(base)) {
      path.unshift(this.calleeName(base)?.text ?? null);
      base = unwrap(ts, base.expression);
    }
    return { base, path };
  }

  // Whether something replaces member `name` of what `object` holds: a write of it, or, for the file's own export, a
  // second definition, the first write being its definition.
  async isRewrittenMember(object, name) {
    const read = this.accessPath(object);
    const own = read && this.ownExportPath({ root: read.root, path: [...read.path, name] });
    if (own?.length === 1 && this.fileFacts(object.getSourceFile()).ownWrites.filter((write) => sameMember(write.member, name)).length > 1) return true;
    return Boolean(await this.writeOf(object, name));
  }

  // Whether one write gives the request member `name` to an instance made without it. The member then holds what that
  // write gives or nothing, whenever and however often the write runs, and a call of nothing requests nothing.
  async isDefinedByItsWrite(object, name) {
    const holders = await this.memberWrites.holdersOf(object);
    if (!holders.every((holder) => this.isMadeWithout(holder, name))) return false;
    const writes = [];
    await this.memberWrites.findWrite(holders, name, { every: writes, handed: await this.memberWrites.handedWrites(object, name) });
    return new Set(writes.map((write) => write.at)).size === 1 && !this.memberWrites.removes(writes[0].at);
  }

  // Whether what `holder` stands for is made without the request member `name`: a function, a module that does not
  // export it, or an object literal that spells all its members and not that one.
  isMadeWithout(holder, name) {
    const ts = this.ts;
    // What stands for a package, an argument or what was not read has no kind.
    if (holder.kind === undefined) return false;
    if (ts.isFunctionDeclaration(holder)) return true;
    if (ts.isSourceFile(holder)) return !this.fileFacts(holder).ownWrites.some((write) => sameMember(write.member, name));
    if (ts.isVariableDeclaration(holder)) {
      const value = holder.initializer && unwrap(ts, holder.initializer);
      return Boolean(value) && (ts.isArrowFunction(value) || ts.isFunctionExpression(value));
    }
    return (
      ts.isObjectLiteralExpression(holder) &&
      holder.properties.every((p) => {
        const key = p.name ? nameText(ts, p.name) : null;
        return key !== null && key !== name && key !== "__proto__";
      })
    );
  }

  // The first write of member `name` of an object that gives it, or null. `has`: whether the reader found the object
  // with the member, so a write that only fills a missing one leaves it.
  async writeOf(object, name, has = true) {
    const handed = await this.memberWrites.handedWrites(object, name);
    const holders = await this.memberWrites.holdersOf(object);
    return this.memberWrites.findWrite(holders, name, { has: has && this.stillHas(holders.map((holder) => this.spelledValue(holder, name))), handed });
  }

  // The value the literal `holder` spells for member `name`; undefined where it spells none.
  spelledValue(holder, name) {
    const ts = this.ts;
    if (!this.memberWrites.isLiteral(holder)) return undefined;
    return holder.properties.findLast((p) => ts.isPropertyAssignment(p) && nameText(ts, p.name) === name)?.initializer;
  }

  // findWrite's `has` of a member that is there with these values: false where one is `null` or `undefined`, which any
  // fill replaces; "falsy" where one is nothing else, which `||=` replaces and `??=` leaves; else true.
  stillHas(values) {
    const ts = this.ts;
    let has = true;
    for (const value of values) {
      if (!value || !this.givesNothing(value)) continue;
      const e = unwrap(ts, value);
      if (!(ts.isStringLiteralLike(e) || ts.isNumericLiteral(e) || e.kind === ts.SyntaxKind.FalseKeyword)) return false;
      has = "falsy";
    }
    return has;
  }

  // What marks the hole left for a member read or called that may be another value than its literal gives: { write },
  // {} where the variable holding the literal is assigned again, or null.
  async writtenRead(access, decl) {
    const name = this.calleeName(access)?.text;
    const write = name === undefined ? null : await this.writeOf(access.expression, name);
    if (write) return { write };
    return decl?.parent && this.ts.isObjectLiteralExpression(decl.parent) ? this.writtenAround(decl) : null;
  }

  // writtenRead for the member `prop` declares: of it, and of each literal around it. Kept, since every read of a
  // member asks for every literal that may declare it.
  async writtenAround(prop) {
    let found = this.aroundWrites.get(prop);
    if (found === undefined) {
      const { cuts } = this.memberWrites;
      found = await this.readWrittenAround(prop);
      // An answer a circle cut short holds only for who asked.
      if (this.memberWrites.cuts === cuts && this.memberWrites.depth === 0 && this.openKeys.size === 0) this.aroundWrites.set(prop, found);
    }
    return found;
  }

  async readWrittenAround(prop) {
    const ts = this.ts;
    for (let p = prop; p && p.name && ts.isObjectLiteralExpression(p.parent); ) {
      const name = nameText(ts, p.name);
      const write = name === null ? null : await this.memberWrites.findWrite([p.parent], name, { has: this.stillHas([this.spelledValue(p.parent, name)]), handed: await this.handedByPlace(p.parent, name) });
      if (write) return { write };
      const c = wrappedValue(ts, p.parent);
      if (ts.isVariableDeclaration(c.parent) && c.parent.initializer === c && (await this.isRewritten(c.parent.name, c.parent))) return {};
      p = ts.isPropertyAssignment(c.parent) && c.parent.initializer === c ? c.parent : null;
    }
    return null;
  }

  // Where a write is: the member as it is written there, its file and line.
  writtenAt(write) {
    const { at, object, name, file } = write;
    const sf = at.getSourceFile();
    const [line] = lineColumn(sf, at.getStart(sf));
    const text = this.ts.isCallExpression(at) && object ? `${object.getText()}.${name}` : at.getText();
    return { member: wellFormed(truncate(text, 80)), file, line };
  }

  // Why a method is not stated: `write` may have set it, and is placed where it is not in `sf`, the file reporting it.
  whyWritten(write, sf) {
    let place = "";
    if (write.at.getSourceFile() !== sf) {
      const { file, line } = this.writtenAt(write);
      place = ` at ${this.repoPath(file)}:${line}`;
    }
    return `a write to \`${truncate(write.object.getText(), 40)}\`${place} may set the method`;
  }

  repoPath(file) {
    return path.relative(this.req.repoRoot, file).split(path.sep).join("/");
  }

  // The method a constant expression spells, in capitals; null when it is none.
  async methodText(expr) {
    const text = await this.constantKey(expr);
    return text === UNKNOWN_KEY ? null : text.toUpperCase();
  }

  // Whether the key a literal gives property `prop` may be `name`.
  async keyMayBe(prop, name) {
    const key = await this.propertyName(prop);
    return key === UNKNOWN_KEY || key === name;
  }

  // Whether the computed key of a write, `o[key] = v` or `Reflect.set(o, key, v)` and its kin, may be `property`.
  async writeMayName(at, property) {
    return (await this.writeNames(at, property)) !== false;
  }

  // Whether the write `at`, under a key the syntax does not give, names `property`: null where the key cannot be read.
  async writeNames(at, property) {
    const key = this.ts.isCallExpression(at) ? at.arguments[1] : at.argumentExpression;
    const listed = await this.listedKeys(key);
    if (listed) return listed.includes(property);
    const text = await this.constantKey(key);
    return text === UNKNOWN_KEY ? null : text === property;
  }

  // The names `key` can have as the variable of a loop over a list of them, `for (const k of list)` or
  // `list.forEach((k) => …)`; null for any other key.
  async listedKeys(key) {
    const ts = this.ts;
    const name = unwrap(ts, key);
    const d = ts.isIdentifier(name) ? (await this.declsOf(name))[0] : null;
    if (!d || !ts.isIdentifier(d.name)) return null;
    let list = null;
    if (ts.isVariableDeclaration(d) && ts.isForOfStatement(d.parent.parent)) list = d.parent.parent.expression;
    else if (ts.isParameter(d) && d === d.parent.parameters[0] && ts.isCallExpression(d.parent.parent)) {
      const callee = unwrap(ts, d.parent.parent.expression);
      if (ts.isPropertyAccessExpression(callee) && callee.name.text === "forEach") list = callee.expression;
    }
    if (!list || (await this.assignmentsOf(d)).length > 0) return null;
    list = unwrap(ts, list);
    const held = ts.isIdentifier(list) ? await this.heldValue(list) : list;
    const array = held && unwrap(ts, held);
    if (!array || !ts.isArrayLiteralExpression(array) || !array.elements.every((e) => ts.isStringLiteralLike(e))) return null;
    return array.elements.map((e) => e.text);
  }

  // Whether `delete` takes away only a member that holds `undefined`, as `o[k] === undefined && delete o[k]` does, so
  // nothing that reads it can tell.
  removesNothing(access) {
    const ts = this.ts;
    const K = ts.SyntaxKind;
    const c = parentThroughTransparent(ts, access);
    if (!c?.parent || !ts.isDeleteExpression(c.parent)) return false;
    let node = c.parent;
    while (ts.isExpressionStatement(node.parent) || (ts.isBlock(node.parent) && node.parent.statements.length === 1)) node = node.parent;
    const p = node.parent;
    let test = null;
    if (ts.isIfStatement(p) && p.thenStatement === node) test = p.expression;
    else if (ts.isBinaryExpression(p) && p.operatorToken.kind === K.AmpersandAmpersandToken && p.right === node) test = p.left;
    if (!test) return false;
    const e = unwrap(ts, test);
    if (!ts.isBinaryExpression(e)) return false;
    const other = unwrap(ts, e.right);
    const none = ts.isIdentifier(other) && other.text === "undefined";
    const loose = e.operatorToken.kind === K.EqualsEqualsToken && (none || other.kind === K.NullKeyword);
    const strict = e.operatorToken.kind === K.EqualsEqualsEqualsToken && none;
    return (loose || strict) && unwrap(ts, e.left).getText() === access.getText();
  }

  // The member path of the file's own exports that `read` names (`module.exports.f` is `exports.f`), or null.
  ownExportPath({ root, path }) {
    if (root.text === "exports") return this.isCommonJsName(root) ? path : null;
    return root.text === "module" && path[0] === "exports" && this.isCommonJsName(root) ? path.slice(1) : null;
  }

  // Whether `id` reads the file's CommonJS `module` or `exports`: no member or key of that name, and under no local,
  // parameter or import of it.
  isCommonJsName(id) {
    const ts = this.ts;
    const parent = id.parent;
    if ((parent.name === id || parent.propertyName === id) && !ts.isShorthandPropertyAssignment(parent)) return false;
    return !this.isBound(id);
  }

  // Whether a scope around `id` declares its name.
  isBound(id) {
    return this.bindingScope(id.parent, id.text) !== null;
  }

  // The scope at or above `node` that declares `name`; null when none does.
  bindingScope(node, name) {
    for (let scope = this.scopeOf(node); scope; scope = this.scopeOf(scope.parent)) {
      if (this.boundNames(scope).has(name)) return scope;
    }
    return null;
  }

  // Whether a value has no member to spread or copy: `null`, `false`, `0`, `""`, `void 0` or the global `undefined`.
  givesNothing(expr) {
    const ts = this.ts;
    const e = unwrap(ts, expr);
    if (e.kind === ts.SyntaxKind.NullKeyword || e.kind === ts.SyntaxKind.FalseKeyword || ts.isVoidExpression(e)) return true;
    if (ts.isNumericLiteral(e)) return Number(e.text) === 0;
    if (ts.isStringLiteralLike(e)) return e.text === "";
    return ts.isIdentifier(e) && e.text === "undefined" && !this.isBound(e);
  }

  // The nearest scope at or above `node`, kept for each node passed: every link of `a = b = c` nests one level deeper.
  scopeOf(node) {
    const passed = [];
    let p = node;
    while (p && !this.scopeCache.has(p) && !(p.statements || this.ts.isFunctionLike(p))) {
      passed.push(p);
      p = p.parent;
    }
    const scope = p && (this.scopeCache.get(p) ?? p);
    for (const each of passed) this.scopeCache.set(each, scope);
    return scope;
  }

  // The names a scope binds, once per scope: a large file asks for its top level at every `exports.f`. A `var`, and a
  // declaration of a `case` clause, which the other clauses read too, belong to the whole function or file.
  boundNames(scope) {
    let names = this.boundNameCache.get(scope);
    if (names !== undefined) return names;
    const ts = this.ts;
    names = new Set();
    const bind = (name) => this.bindName(names, name);
    const blockScoped = (list) => (list.flags & ts.NodeFlags.BlockScoped) !== 0;
    const declare = (statement) => {
      if (statement.flags & ts.NodeFlags.Ambient) return;
      if (ts.isVariableStatement(statement)) statement.declarationList.declarations.forEach((d) => bind(d.name));
      else if (ts.isImportDeclaration(statement)) {
        const { name, namedBindings } = statement.importClause || {};
        bind(name);
        bind(namedBindings?.name);
        namedBindings?.elements?.forEach((el) => bind(el.name));
      } else bind(statement.name);
    };
    const whole = ts.isFunctionLike(scope) || ts.isSourceFile(scope);
    if (ts.isFunctionLike(scope)) scope.parameters.forEach((param) => bind(param.name));
    if (!ts.isCaseOrDefaultClause(scope)) {
      for (const statement of scope.statements || []) {
        if (whole || !ts.isVariableStatement(statement) || blockScoped(statement.declarationList)) declare(statement);
      }
    }
    if (whole) {
      walkNodes(ts, scope, (n) => {
        if (n === scope) return true;
        if (ts.isFunctionLike(n)) return false;
        if (ts.isVariableDeclarationList(n) && !blockScoped(n)) n.declarations.forEach((d) => bind(d.name));
        else if (ts.isCaseOrDefaultClause(n)) n.statements.forEach(declare);
        // A declaration stands only among statements, so no expression is entered: minified code is mostly those.
        return ts.isStatement(n) || ts.isModuleBlock(n) || ts.isCaseBlock(n) || ts.isCaseOrDefaultClause(n) || ts.isCatchClause(n);
      });
    }
    this.boundNameCache.set(scope, names);
    return names;
  }

  // Adds to `names` what the declaration name or binding pattern `name` binds, however deep a pattern nests.
  bindName(names, name) {
    const left = [name];
    while (left.length > 0) {
      const each = left.pop();
      if (!each) continue;
      if (this.ts.isIdentifier(each)) names.add(each.text);
      else for (const element of each.elements || []) left.push(element.name);
    }
  }

  // Whether other files reach `name` of `scope` by its text: a file or a namespace's body declares it as an export, or
  // a global script declares it. `export { f }` and `export default f` are rename edges instead.
  isSharedName(scope, name) {
    const ts = this.ts;
    if (ts.isSourceFile(scope) && !this.fileFacts(scope).isModule) return true;
    if (!ts.isSourceFile(scope) && !ts.isModuleBlock(scope)) return false;
    let names = this.exportedNameCache.get(scope);
    if (!names) {
      this.exportedNameCache.set(scope, (names = new Set()));
      for (const statement of scope.statements) {
        if (!hasModifier(ts, statement, ts.SyntaxKind.ExportKeyword)) continue;
        if (ts.isVariableStatement(statement)) statement.declarationList.declarations.forEach((d) => this.bindName(names, d.name));
        else if (ts.isImportEqualsDeclaration(statement)) this.bindName(names, statement.name);
      }
    }
    return names.has(name);
  }

  // The key heldFetchNames keeps the variable `id` declares or reads under: its name in the scope that declares it, so
  // that one letter in a thousand scopes of a minified file is a thousand variables. An undeclared name, and one other
  // files reach by its text, is that text, as a member, an object key and an export are.
  nameKey(id) {
    const name = id.text;
    // A function's own name is declared around it: a parameter of the same name is another variable.
    const own = this.ts.isFunctionDeclaration(id.parent) && id.parent.name === id;
    const scope = this.bindingScope(own ? id.parent.parent : id, name);
    if (!scope || this.isSharedName(scope, name)) return name;
    let keys = this.localKeys.get(scope);
    if (!keys) this.localKeys.set(scope, (keys = new Map()));
    let key = keys.get(name);
    if (!key) keys.set(name, (key = { name }));
    return key;
  }

  // Whether what the callee or member name `node` denotes may hold `fetch`, by heldFetchNames.
  mayHoldFetch(node) {
    const keys = this.fetchNames.get(node.text);
    return Boolean(keys) && keys.has(this.ts.isIdentifier(node) && !this.isMemberAccess(node) ? this.nameKey(node) : node.text);
  }

  // One walk of a file: its calls, whether it has module syntax or declares a `require`, its aliases of `require`, its
  // writes of members, those of its own exports, what it assigns to `module.exports`, how often it uses that or
  // `exports` other than to test it, the nodes that bind a name to a value, and those that may rename one
  // (RENAMING_KINDS).
  fileFacts(sf) {
    let facts = this.fileFactCache.get(sf);
    if (facts !== undefined) return facts;
    const ts = this.ts;
    const K = ts.SyntaxKind;
    facts = { renameSites: [], calls: [], isModule: this.hasModuleSyntax(sf), declaresRequire: false, assignsRequire: false, requireAliases: new Set(), constructions: [], memberWrites: [], ownWrites: [], picked: new Map(), wholeExports: [], exportsUses: 0, exportsPassedOn: false, exportsRejoinedAt: Infinity, bindings: [] };
    // Reading a name costs a decode, so names are read only where the text can spell one looked for: at its end, or
    // with an escape.
    const loads = sf.text.includes("require");
    const exporting = sf.text.includes("exports");
    const words = [...(loads ? ["require"] : []), ...(exporting ? ["exports", "module"] : [])];
    const mayName = (node) => words.some((word) => sf.text.endsWith(word, node.end)) || (words.length > 0 && sf.text.slice(node.pos, node.end).includes("\\"));
    // A write of `member` (null: a key the syntax does not give) of `object` at `at`, which stores `value`: a definition
    // of the file's own exports, or else a write of the object.
    const add = (object, member, at, value = null) => {
      const read = this.accessPath(object);
      const own = read && this.ownExportPath({ root: read.root, path: [...read.path, member] });
      if (own?.length === 1) {
        if (value && member !== null) facts.bindings.push({ name: member, value });
        const unsets = value && isUndefinedValue(ts, assignedValue(ts, value));
        // `exports.f = void 0` at the top level of the file, before any value for `f`, is the placeholder tsc and Babel
        // write: it neither defines nor replaces `f`.
        if (!(unsets && isTopLevel(ts, value.parent) && !facts.ownWrites.some((write) => sameMember(write.member, own[0])))) {
          facts.ownWrites.push({ member: own[0], at });
        }
      } else if (own?.length === 0) {
        if (!value) return;
        // `module.exports = { f }` is a write of each member it names.
        facts.wholeExports.push(assignedValue(ts, value));
        for (const key of this.literalKeys(assignedValue(ts, value))) if (key !== null) facts.ownWrites.push({ member: key, at });
      } else facts.memberWrites.push({ object, member, at, value, ...this.fillOf(at) });
    };
    const renaming = new Set(RENAMING_KINDS.map((kind) => K[kind]));
    const collect = (node) => {
      if (renaming.has(node.kind)) facts.renameSites.push(node);
      switch (node.kind) {
        case K.NewExpression:
          facts.constructions.push(node);
          break;
        case K.CallExpression:
          facts.calls.push(node);
          {
            const keys = this.keysWrittenBy(node);
            if (keys.length > 0) for (const key of new Set(keys)) add(node.arguments[0], key, node, this.givenValue(node, key));
          }
          break;
        case K.Identifier:
          if (!mayName(node)) break;
          if (loads && node.text === "require") {
            if (node.parent.name === node && !ts.isPropertyAccessExpression(node.parent)) facts.declaresRequire = true;
            // `require = fake` rebinds the loader itself.
            else if (isWriteTarget(ts, node) && !this.isBound(node)) facts.assignsRequire = true;
          }
          // `const m = module` hands the exports to another name.
          else if (exporting && (node.text === "exports" || node.text === "module") && this.isCommonJsName(node) && !this.isOnlyTested(node)) {
            facts.exportsPassedOn ||= this.passesOn(node);
            // `module` alone hands the exports to another name only where a variable takes it.
            if (node.text === "exports" || (node.parent.initializer === node && ts.isVariableDeclaration(node.parent))) facts.exportsUses++;
            if (node.text === "exports" && this.joinsModuleExports(node)) facts.exportsRejoinedAt = Math.min(facts.exportsRejoinedAt, node.pos);
          }
          break;
        case K.VariableDeclaration:
          if (node.initializer) facts.bindings.push(node);
          for (const value of this.memberWrites.elementsOf(node)) facts.bindings.push({ name: node.name, value });
          this.memberWrites.declarePicked(node, facts.picked);
          if (loads && ts.isIdentifier(node.name) && node.initializer && this.isConstDeclaration(node)) {
            const init = unwrap(ts, node.initializer);
            if (ts.isIdentifier(init) && init.text === "require") facts.requireAliases.add(node.name.text);
          }
          break;
        case K.PropertyAssignment:
        case K.ShorthandPropertyAssignment:
          facts.bindings.push(node);
          break;
        case K.PropertyDeclaration:
          if (node.initializer) facts.bindings.push(node);
          break;
        case K.ImportSpecifier:
          this.memberWrites.declarePicked(node, facts.picked);
          break;
        case K.Parameter:
          if (node.initializer) facts.bindings.push(node);
          for (const value of this.memberWrites.elementsOf(node)) facts.bindings.push({ name: node.name, value });
          this.memberWrites.declarePicked(node, facts.picked);
          break;
        case K.PropertyAccessExpression:
        case K.ElementAccessExpression:
          if (exporting && isModuleExports(ts, node) && this.isCommonJsName(node.expression) && !this.isOnlyTested(node)) {
            facts.exportsUses++;
            facts.exportsPassedOn ||= this.passesOn(node);
          }
          if (this.isWriteTarget(node) && !this.removesNothing(node)) add(node.expression, this.writtenMember(node), node, this.assignedTo(node));
          break;
      }
    };
    try {
      walkNodes(ts, sf, collect);
    } catch (err) {
      // Asked for by whoever reads another file, so the failure is this file's and not the asker's.
      const src = this.sourceOf(sf);
      if (!src) throw err;
      this.failed(src, err);
    }
    this.fileFactCache.set(sf, facts);
    return facts;
  }

  // Whether `expr`, which names `module`, `exports` or `module.exports`, hands that object to other code: anything but
  // reading or writing a member of it, assigning it, or joining the two names.
  passesOn(expr) {
    const ts = this.ts;
    const { node, parent } = parentThroughTransparent(ts, expr);
    if (ts.isPropertyAccessExpression(parent) || ts.isElementAccessExpression(parent)) return parent.expression !== node;
    if (!ts.isBinaryExpression(parent) || parent.operatorToken.kind !== ts.SyntaxKind.EqualsToken) return true;
    const to = unwrap(ts, parent.left);
    return parent.left !== node && !isModuleExports(ts, to) && !(ts.isIdentifier(to) && to.text === "exports");
  }

  // Whether nothing takes the value of `expr`.
  isDiscarded(expr) {
    const ts = this.ts;
    let node = expr;
    // An assignment takes the value, though it passes it on.
    const takes = (p) => ts.isBinaryExpression(p) && p.operatorToken.kind === ts.SyntaxKind.EqualsToken;
    while (!takes(node.parent) && givesValue(ts, node.parent, node)) node = node.parent;
    const parent = node.parent;
    // Nothing takes what a comma leaves on its left.
    return ts.isExpressionStatement(parent) || (ts.isBinaryExpression(parent) && parent.operatorToken.kind === ts.SyntaxKind.CommaToken && parent.left === node);
  }

  // Whether `id` is assigned what `module.exports` holds, leaving the two names one object: `exports = module.exports`
  // and `exports = module.exports = v`, either way round.
  joinsModuleExports(id) {
    const ts = this.ts;
    const assigns = (e) => ts.isBinaryExpression(e) && e.operatorToken.kind === ts.SyntaxKind.EqualsToken;
    const assignment = id.parent;
    if (!assigns(assignment) || assignment.left !== id) return false;
    const value = unwrap(ts, assignment.right);
    return isModuleExports(ts, value) || (assigns(value) && isModuleExports(ts, value.left)) || (assigns(assignment.parent) && isModuleExports(ts, assignment.parent.left));
  }

  // The member `o.name` or `o["name"]` writes, or `o[0]`; null for a computed key.
  writtenMember(access) {
    const name = this.calleeName(access);
    if (name) return name.text;
    const key = unwrap(this.ts, access.argumentExpression);
    return this.ts.isNumericLiteral(key) ? key.text : null;
  }

  // What `access = value` assigns; null for any other write of `access`.
  assignedTo(access) {
    const c = parentThroughTransparent(this.ts, access);
    const a = c && c.parent;
    return a && this.ts.isBinaryExpression(a) && a.left === c.node && a.operatorToken.kind === this.ts.SyntaxKind.EqualsToken ? a.right : null;
  }

  // { fill, needs } of the write at `at`. `fill`: the value it gives a member that has none, leaving one that has, as
  // in `o.m ||= v`, `o.m ??= v`, `o.m = o.m || v`, `if (!o.m) o.m = v` and `o.m = o.m.bind(o)`; null for any other
  // write. `needs`: the members of `o` that the conditions above the write ask for, as in `if (o.body)`; a write that
  // needs the member it writes only rewrites it. Read from the syntax, so also where no client's init is in question.
  fillOf(at) {
    const ts = this.ts;
    const K = ts.SyntaxKind;
    const filled = (fill, needs = []) => ({ fill, needs });
    const c = ts.isCallExpression(at) ? null : parentThroughTransparent(ts, at);
    const a = c && c.parent;
    if (!a || !ts.isBinaryExpression(a) || a.left !== c.node) return filled(null);
    const op = a.operatorToken.kind;
    const conjuncts = (condition) => {
      const e = unwrap(ts, condition);
      if (ts.isBinaryExpression(e) && e.operatorToken.kind === K.AmpersandAmpersandToken) return [...conjuncts(e.left), ...conjuncts(e.right)];
      return [e];
    };
    const asked = this.conditionsAbove(at, this.enclosingFunction(at), false).filter((test) => test.condition && test.holds).flatMap((test) => conjuncts(test.condition));
    const sibling = (e) => ts.isPropertyAccessExpression(e) && at.expression && e.expression.getText() === at.expression.getText();
    const needs = asked.filter(sibling).map((e) => e.name.text);
    if (op === K.BarBarEqualsToken) return filled(a.right, needs);
    if (op === K.QuestionQuestionEqualsToken) return { ...filled(a.right, needs), nullish: true };
    if (op !== K.EqualsToken) return filled(null);
    const right = unwrap(ts, a.right);
    const isSameMember = (e) => unwrap(ts, e).getText() === at.getText();
    if (ts.isCallExpression(right)) {
      const bind = unwrap(ts, right.expression);
      if (ts.isPropertyAccessExpression(bind) && this.calleeName(bind).text === "bind" && isSameMember(bind.expression)) return filled(a.right, needs);
    }
    const orElse = ts.isBinaryExpression(right) && [K.BarBarToken, K.QuestionQuestionToken].includes(right.operatorToken.kind);
    if (orElse && isSameMember(right.left)) return { ...filled(right.right, needs), nullish: right.operatorToken.kind === K.QuestionQuestionToken };
    const fill = asked.some((e) => ts.isPrefixUnaryExpression(e) && e.operator === K.ExclamationToken && isSameMember(e.operand));
    // Not a `fill`, which a client's init takes to keep a method that is falsy too.
    const absent = (value) => isUndefinedValue(ts, unwrap(ts, value)) || unwrap(ts, value).kind === K.NullKeyword;
    const whereUndefined = asked.some((e) => {
      if (!ts.isBinaryExpression(e)) return false;
      const strict = e.operatorToken.kind === K.EqualsEqualsEqualsToken;
      if (!strict && e.operatorToken.kind !== K.EqualsEqualsToken) return false;
      // `== null` asks for `undefined` too.
      const asks = (value) => (strict ? isUndefinedValue(ts, unwrap(ts, value)) : absent(value));
      return (isSameMember(e.left) && asks(e.right)) || (isSameMember(e.right) && asks(e.left));
    });
    return { ...filled(fill ? a.right : null, needs), whereUndefined };
  }

  // The members one of OBJECT_WRITERS writes on its first argument.
  keysWrittenBy(call) {
    const ts = this.ts;
    const writer = call.arguments.length < 2 ? null : calledMember(ts, call);
    if (!OBJECT_WRITERS.has(writer)) return [];
    const method = writer.slice(writer.indexOf(".") + 1);
    if (method === "assign") return call.arguments.slice(1).flatMap((source) => this.literalKeys(source));
    if (method === "defineProperties") return this.literalKeys(call.arguments[1]);
    const key = unwrap(ts, call.arguments[1]);
    return [ts.isStringLiteralLike(key) ? key.text : null];
  }

  // The value an `Object.assign` or `Reflect.set` call gives member `key`, where the call spells it; else null.
  givenValue(call, key) {
    const ts = this.ts;
    const method = key === null ? null : this.calleeName(call.expression)?.text;
    if (method === "set") return call.arguments[2] || null;
    if (method !== "assign") return null;
    let value = null;
    for (const source of call.arguments.slice(1)) {
      const literal = unwrap(ts, source);
      if (!ts.isObjectLiteralExpression(literal)) continue;
      for (const prop of literal.properties) if (ts.isPropertyAssignment(prop) && nameText(ts, prop.name) === key) value = prop.initializer;
    }
    return value;
  }

  // Whether the name a binding declares may be another value than the checker says: assigned again, taken from an
  // object whose member the file assigns, or given by a `require` that is not the loader.
  async isRewrittenBinding(decl) {
    const ts = this.ts;
    let holder = decl;
    const path = [];
    while (holder && ts.isBindingElement(holder)) {
      path.unshift(nameText(ts, holder.propertyName || holder.name));
      holder = holder.parent.parent;
    }
    if (!holder || !ts.isVariableDeclaration(holder) || !holder.initializer) return false;
    if (await this.isUnprovenLoad(holder.initializer)) return true;
    if (path.length === 0) return false;
    if (await this.isRewritten(decl.name, holder)) return true;
    return path.length === 1 && (await this.isRewrittenMember(holder.initializer, path[0]));
  }

  // The identifiers a file assigns, by name.
  writeTargets(sf) {
    let writes = this.writeTargetCache.get(sf);
    if (writes === undefined) {
      writes = new Map();
      walkNodes(this.ts, sf, (node) => {
        if (this.ts.isIdentifier(node) && isWriteTarget(this.ts, node)) writes.set(node.text, [...(writes.get(node.text) || []), node]);
      });
      this.writeTargetCache.set(sf, writes);
    }
    return writes;
  }

  // A direct `eval(...)` or a `with` statement can assign any binding of its file by name.
  hasDynamicScope(sf) {
    let found = this.dynamicScopeFiles.get(sf);
    if (found === undefined) {
      const ts = this.ts;
      found = false;
      walkNodes(ts, sf, (n) => {
        if (ts.isWithStatement(n) || (ts.isCallExpression(n) && ts.isIdentifier(n.expression) && n.expression.text === "eval")) found = true;
        return !found;
      });
      this.dynamicScopeFiles.set(sf, found);
    }
    return found;
  }

  // handedWrites for a literal read where it stands, through the variable that holds it or a literal around it:
  // `p.api.base = …` in a function handed `cfg` writes the `api` of `const cfg = { api: {…} }`.
  async handedByPlace(literal, name) {
    const ts = this.ts;
    const keys = [];
    for (let c = wrappedValue(ts, literal); ; c = wrappedValue(ts, c.parent.parent)) {
      const at = c.parent;
      if (ts.isVariableDeclaration(at) && at.initializer === c) return keys.length > 0 && ts.isIdentifier(at.name) ? this.memberWrites.handedWrites(null, name, [{ base: at.name, keys }]) : [];
      const key = ts.isPropertyAssignment(at) && at.initializer === c ? nameText(ts, at.name) : null;
      if (key === null) return [];
      keys.unshift(key);
    }
  }

  // Whether the `let`, `var` or parameter binding `name` is assigned another value or declared again in its file.
  async isRewritten(name, holder) {
    const ts = this.ts;
    if (ts.isVariableDeclaration(holder) ? this.isConstDeclaration(holder) : !ts.isParameter(holder)) return false;
    if (!ts.isIdentifier(name) || this.hasDynamicScope(name.getSourceFile())) return true;
    const own = await this.symbolAt(name);
    const decls = own ? await own.declarationNodes() : [];
    if (decls.length !== 1) return true;
    for (const write of this.writeTargets(name.getSourceFile()).get(name.text) || []) {
      if (write !== name && (await this.rawDeclOf(write)) === decls[0]) return true;
    }
    return false;
  }

  // The client at `path` of a value, followed through inline object literals and modules; anything else, a const
  // included, may have changed since it was written, and may hold it.
  async clientAtPath(expr, path, depth) {
    const ts = this.ts;
    if (depth > 8) return UNRESOLVED;
    const [key, ...rest] = path;
    const e = unwrap(ts, expr);
    if (await this.writeOf(e, key)) return UNRESOLVED;
    const moduleSym = await this.moduleOf(e, depth);
    if (moduleSym) return rest.length === 0 ? this.clientExport(moduleSym, key, depth + 1) : UNRESOLVED;
    if (ts.isObjectLiteralExpression(e)) {
      let found = null;
      for (const prop of e.properties) {
        const name = prop.name && !ts.isComputedPropertyName(prop.name) ? nameText(ts, prop.name) : null;
        if (name === null) return UNRESOLVED;
        if (name === key) found = prop;
      }
      if (!found) return null;
      const value = ts.isShorthandPropertyAssignment(found) ? found.name : ts.isPropertyAssignment(found) ? found.initializer : null;
      if (!value) return null;
      return rest.length === 0 ? this.clientOf(value, depth + 1) : this.clientAtPath(value, rest, depth + 1);
    }
    return UNRESOLVED;
  }

  // The client held in property `name` of a value, by its type. An unknown
  // type may hold the client.
  async clientOfProperty(value, name, depth) {
    const ts = this.ts;
    if (isJavaScriptFile(value)) return UNRESOLVED;
    const type = await this.checker.getTypeAtLocation(value);
    const prop = type && (await type.getProperty(name));
    if (prop) return this.clientOfSymbol(prop, depth);
    return type && type.flags & (ts.TypeFlags.Any | ts.TypeFlags.Unknown) ? UNRESOLVED : null;
  }

  async builderOf(expr) {
    const nameNode = this.calleeName(expr);
    if (!nameNode || !this.builderNames.has(nameNode.text)) return null;
    for (const d of await this.declsOf(nameNode)) {
      const name = this.builderByDecl.get(d);
      if (name !== undefined) return { name, decl: d };
    }
    return null;
  }

  insideDeclarations(node, declMap) {
    for (let p = node.parent; p; p = p.parent) if (declMap.has(p)) return true;
    return false;
  }

  // `nameAt` is where the function's name is written, [line, column], which
  // tells apart functions that start on one line (`{ a: () => ..., b: () => ... }`).
  enclosingCaller(node, sf) {
    for (let p = node.parent; p; p = p.parent) {
      if (this.ts.isFunctionLike(p) && this.ts.bodyOf(p)) {
        const place = callerPlace(this.ts, p);
        if (place !== undefined) {
          return {
            name: place.name,
            defLine: lineColumn(sf, p.getStart(sf))[0],
            nameAt: place.node === null ? [null, null] : lineColumn(sf, place.node.getStart(sf)),
          };
        }
      }
    }
    return { name: null, defLine: null, nameAt: [null, null] };
  }

  location(node, src) {
    const sf = src ? src.sf : node.getSourceFile();
    const [line, column] = lineColumn(sf, node.getStart(sf));
    return { file: src ? src.path : sf.fileName, line, column };
  }

  // The node's own file: a URL value may live in another module than the call.
  rawText(node) {
    return wellFormed(truncate(node.getText(), RAW_MAX));
  }

  addLimitation(kind, src, node, message) {
    const { line } = this.location(node, src);
    const key = `${kind}\0${src.path}\0${line}\0${message}`;
    if (this.limitationKeys.has(key)) return;
    this.limitationKeys.add(key);
    this.limitations.push({ kind, file: src.path, line, message: wellFormed(message) });
  }

  // Test files are never matched, so their unreadable calls lose nothing.
  addUnresolved(src, node, client, reason, write = null, detail = {}) {
    if (src?.isTest) return;
    const loc = this.location(node, src);
    const written = write && { ...this.writtenAt(write), ...(write.how && write.how !== "written" ? { how: write.how } : {}) };
    this.unresolved.push({ ...loc, client, reason, text: this.rawText(node), ...(written ? { written } : {}), ...detail });
  }

  // A `client_not_resolved` diagnostic at `node`, with what left the client unproven where that is found: `expr` is
  // what was read, or the client it is a member of.
  async addUnproven(src, node, client, ...exprs) {
    if (src.isTest) return;
    let why = null;
    for (const expr of exprs) why ||= await this.whyUnresolved(expr);
    this.addUnresolved(src, node, client, "client_not_resolved", why);
  }

  async walkClientCalls(src) {
    const calls = this.callsIn(src);
    await this.checker.prefetchSymbols(this.clientCallQueries(calls));
    for (const call of calls) await this.clientCallAt(call, src);
    await this.reportUnprovenLoads(src);
  }

  // The file's call expressions, in the order a walk of the file visits them.
  callsIn(src) {
    return this.fileFacts(src.sf).calls;
  }

  // The names clientCallAt asks the checker about for these calls, to resolve
  // in one request (CheckerView.prefetchSymbols): nearly all of the analysis's
  // questions are a callee's name. It mirrors the checks that lead
  // globalClientOf, instanceMemberOf, clientOf and packageClientOf to a
  // symbol; a name it misses is still resolved, by a request of its own.
  clientCallQueries(calls) {
    const ts = this.ts;
    const names = new Set();
    const add = (expr, isCallee) => {
      const name = this.calleeName(expr);
      if (!name) return;
      const anyIdentifier = this.packageNames.has(name.text) || (isCallee && (this.globalClients.has(name.text) || this.mayHoldFetch(name)));
      if (this.clientNames.has(name.text) || (anyIdentifier && ts.isIdentifier(unwrap(ts, expr)))) names.add(name);
    };
    for (const call of calls) {
      add(call.expression, true);
      const callee = unwrap(ts, call.expression);
      if (!(ts.isPropertyAccessExpression(callee) || ts.isElementAccessExpression(callee))) continue;
      const member = this.calleeName(callee);
      if (member && (INSTANCE_VERBS.has(member.text) || member.text === INSTANCE_REQUEST)) add(callee.expression, false);
    }
    return [...names];
  }

  async clientCallAt(node, src) {
    const known = await this.knownClientCall(node);
    if (!known) return;
    const { spec, verb, nameNode } = known;
    if (spec.kind === "global" && spec.label === "fetch") this.fetchSites.push({ file: src.path, line: this.location(node, src).line, unsure: !!known.unsure });
    if (nameNode) this.handledRefs.add(nameNode);
    // `axios.create().get(url)` names `axios` for the client, and `get` is no reference to a client called that.
    if (known.memberNode) this.handledRefs.add(known.memberNode);
    // A load called where it stands, `require("./api")(url)`, has no name of its own.
    const name = nameNode?.text ?? "require";
    if (spec === UNRESOLVED) {
      if (!this.insideDeclarations(node, this.clientByDecl) && !(nameNode && (await this.isPrivateElsewhere(nameNode)))) {
        // Of an instance's `api.get`, the write may be of `get` or of `api`.
        await this.addUnproven(src, node, name, node.expression, ...(verb ? [unwrap(this.ts, node.expression).expression] : []));
      }
      return;
    }
    if (this.subclassedSpecs.has(spec)) return;
    if (!(await this.provenMethodClient(nameNode, spec))) {
      if (!this.insideDeclarations(node, this.clientByDecl)) await this.addUnproven(src, node, name, node.expression);
      return;
    }
    const applied = known.applied ? appliedArguments(this.ts, node) : null;
    // What a client sends to the URL it was given is read where it is called: that what sends it may not be `fetch`
    // adds nothing there, and `fetch.apply` is not followed.
    const url = known.applied && !applied ? node.arguments[1] : (applied || node.arguments)[spec.urlArg];
    if ((known.applied || known.unsure) && (await this.isInReadClient(node, url))) return;
    if (!known.applied && (await this.ownRequestOfClient(node, spec, verb))) return;
    if (await this.passesOnReplacedFetch(node, known)) return;
    // `init` judges these by what the replacement changes, not by what of them is read or matches.
    if (this.req.setAsideReplaced && (await this.isReplacementRequest(node, known)) && !(await this.replacementIsCalled(node)) && (await this.isCallersRequest(node, known))) return;
    if (known.based) return this.addUnresolved(src, node, spec.label, "instance_base_unknown");
    if (known.unsure) return this.unsureFetch(node, spec, known.applied ? applied : node.arguments, src);
    if (known.applied) {
      if (!applied) return this.addUnresolved(src, node, spec.label, "spread_arguments");
      return this.clientCall(node, spec, src, { env: new Map(), site: node, args: applied });
    }
    if (await this.readAtForwardedSites(node, spec, verb, src)) return;
    if (!known.applied && !known.unsure && (await this.sendsCallersUrl(node, known))) {
      // The callers' rows already name what such a request sends.
      if (await this.sendsListedRequest(node)) return;
      return this.addUnresolved(src, node, spec.label, "url_not_static");
    }
    if (spec.kind === "instance") await this.instanceCall(node, spec, verb, src);
    else await this.clientCall(node, spec, src);
  }

  // The client a call is made on: { spec, verb, nameNode }, `verb` the
  // instance member called (INSTANCE_REQUEST for the instance itself) and
  // `nameNode` the name that denotes the client (null for a global). Null when
  // the callee is no client.
  async knownClientCall(node) {
    const global = await this.globalClientOf(node.expression);
    if (global) return { spec: global, verb: null, nameNode: null };
    const via = this.functionMethodOf(unwrap(this.ts, node.expression));
    if (via && via.method !== "bind") {
      const reached = await this.reachedFetch(node);
      if (reached) return reached;
    }
    const member = await this.instanceMemberOf(node.expression);
    let known = member && { spec: member.spec, verb: member.name, nameNode: member.object, based: member.based, memberNode: member.memberNode };
    if (!known) {
      const spec = (await this.clientOf(node.expression)) || (await this.packageClientOf(node.expression));
      if (!spec) return this.reachedFetch(node);
      const verb = spec !== UNRESOLVED && spec.kind === "instance" ? INSTANCE_REQUEST : null;
      known = { spec, verb, nameNode: this.calleeName(node.expression) };
    }
    if (known.verb !== INSTANCE_REQUEST || known.spec === UNRESOLVED || !(await this.takesUrlFirst(node, known.spec))) return known;
    return { ...known, spec: this.urlFirst(known.spec), verb: null };
  }

  // The configured `fetch` a call reaches other than as `fetch(…)`: under another name or as a member, through `.call`
  // or `.apply`. `unsure` where what is called may also be something else; `applied` where the arguments stand in an
  // array.
  async reachedFetch(call) {
    const ts = this.ts;
    const spec = this.globalClients.get("fetch");
    if (!spec) return null;
    const callee = unwrap(ts, call.expression);
    const via = this.functionMethodOf(callee);
    const through = via && via.method !== "bind" ? via.method : null;
    const target = through ? via.target : callee;
    const name = this.calleeName(target);
    // `(native ?? nodeFetch)(url)` writes no `fetch` where it calls it.
    const choice = ts.isBinaryExpression(target) || ts.isConditionalExpression(target);
    if (name ? !this.mayHoldFetch(name) : !choice && !MENTIONS_FETCH.test(target.getText())) return null;
    const held = await this.fetchIn(target);
    if (!held) return null;
    return { spec: through === "call" ? this.calledFetch(spec) : spec, verb: null, nameNode: null, reached: target, unsure: held === MAY_FETCH, applied: through === "apply" };
  }

  // IS_FETCH where `expr` is certainly the built-in `fetch`, or an `a` that cannot be called: `fetch`, a global object's
  // own, `.bind` of one, and a `const` or a default export of one. MAY_FETCH where anything else may hold it, else null.
  // The one reading of what `fetch` is. Undefined for a value that only goes round.
  async fetchIn(expr, met = null) {
    const e = unwrap(this.ts, expr);
    // A call is asked about by every walk and wrapper round, so what a whole expression holds is read once.
    if (met === null) {
      if (!this.fetchAnswers.has(e)) this.fetchAnswers.set(e, await this.fetchIn(e, new Map()));
      return this.fetchAnswers.get(e);
    }
    // Undefined while `e` is being read, and each node is read once.
    if (met.has(e)) return met.get(e);
    met.set(e, undefined);
    const held = await this.fetchInNode(e, met);
    met.set(e, held);
    return held;
  }

  async fetchInNode(e, met) {
    const ts = this.ts;
    const K = ts.SyntaxKind;
    const readFetch = async (x) => (x ? this.fetchIn(x, met) : null);
    // What cannot be called adds nothing to a choice: `ready ? window.fetch : undefined` is fetch wherever it is called.
    if (this.givesNothing(e)) return undefined;
    if (ts.isConditionalExpression(e)) return eitherFetch([await readFetch(e.whenTrue), await readFetch(e.whenFalse)]);
    if (ts.isBinaryExpression(e)) {
      const op = e.operatorToken.kind;
      // `a && b` is `b`, or an `a` that is falsy and so cannot be called.
      if (op === K.EqualsToken || op === K.CommaToken || op === K.AmpersandAmpersandToken) return readFetch(e.right);
      if (op === K.BarBarToken || op === K.QuestionQuestionToken) return eitherFetch([await readFetch(e.left), await readFetch(e.right)]);
      return null;
    }
    if (ts.isCallExpression(e)) {
      const via = this.functionMethodOf(unwrap(ts, e.expression));
      return via?.method === "bind" ? readFetch(via.target) : null;
    }
    let d = null;
    if (ts.isPropertyAccessExpression(e) || ts.isElementAccessExpression(e)) {
      const name = this.memberNameNode(e);
      if (!name) return null;
      if (name.text === "fetch" && (await this.isGlobalObject(e.expression))) return IS_FETCH;
      // Only a name heldFetchNames met is asked about, so that other member calls cost nothing.
      if (this.mayHoldFetch(name)) d = await this.memberDecl(e.expression, name.text, name);
    } else if (ts.isIdentifier(e)) {
      if (e.text === "fetch" && (await this.isUnshadowed(e))) return IS_FETCH;
      // A name destructured from `require()` is an alias that may resolve to nothing: its own declaration says.
      d = (await this.declsOf(e))[0] || (await this.rawDeclOf(e));
    }
    return d ? this.fetchHeldBy(d, readFetch) : null;
  }

  // fetchIn of what the declaration `d` of a name or member holds; `readFetch` reads a value it is given.
  async fetchHeldBy(d, readFetch) {
    const ts = this.ts;
    const holder = ts.isBindingElement(d) && ts.isObjectBindingPattern(d.parent) && !d.dotDotDotToken ? d.parent.parent : null;
    // `const { fetch } = window` takes the global object's own.
    const taken = Boolean(holder) && ts.isVariableDeclaration(holder) && Boolean(holder.initializer) && nameText(ts, d.propertyName || d.name) === "fetch" && (await this.isGlobalObject(holder.initializer));
    const values = await this.valuesHeld(d);
    // What declares no value, as a signature or a `declare const`, holds something else.
    if (!taken && values.length === 0) return null;
    const held = taken ? [IS_FETCH] : [];
    for (const value of values) held.push(await readFetch(value));
    const found = eitherFetch(held);
    const certain = ts.isExportAssignment(d) || (taken ? this.isConstDeclaration(holder) : this.isConstDeclaration(d) && ts.isIdentifier(d.name));
    return certain ? found : found && MAY_FETCH;
  }

  // [name, value] where `node` declares or assigns a name or member, as written: no name for a default export, no
  // value where none is given; null for any other node.
  givenAt(node) {
    const ts = this.ts;
    const K = ts.SyntaxKind;
    if (ts.isExportAssignment(node)) return [null, node.expression];
    if (ts.isShorthandPropertyAssignment(node)) return [node.name, node.name];
    if (ts.isVariableDeclaration(node) || ts.isPropertyAssignment(node) || ts.isPropertyDeclaration(node) || ts.isParameter(node) || ts.isBindingElement(node)) {
      return [node.name, node.initializer];
    }
    const assigns = ts.isBinaryExpression(node) && [K.EqualsToken, K.BarBarEqualsToken, K.QuestionQuestionEqualsToken].includes(node.operatorToken.kind);
    if (!assigns) return null;
    const to = unwrap(ts, node.left);
    const member = ts.isPropertyAccessExpression(to) || ts.isElementAccessExpression(to);
    return [ts.isIdentifier(to) ? to : member ? this.memberNameNode(to) : null, node.right];
  }

  // What the declaration `d` of a name or member is given: the expressions, or the function it is.
  async valuesHeld(d, met = new Set()) {
    const ts = this.ts;
    if (met.has(d)) return [];
    met.add(d);
    if (ts.isFunctionDeclaration(d) || ts.isMethodDeclaration(d)) return [d];
    const values = [this.givenAt(d)?.[1]];
    if (ts.isBindingElement(d)) {
      // The member the pattern takes, beside its default.
      const holder = d.parent.parent;
      const key = ts.isObjectBindingPattern(d.parent) && !d.dotDotDotToken ? nameText(ts, d.propertyName || d.name) : null;
      const from = key !== null && ts.isVariableDeclaration(holder) && holder.initializer ? unwrap(ts, holder.initializer) : null;
      const member = from && (await this.memberDecl(from, key));
      if (member) values.push(...(await this.valuesHeld(member, met)));
    } else if (ts.isPropertyDeclaration(d) || (ts.isBinaryExpression(d) && d.left.expression?.kind === ts.SyntaxKind.ThisKeyword)) {
      // A class field also holds what `this.f = v` in its class gives it.
      let cls = d.parent;
      while (cls && !ts.isClassLike(cls)) cls = cls.parent;
      const name = memberNameText(ts, ts.isBinaryExpression(d) ? this.memberNameNode(d.left) : d.name);
      for (const write of cls ? this.thisWrites(cls) : []) if (write.member === name) values.push(write.value);
    } else if (ts.isVariableDeclaration(d) || ts.isParameter(d)) {
      if (!ts.isIdentifier(d.name)) return [];
      if (!this.isConstDeclaration(d)) values.push(...(await this.assignmentsOf(d)).map((write) => write.value));
    }
    return values.filter(Boolean);
  }

  // The declaration of the member `key` of what `holder` holds: the property of the literal a const holds, whatever
  // type it is declared as, else what the checker gives the name `use`, else what a module exports as `key`.
  async memberDecl(holder, key, use = null) {
    const ts = this.ts;
    const literal = await this.constValue(holder);
    const own = ts.isObjectLiteralExpression(literal) ? literal.properties.findLast((p) => p.name && nameText(ts, p.name) === key) : null;
    return own || (use && (await this.declsOf(use))[0]) || (await this.exportedDecl(holder, key));
  }

  // The declaration of export `key` of the module `expr` holds, or null.
  async exportedDecl(expr, key) {
    const module = await this.moduleOf(expr, 0);
    const exported = module && (await this.listedExport(module, key));
    // `exports.send = fetch` has no alias to resolve: its export is the assignment.
    const target = exported && ((await this.resolveAlias(exported)) || exported);
    return (target && (await target.declarationNodes())[0]) || null;
  }

  // The writes made on `this` inside the class `cls`.
  thisWrites(cls) {
    const { memberWrites } = this.fileFacts(cls.getSourceFile());
    return memberWrites.filter((w) => w.object.kind === this.ts.SyntaxKind.ThisKeyword && w.at.pos >= cls.pos && w.at.end <= cls.end);
  }

  // The functions that replace the global `fetch`: what is assigned to it, by `=`, `Object.assign`, `Reflect.set` or
  // `defineProperty`, followed through names, choices, `.bind` and the calls that make or wrap a function. Writes in
  // test files are mocks.
  async fetchReplacements() {
    const ts = this.ts;
    const found = new Set();
    const met = new Set();
    const takeFunctions = async (value) => {
      const e = value && unwrap(ts, value);
      if (!e || met.has(e)) return;
      met.add(e);
      if (ts.isFunctionLike(e)) {
        // `declare function` and an abstract method have nothing to read.
        if (e.body) found.add(e);
        return;
      }
      const values = valuesOf(ts, e);
      if (values.length > 1 || values[0] !== e) {
        for (const each of values) await takeFunctions(each);
        return;
      }
      if (ts.isCallExpression(e)) {
        const via = this.functionMethodOf(unwrap(ts, e.expression));
        if (via?.method === "bind") return takeFunctions(via.target);
        for (const arg of e.arguments) await takeFunctions(arg);
        for (const returned of (await this.helperOf(e))?.returns || []) await takeFunctions(returned);
        return;
      }
      const name = ts.isIdentifier(e) ? e : ts.isPropertyAccessExpression(e) ? e.name : null;
      const d = name && (await this.declsOf(name))[0];
      if (d) for (const given of await this.valuesHeld(d)) await takeFunctions(given);
    };
    // The value a property descriptor gives, or what its getter returns.
    const takeDescribed = async (descriptor) => {
      const literal = descriptor && unwrap(ts, descriptor);
      if (!literal || !ts.isObjectLiteralExpression(literal)) return;
      for (const prop of literal.properties) {
        const key = prop.name && nameText(ts, prop.name);
        if (key === "value") await takeFunctions(ts.isShorthandPropertyAssignment(prop) ? prop.name : prop.initializer || prop);
        else if (key === "get") {
          const getter = ts.isMethodDeclaration(prop) ? prop : unwrap(ts, prop.initializer || prop.name);
          if (ts.isFunctionLike(getter) && ts.bodyOf(getter)) for (const returned of this.returnsOf(getter)) await takeFunctions(returned);
        }
      }
    };
    await this.perFile(async (src) => {
      if (src.isTest || !MENTIONS_FETCH.test(src.sf.text)) return;
      for (const write of this.fileFacts(src.sf).memberWrites) {
        if (write.member !== "fetch" || !(await this.isGlobalObject(write.object))) continue;
        const { at } = write;
        const method = ts.isCallExpression(at) ? calledMember(ts, at)?.split(".")[1] : null;
        if (method === "defineProperty") await takeDescribed(at.arguments[2]);
        else if (method === "defineProperties") {
          const all = unwrap(ts, at.arguments[1]);
          if (!ts.isObjectLiteralExpression(all)) continue;
          for (const prop of all.properties) if (prop.name && nameText(ts, prop.name) === "fetch") await takeDescribed(prop.initializer);
        } else await takeFunctions(write.value);
      }
      for (const id of ASSIGNS_FETCH.test(src.sf.text) ? this.writeTargets(src.sf).get("fetch") || [] : []) {
        const c = parentThroughTransparent(ts, id);
        const n = c && c.parent;
        if (n && ts.isBinaryExpression(n) && n.left === c.node && (await this.isUnshadowed(id))) await takeFunctions(n.right);
      }
    });
    return found;
  }

  isFetchSpec(spec) {
    const global = this.globalClients.get("fetch");
    return Boolean(global) && (spec === global || spec === this.calledFetches.get(global));
  }

  // Whether `call` is a request a replacement of `fetch` makes, itself or in a function it hands its input to.
  async isReplacementRequest(call, known) {
    if (!this.isFetchSpec(known.spec)) return false;
    if (this.replacedInput === null) this.replacedInput = await this.replacementInput();
    return isInside(call, this.replacedInput);
  }

  replacementUrl(call, known) {
    const ts = this.ts;
    const url = known.applied ? call.arguments[1] : call.arguments[known.spec.urlArg];
    return known.applied && url && ts.isArrayLiteralExpression(unwrap(ts, url)) ? unwrap(ts, url).elements[0] : url;
  }

  // What a replacement of the global `fetch` passes its caller's input to is the replaced client's own request, whose
  // URLs are read where `fetch` is called.
  async passesOnReplacedFetch(call, known) {
    return Boolean((await this.replacedPath(call, known))?.silent);
  }

  // What the request `call` of a replacement does with the URL its caller gave, as { path, silent }: `path` KEPT, FORCED
  // where it certainly puts a path before or after it, or UNPROVEN; `silent` where the scan has nothing to read of it.
  // null for any other call.
  async replacedPath(call, known) {
    const ts = this.ts;
    if (!(await this.isReplacementRequest(call, known))) return null;
    const url = this.replacementUrl(call, known);
    if (!url) return null;
    if (await this.isPassedOn(url, this.replacedInput)) return { path: KEPT, silent: true };
    // `input.startsWith("/") ? `/base${input}` : input`: the branch that only passes the input on says nothing.
    const held = new Set();
    for (const params of this.replacedInput.values()) {
      for (const param of params) if (ts.isIdentifier(param.name) && (await this.isPassedOn(param.name, this.replacedInput))) held.add(param);
    }
    this.inputAt.set(call, held);
    const ctx = this.newContext({ propFlow: true, record: false });
    const variants = (await this.evalExpr(url, new Map(), ctx, 0)).map((v) => compress(v.parts));
    // Nothing is left to read where only a query is added to the input, or where the URL is one `same_origin_only` drops.
    const unsaid = (parts) => (held.has(parts[0]?.param) && (parts.length === 1 || addsNoPath(parts[1]))) || (known.spec.sameOriginOnly && isAbsoluteUrl(parts));
    const before = (parts) => parts.slice(0, Math.max(0, parts.findIndex((part) => held.has(part.param))));
    const changed = (parts) => {
      const at = parts.findIndex((part) => held.has(part.param));
      if (at < 0) return false;
      const path = before(parts).map((part) => part.text ?? "").join("").replace(/^([a-z][a-z\d+.-]*:)?\/\/[^/?#]*/i, "");
      return !["", "/"].includes(path) || (Boolean(parts[at + 1]?.text) && !addsNoPath(parts[at + 1]));
    };
    // Of those, a host before the input leaves its path as it was; what is not read there may be a path.
    const asGiven = (parts) => unsaid(parts) && !changed(parts) && before(parts).every((part) => part.text !== undefined);
    const path = variants.every(asGiven) ? KEPT : variants.every(changed) ? FORCED : UNPROVEN;
    return { path, silent: variants.every(unsaid) };
  }

  // Where the caller's input arrives: each function that replaces the global `fetch`, with its parameters, and each
  // function that only they hand it to, with the parameters that receive it.
  async replacementInput() {
    const replacements = (this.replacements = await this.fetchReplacements());
    const input = new Map([...replacements].map((fn) => [fn, new Set(fn.parameters)]));
    const queue = [...replacements];
    for (const fn of queue) {
      await this.guardedAt(fn, async () => {
        for (const call of callsInside(this.ts, fn)) {
          const helper = await this.calledFunction(call);
          if (!helper || replacements.has(helper)) continue;
          const known = input.get(helper) || new Set();
          const added = (await this.inputParams(call, helper, input)).filter((param) => !known.has(param));
          if (added.length === 0) continue;
          input.set(helper, new Set([...known, ...added]));
          queue.push(helper);
        }
      });
    }
    // A helper that anything else uses, or gives anything else, sends requests of its own.
    for (let settled = false; !settled; ) {
      settled = true;
      for (const [fn, params] of input) {
        if (replacements.has(fn)) continue;
        const passes = async (call) => {
          if (!isInside(call, input)) return false;
          for (const [i, param] of fn.parameters.entries()) {
            if (params.has(param) && call.arguments[i] && !(await this.isPassedOn(call.arguments[i], input))) return false;
          }
          return true;
        };
        if (await this.guardedAt(fn, () => this.isOnlyCalled(fn, passes))) continue;
        input.delete(fn);
        settled = false;
      }
    }
    return input;
  }

  replacementAround(node) {
    let fn = node.parent;
    while (fn && !this.replacements.has(fn)) fn = fn.parent;
    return fn;
  }

  // What the request `call`, which a replacement of `fetch` makes with the URL its caller gave, does to the caller's
  // method: KEPT, UNPROVEN, or FORCED or DROPPED where it certainly sends another or none of the caller's. Certain is
  // only what is read to the end: anything not followed is UNPROVEN.
  async methodSent(call, known) {
    const ts = this.ts;
    const fn = this.replacementAround(call);
    // A request in a function the replacement hands its input to is not followed back to what it was given.
    if (!fn) return UNPROVEN;
    const url = this.replacementUrl(call, known);
    const list = known.applied && call.arguments[1] ? unwrap(ts, call.arguments[1]) : null;
    const array = list && ts.isArrayLiteralExpression(list);
    const init = known.applied ? (array ? list.elements[1] : undefined) : call.arguments[known.spec.initArg];
    // What stands for every argument: `...args`, `.apply(this, arguments)`, `.apply(this, [...args])`.
    const all = url && ts.isSpreadElement(url) ? url.expression : list && !array ? list : null;
    let sent;
    if (all) sent = (await this.allArgumentsOf(all)) === fn ? KEPT : UNPROVEN;
    else sent = await this.requestSent(url, init, fn);
    return this.changedSent(fn, await this.certainly(sent, call, fn), init);
  }

  // methodSent of what `fetch` and `new Request` are given: the method of `init`, else that of a `Request` given as
  // the input.
  async requestSent(input, init, fn, met = new Set()) {
    const ts = this.ts;
    const sent = init ? await this.initSent(init, fn) : DROPPED;
    if (sent !== DROPPED) return sent;
    const made = await this.constValue(input);
    if (ts.isNewExpression(made) && made.expression.getText() === "Request" && !met.has(made)) {
      met.add(made);
      const [first, second] = made.arguments || [];
      if (first && ts.isSpreadElement(first)) return (await this.allArgumentsOf(first.expression)) === fn ? KEPT : UNPROVEN;
      return first ? this.requestSent(first, second, fn, met) : UNPROVEN;
    }
    // Dropped for certain only where the input is the URL the caller gave, which holds no method.
    return (await this.isFirstArgument(made, fn)) ? DROPPED : UNPROVEN;
  }

  // Whether `expr` is the first argument the replacement `fn` was given, or the `url` of it, not assigned again.
  async isFirstArgument(expr, fn) {
    const ts = this.ts;
    let e = unwrap(ts, expr);
    if (ts.isPropertyAccessExpression(e) && e.name.text === "url") e = unwrap(ts, e.expression);
    const place = await this.argumentPlace(e);
    return place?.fn === fn && place.index === 0 && (!place.decl || (await this.assignmentsOf(place.decl)).length === 0);
  }

  // A verdict is certain for what the replacement `fn` does on every call: what is done under a test may be done only
  // for callers it changes nothing for, and a function `fn` does not call itself may never run.
  async certainly(sent, node, fn) {
    if (sent < FORCED) return sent;
    const host = this.enclosingFunction(node);
    if (!this.alwaysRuns(node, host)) return UNPROVEN;
    // Module code runs before any call.
    if (host === fn || !host) return sent;
    // Calling a generator runs none of it, and what follows an `await` of its own may run after the request.
    if (host.asteriskToken || this.awaitsBefore(host, node)) return UNPROVEN;
    for (const call of callsInside(this.ts, fn)) {
      if (this.alwaysRuns(call, fn) && (await this.calledFunction(call)) === host) return sent;
    }
    return UNPROVEN;
  }

  // Whether `node` is evaluated each time `host` runs (null: each time its file is loaded): under no test or loop, in no
  // `try` that catches, and after no statement that can pass over it.
  alwaysRuns(node, host) {
    if (this.conditionsAbove(node, host, false).length > 0) return false;
    const ts = this.ts;
    const K = ts.SyntaxKind;
    const assignsUnless = [K.BarBarEqualsToken, K.AmpersandAmpersandEqualsToken, K.QuestionQuestionEqualsToken];
    for (let at = node; at.parent && at !== host; at = at.parent) {
      const up = at.parent;
      if (ts.isIterationStatement(up, false)) return false;
      if (ts.isTryStatement(up) && at === up.tryBlock && up.catchClause) return false;
      if (ts.isBinaryExpression(up) && at === up.right && assignsUnless.includes(up.operatorToken.kind)) return false;
      // A default is evaluated only where nothing is given.
      if ((ts.isParameter(up) || ts.isBindingElement(up)) && at === up.initializer) return false;
      // `send?.(…)` and `x?.y(…)`, whose arguments are passed over with the call.
      if ((ts.isCallExpression(up) || ts.isElementAccessExpression(up)) && at !== up.expression && up.flags & ts.NodeFlags.OptionalChain) return false;
      const leaving = up.statements && this.firstLeaving(up);
      if (leaving && leaving.pos < at.pos) return false;
    }
    return true;
  }

  // The first statement of a block, a clause or a file that can pass over those after it. Kept: a block may hold tens of
  // thousands of statements.
  firstLeaving(block) {
    let found = this.firstLeavingCache.get(block);
    if (found === undefined) {
      found = block.statements.find((s) => this.canLeave(s)) || null;
      this.firstLeavingCache.set(block, found);
    }
    return found;
  }

  // Whether running `statement` may go on elsewhere than after it: a `return` or `throw` of the function's own, or a
  // `break` or `continue` of something around it.
  canLeave(statement) {
    const ts = this.ts;
    const staysIn = (jump) => {
      for (let p = jump; p !== statement.parent; p = p.parent) {
        if (jump.label) {
          if (ts.isLabeledStatement(p) && p.label.text === jump.label.text) return true;
        } else if (ts.isIterationStatement(p, false) || (ts.isBreakStatement(jump) && ts.isSwitchStatement(p))) return true;
      }
      return false;
    };
    let leaves = false;
    walkNodes(ts, statement, (n) => {
      if (leaves || ts.isFunctionLike(n) || ts.isClassLike(n)) return false;
      leaves = ts.isReturnStatement(n) || ts.isThrowStatement(n) || ((ts.isBreakStatement(n) || ts.isContinueStatement(n)) && !staysIn(n));
      return !leaves;
    });
    return leaves;
  }

  // `sent` with what the replacement `fn` does to the init beside: assigns it again, puts another in place of an
  // argument, writes its method or that of `init`, or hands all the arguments on.
  async changedSent(fn, sent, init) {
    const ts = this.ts;
    const putInit = async (value, at) => {
      const made = value ? await this.initSent(value, fn) : UNPROVEN;
      // What an init assigned again lacks may be written back to it.
      sent = Math.max(sent, made === DROPPED ? UNPROVEN : await this.certainly(made, at, fn));
    };
    // What names the init: the second parameter, or `const [url, options] = args`.
    const decl = (init && (await this.argumentPlace(init))?.decl) || this.memberWrites.positional(fn)[1];
    for (const { value, fill, at } of decl?.name && ts.isIdentifier(decl.name) ? await this.assignmentsOf(decl) : []) if (!fill) await putInit(value, at);
    const writes = [];
    const holders = [this.memberWrites.argumentAt(fn, 1), ...(init ? await this.memberWrites.holdersOf(init) : [])];
    await this.memberWrites.findWrite(holders.filter((holder) => !holder.unread), "method", { every: writes });
    for (const write of writes) {
      // A write on an object that was not read says nothing certain about these.
      if ((await this.memberWrites.holdersOf(write.object)).some((holder) => holder.unread)) continue;
      sent = Math.max(sent, await this.writeSent(write, fn));
    }
    for (const write of this.fileFacts(fn.getSourceFile()).memberWrites) {
      if (!isWithin(write.at, fn)) continue;
      // `args[1] = …`; a write of another argument may change the URL.
      if ((await this.allArgumentsOf(write.object)) === fn) {
        if (write.member === "1") await putInit(write.value, write.at);
        else sent = Math.max(sent, UNPROVEN);
      } else if (write.member === null || write.member === "method") {
        // `args[1].method = …`, `arguments[1].method = …`
        const place = await this.argumentPlace(write.object);
        if (place?.fn === fn && place.index === 1) sent = Math.max(sent, await this.writeSent(write, fn));
      }
    }
    for (const call of callsInside(ts, fn)) {
      const callee = unwrap(ts, call.expression);
      if (ts.isPropertyAccessExpression(callee) && callee.name.text === "apply") continue;
      // `force(args)`, `args.splice(1, 1, other)`: what is done with them there is not read.
      for (const each of [callee.expression, ...call.arguments]) {
        if (each && (await this.allArgumentsOf(each)) === fn) sent = Math.max(sent, UNPROVEN);
      }
    }
    return sent;
  }

  // A write that recases the method or defaults it keeps the caller's.
  async writeSent(write, fn) {
    // `(test ? init : other).method = …` may write the other.
    if (write.member !== "method" || this.ts.isConditionalExpression(await this.constValue(write.object))) return UNPROVEN;
    if (this.memberWrites.removes(write.at)) return this.certainly(DROPPED, write.at, fn);
    if (write.fill || (await this.writtenMethodKept(write)) !== undefined || (write.value && (await this.isCallersMethod(write.value)))) return KEPT;
    return write.value && (await this.methodText(write.value)) !== null ? this.certainly(FORCED, write.at, fn) : UNPROVEN;
  }

  // The function whose arguments, all of them, `expr` is: `arguments`, a rest parameter that comes first and is not
  // assigned again, or a `const` of either; else null.
  async allArgumentsOf(expr) {
    const ts = this.ts;
    let e = unwrap(ts, expr);
    if (!ts.isIdentifier(e)) return null;
    let d = (await this.declsOf(e))[0];
    if (d && ts.isVariableDeclaration(d) && this.isConstDeclaration(d) && d.initializer) {
      e = unwrap(ts, d.initializer);
      if (!ts.isIdentifier(e)) return null;
      d = (await this.declsOf(e))[0];
    }
    if (e.text === "arguments") return this.thisContainer(e);
    const all = d && ts.isParameter(d) && d.dotDotDotToken && d.parent.parameters[0] === d && (await this.assignmentsOf(d)).length === 0;
    return all ? d.parent : null;
  }

  // { fn, index, decl } where `expr` is the argument `fn` takes at `index`: a parameter, `args[1]`, or a name that
  // `const [a, b] = args` binds, `decl` being what declares it; else null.
  async argumentPlace(expr) {
    const ts = this.ts;
    const e = unwrap(ts, expr);
    if (ts.isElementAccessExpression(e)) {
      const at = unwrap(ts, e.argumentExpression);
      const fn = ts.isNumericLiteral(at) ? await this.allArgumentsOf(e.expression) : null;
      return fn && { fn, index: Number(at.text), decl: null };
    }
    const d = ts.isIdentifier(e) ? (await this.declsOf(e))[0] : null;
    if (!d || d.dotDotDotToken || !d.name || !ts.isIdentifier(d.name)) return null;
    if (ts.isParameter(d)) return { fn: d.parent, index: this.memberWrites.positional(d.parent).indexOf(d), decl: d };
    if (!ts.isBindingElement(d) || !ts.isArrayBindingPattern(d.parent)) return null;
    const holder = d.parent.parent;
    const fn = ts.isVariableDeclaration(holder) && holder.initializer ? await this.allArgumentsOf(holder.initializer) : null;
    return fn && { fn, index: d.parent.elements.indexOf(d), decl: d };
  }

  // methodSent of the init `expr` in the replacement `fn`.
  async initSent(expr, fn, met = new Set()) {
    const ts = this.ts;
    let e = unwrap(ts, expr);
    // `init || {}`, `init ?? {}`
    e = unwrap(ts, this.leftOfOrEmpty(e) || e);
    if (ts.isObjectLiteralExpression(e)) return this.literalSent(e, fn, met);
    // `orig(input, null)`, `orig(input, undefined)`
    if (this.givesNothing(e)) return DROPPED;
    const place = await this.argumentPlace(e);
    if (place?.fn === fn && place.index === 1) return KEPT;
    const d = ts.isIdentifier(e) ? (await this.declsOf(e))[0] : null;
    if (d && ts.isVariableDeclaration(d) && this.isConstDeclaration(d) && ts.isIdentifier(d.name) && d.initializer && !met.has(d)) {
      met.add(d);
      const made = await this.initSent(d.initializer, fn, met);
      // `const options = {}; Object.assign(options, init)` fills it after it is made.
      return made !== KEPT && (await this.valueUses(d)).length > 1 ? UNPROVEN : made;
    }
    return UNPROVEN;
  }

  // methodSent of an object literal given as the init. A `method` that is not made from the caller's is what is sent
  // after a spread of the caller's init, and before one unless it is `GET`. DROPPED only where every property is read
  // and none can name a method.
  async literalSent(literal, fn, met) {
    const ts = this.ts;
    let sent = KEPT;
    let callers = false;
    for (const p of literal.properties) {
      if (ts.isSpreadAssignment(p)) {
        if (await this.readsArguments(p.expression)) {
          callers = true;
          sent = Math.max(sent, await this.initSent(p.expression, fn, met));
          // What another spread may set is over what was set before it.
        } else if (await this.spreadMayDefine(p.expression, "method", new Map(), 0)) sent = UNPROVEN;
        continue;
      }
      const name = nameText(ts, p.name);
      if (name !== "method") {
        if (name === null || name === "__proto__") sent = Math.max(sent, UNPROVEN);
        continue;
      }
      const value = ts.isShorthandPropertyAssignment(p) ? p.name : p.initializer;
      if (value && (await this.readsArguments(value))) {
        callers = true;
        if (!(await this.isCallersMethod(value))) sent = Math.max(sent, UNPROVEN);
      } else {
        const method = value ? await this.methodText(value) : null;
        if (method === null) sent = Math.max(sent, UNPROVEN);
        else if (callers || method !== "GET") sent = Math.max(sent, FORCED);
      }
    }
    return callers || sent !== KEPT ? sent : DROPPED;
  }

  // Whether `value`, given as the method, is the caller's own, recased or with a default: not another thing made of what
  // the caller gave, as `init.body ? "POST" : "GET"` is.
  async isCallersMethod(value) {
    const ts = this.ts;
    const seen = new Set();
    // keptMethod's `given`: null where `e` is the caller's method.
    const given = async (e) => {
      if (ts.isPropertyAccessExpression(e) || ts.isElementAccessExpression(e)) {
        return this.calleeName(e)?.text === "method" && (await this.readsArguments(e.expression)) ? null : undefined;
      }
      if (ts.isBinaryExpression(e) && e.operatorToken.kind === ts.SyntaxKind.AmpersandAmpersandToken) {
        return (await this.readsArguments(e.left)) ? this.keptMethod(e.right, given) : undefined;
      }
      if (ts.isCallExpression(e) && ts.isIdentifier(e.expression) && e.expression.text === "String" && e.arguments.length === 1) {
        return this.keptMethod(e.arguments[0], given);
      }
      // `${init?.method ?? "GET"}`
      if (ts.isTemplateExpression(e) && !e.head.text && e.templateSpans.length === 1 && !e.templateSpans[0].literal.text) {
        return this.keptMethod(e.templateSpans[0].expression, given);
      }
      if (!ts.isIdentifier(e)) return undefined;
      const d = (await this.declsOf(e))[0];
      // `const { method } = init`, `(input, { method = "GET" } = {})`
      if (d && ts.isBindingElement(d)) return nameText(ts, d.propertyName || d.name) === "method" && (await this.readsArguments(e)) ? null : undefined;
      if (!d || !ts.isVariableDeclaration(d) || this.isConstDeclaration(d) || !ts.isIdentifier(d.name)) return undefined;
      // `verb = verb.toUpperCase()`
      if (seen.has(d)) return null;
      seen.add(d);
      // A `let` holds the caller's where all that is put in it is.
      const writes = await this.assignmentsOf(d);
      if (!d.initializer && writes.length === 0) return undefined;
      if (d.initializer && (await this.keptMethod(d.initializer, given)) === undefined) return undefined;
      for (const write of writes) {
        if (write.value) {
          if ((await this.keptMethod(write.value, given)) === undefined) return undefined;
        } else if (!write.pattern || this.patternKey(write.at) !== "method" || !(await this.readsArguments(write.pattern))) return undefined;
      }
      return null;
    };
    return (await this.keptMethod(value, given)) !== undefined;
  }

  // The member a destructuring assignment takes the name `id` from, as `method` in `({ method: verb = "GET" } = init)`.
  patternKey(id) {
    const ts = this.ts;
    const target = ts.isBinaryExpression(id.parent) && id.parent.left === id ? id.parent : id;
    const property = target.parent;
    return ts.isShorthandPropertyAssignment(property) || ts.isPropertyAssignment(property) ? nameText(ts, property.name) : null;
  }

  // Whether `expr` reads what a replacement was given, other than the URL; with `url`, whether it reads what a
  // replacement, or a function it hands its input to, was given, the URL included.
  async readsArguments(expr, url = false) {
    const ts = this.ts;
    if (!expr) return false;
    let found = false;
    walkNodes(ts, expr, (n) => {
      found ||= ts.isIdentifier(n) && n.text === "arguments";
      return !found;
    });
    for (const param of found ? [] : await this.mentionedParams(expr, null, new Set(), new Set(), true)) {
      const isUrl = this.replacements.has(param.parent) && param.parent.parameters[0] === param && !param.dotDotDotToken;
      // A URL parameter that is assigned again may hold a `Request` made with the init.
      found ||= url ? this.replacedInput.has(param.parent) : !isUrl || (await this.assignmentsOf(param)).length > 0;
    }
    return found;
  }

  // Whether the request `call` of a replacement is made for its caller: of what it was given, or of a URL that is not
  // read. One of a URL of its own is a call of that URL.
  async isCallersRequest(call, known) {
    const url = this.replacementUrl(call, known);
    if (!url || this.ts.isSpreadElement(url) || (await this.readsArguments(url, true))) return true;
    const ctx = this.newContext({ propFlow: false, record: false });
    const variants = await this.evalExpr(url, new Map(), ctx, 0);
    return !variants.map((v) => compress(v.parts)).every((parts) => startsWithPath(parts) || isAbsoluteUrl(parts));
  }

  // Whether a replacement of `fetch` around `call` is also called by its own name, so it is a client of those calls.
  async replacementIsCalled(call) {
    const ts = this.ts;
    for (let p = call.parent; p; p = p.parent) {
      const named = this.replacements.has(p) ? this.topLevelFunction(p) : null;
      // `exports["name"] = …` declares no name to look for.
      for (const use of named?.decl.name ? await this.valueUses(named.decl) : []) {
        const { node, parent } = parentThroughTransparent(ts, use);
        if (ts.isCallExpression(parent) && parent.expression === node) return true;
      }
    }
    return false;
  }

  // The function of the program that `call` calls, by name or written there; else null.
  async calledFunction(call) {
    const ts = this.ts;
    const callee = unwrap(ts, call.expression);
    if (ts.isArrowFunction(callee) || ts.isFunctionExpression(callee)) return callee;
    const name = this.calleeName(callee);
    const fn = name && this.functionOfDecl((await this.declsOf(name))[0]);
    return fn && ts.bodyOf(fn) && !fn.getSourceFile().isDeclarationFile ? fn : null;
  }

  // The parameters of `fn` that `call` gives the input to.
  async inputParams(call, fn, input) {
    const given = [];
    for (const [i, arg] of call.arguments.entries()) {
      if (!(await this.isPassedOn(arg, input))) continue;
      if (this.ts.isSpreadElement(arg)) given.push(...fn.parameters.slice(i));
      else if (fn.parameters[i]) given.push(fn.parameters[i]);
    }
    return given;
  }

  // Whether `expr` is the caller's input, passed on: a parameter that receives it, a part or a copy of one, one made a
  // string, a `Request` or a `URL`, a variable that holds nothing else, or what a function makes of it in these ways. A
  // prefix or a rewrite is another value.
  async isPassedOn(expr, input, walk = { met: new Set(), returned: new Map() }) {
    const ts = this.ts;
    const K = ts.SyntaxKind;
    let e = unwrap(ts, expr);
    while (ts.isAwaitExpression(e) || ts.isSpreadElement(e)) e = unwrap(ts, e.expression);
    const passed = (x) => this.isPassedOn(x, input, walk);
    if (ts.isPropertyAccessExpression(e) || ts.isElementAccessExpression(e)) return passed(e.expression);
    if (ts.isConditionalExpression(e)) return (await passed(e.whenTrue)) && (await passed(e.whenFalse));
    if (ts.isBinaryExpression(e)) {
      const op = e.operatorToken.kind;
      if (op === K.AmpersandAmpersandToken) return passed(e.right);
      return (op === K.BarBarToken || op === K.QuestionQuestionToken) && (await passed(e.left)) && (await passed(e.right));
    }
    if (ts.isTemplateExpression(e)) {
      return e.head.text === "" && e.templateSpans.length === 1 && e.templateSpans[0].literal.text === "" && (await passed(e.templateSpans[0].expression));
    }
    if (ts.isNewExpression(e) || ts.isCallExpression(e)) {
      const callee = unwrap(ts, e.expression);
      if (ts.isPropertyAccessExpression(callee) && ["toString", "clone"].includes(callee.name.text)) return passed(callee.expression);
      const converts = ts.isIdentifier(callee) && (ts.isNewExpression(e) ? ["Request", "URL"] : ["String"]).includes(callee.text);
      if (converts) return e.arguments?.length ? passed(e.arguments[0]) : false;
      return ts.isCallExpression(e) ? this.returnsInput(e, input, walk) : false;
    }
    if (!ts.isIdentifier(e)) return false;
    if (e.text === "arguments" && input.has(this.thisContainer(e))) return true;
    const d = (await this.declsOf(e))[0];
    if (!d) return false;
    if (walk.met.has(d)) return true;
    walk.met.add(d);
    // The parameter or variable a binding takes its part of.
    let root = d;
    while (ts.isBindingElement(root)) root = root.parent.parent;
    const given = ts.isParameter(root);
    if (given ? !input.get(root.parent)?.has(root) : !ts.isVariableDeclaration(root) || !isInside(root, input)) return false;
    if (!ts.isIdentifier(d.name)) return given;
    // A `URL` given another path is another value.
    if ((await this.writeOf(e, "pathname")) || (await this.writeOf(e, "href"))) return false;
    // All it is assigned is the input too. An empty string, `null` or `undefined` it starts with is not a URL.
    const values = [given ? undefined : root.initializer, ...(await this.assignmentsOf(d)).map((write) => write.value || write.pattern)];
    const held = values.filter((value) => value !== undefined && !(value && this.givesNothing(value)));
    for (const value of held) if (!value || !(await passed(value))) return false;
    return given || held.length > 0;
  }

  // Whether a function `call` gives the input to returns nothing else, as `urlOf(input)` does.
  async returnsInput(call, input, walk) {
    const fn = await this.calledFunction(call);
    if (!fn || walk.met.has(fn)) return false;
    const given = await this.inputParams(call, fn, input);
    if (given.length === 0) return false;
    const inner = new Map(input).set(fn, new Set([...(input.get(fn) || []), ...given]));
    // Each function is read once for the parameters it is given: a chain of helpers that each call the next one twice
    // would double the work at every step.
    const key = fn.parameters.map((param) => Number(inner.get(fn).has(param))).join("");
    if (!walk.returned.has(fn)) walk.returned.set(fn, new Map());
    const answers = walk.returned.get(fn);
    if (answers.has(key)) return answers.get(key);
    const returns = this.returnsOf(fn).filter((r) => !this.givesNothing(r));
    walk.met.add(fn);
    let all = returns.length > 0;
    for (const r of returns) all &&= await this.isPassedOn(r, inner, walk);
    walk.met.delete(fn);
    answers.set(key, all);
    return all;
  }

  // A call of what may be `fetch` or something else: no row, and said unless no request of it could be one.
  async unsureFetch(call, spec, args, src) {
    const ts = this.ts;
    const url = args ? args[spec.urlArg] : call.arguments[1];
    if (!url) return;
    if (spec.sameOriginOnly && !ts.isSpreadElement(url)) {
      const ctx = this.newContext({ propFlow: false, record: false });
      const variants = await this.evalExpr(url, new Map(), ctx, 0);
      if (variants.every((v) => isAbsoluteUrl(compress(v.parts)))) return;
    }
    this.addUnresolved(src, call, spec.label, "fetch_uncertain");
  }

  // What may hold `fetch`, by syntax alone, so only a call of it is asked about: what a declaration takes from what
  // holds it, and what that is renamed to. An end of a link is the identifier of a variable, kept by the scope that
  // declares it (nameKey), or the text of a member, whose object is not known without the checker. Empty where `fetch`
  // is not followed.
  async heldFetchNames() {
    const held = new Map();
    if (!this.followsFetch()) return held;
    this.renameEdges ??= await this.collectRenameEdges();
    for (const { wrapper, ends } of this.renameEdges) if (!wrapper) this.addTaker(...ends);
    const keyOf = (end) => (typeof end === "string" ? end : this.nameKey(end));
    // A variable's scope is looked for only once its name is reached: most names never are.
    const byName = new Map(); // name -> key -> the ends that take from it
    const takersOf = (name, key) => {
      let keys = byName.get(name);
      if (!keys) {
        byName.set(name, (keys = new Map()));
        for (const [from, to] of this.takers.get(name) || []) {
          const taken = keyOf(from);
          if (!keys.has(taken)) keys.set(taken, []);
          keys.get(taken).push(to);
        }
      }
      return keys.get(key) || [];
    };
    const queue = [];
    const hold = (name, key) => {
      if (!held.has(name)) held.set(name, new Set());
      if (held.get(name).has(key)) return;
      held.get(name).add(key);
      queue.push([name, key]);
    };
    hold("fetch", "fetch");
    // The queue being walked also gives what is added to it.
    for (const [name, key] of queue) for (const to of takersOf(name, key)) hold(to.text ?? to, keyOf(to));
    return held;
  }

  addTaker(from, to) {
    const name = from.text ?? from;
    if (!this.takers.has(name)) this.takers.set(name, []);
    this.takers.get(name).push([from, to]);
  }

  // [to, from] ends (heldFetchNames) where `node` lets `to` hold what `from` holds other than by a rename: one pair for
  // each name or member fetchIn would read it from.
  heldAs(node, sf) {
    const ts = this.ts;
    const K = ts.SyntaxKind;
    // `import send = N.send`
    if (ts.isImportEqualsDeclaration(node) && !ts.isExternalModuleReference(node.moduleReference)) {
      const { right } = node.moduleReference;
      return [[node.name, right ? right.text : node.moduleReference]];
    }
    const pairs = [];
    // `constructor(private f) {}` declares the member `f`, which holds what the parameter is given.
    if (ts.isParameter(node) && ts.isIdentifier(node.name) && isParameterProperty(ts, node)) pairs.push([node.name.text, node.name]);
    // Of `{ default: d } = x` the rename edge takes only a module's default.
    if (ts.isBindingElement(node) && ts.isIdentifier(node.name) && node.propertyName?.text === "default") pairs.push([node.name, "default"]);
    const written = this.givenAt(node);
    if (!written?.[1]) return pairs;
    const [name, value] = written;
    let to;
    if (ts.isExportAssignment(node)) {
      // `export = f` is also what `require` of the module gives.
      to = [this.defaultKey(sf.fileName), ...(node.isExportEquals ? [this.wholeKey(sf.fileName)] : [])];
    } else {
      const variable = name && ts.isIdentifier(name) && !(ts.isPropertyAssignment(node) || ts.isPropertyDeclaration(node) || ts.isShorthandPropertyAssignment(node) || this.isMemberAccess(name));
      const end = variable ? name : name && memberNameText(ts, name);
      to = variable || typeof end === "string" ? [end] : [];
    }
    if (to.length === 0) return pairs;
    // Walked with a stack: a generated `a || b || …` nests as deep as it is long, and this runs while the renames are collected.
    const left = [value];
    while (left.length > 0) {
      // Of `a = b`, `a, b` and `a && b` fetchIn reads only `b`.
      const e = assignedValue(ts, left.pop());
      let from = null;
      if (ts.isIdentifier(e)) from = e;
      else if (ts.isPropertyAccessExpression(e)) from = e.name.text;
      // Of an element access fetchIn follows only a key that is written.
      else if (ts.isElementAccessExpression(e)) from = this.memberNameNode(e)?.text ?? null;
      else if (ts.isConditionalExpression(e)) left.push(e.whenTrue, e.whenFalse);
      else if (ts.isBinaryExpression(e)) {
        const op = e.operatorToken.kind;
        if (op === K.BarBarToken || op === K.QuestionQuestionToken) left.push(e.left, e.right);
        else if (op === K.CommaToken || op === K.AmpersandAmpersandToken) left.push(e.right);
      } else if (ts.isCallExpression(e)) {
        // Of a call fetchIn follows only `.bind`.
        const via = this.functionMethodOf(unwrap(ts, e.expression));
        if (via?.method === "bind") left.push(via.target);
      }
      if (from !== null) for (const each of to) pairs.push([each, from]);
    }
    return pairs;
  }

  // Whether a call of an instance, or of its `request`, is `(url, config)`, as `ky` and `axios` also take it, and not
  // one object that carries the URL. A lone argument is the URL where it is text, or the URL an enclosing client is given.
  async takesUrlFirst(call, spec) {
    const [first, second] = call.arguments;
    if (!first || this.ts.isSpreadElement(first) || !(await this.isPackageInstance(spec)) || (await this.objectLiteralOf(first, new Map(), 0))) return false;
    if (second || spec.package === "ky") return true;
    const given = new Set();
    for (let p = call.parent; p; p = p.parent) {
      const owner = this.clientByDecl.get(p);
      if (owner?.kind === "call" || owner?.kind === "method") for (const param of this.urlParams(p, owner)) given.add(param);
    }
    const ctx = this.newContext({ propFlow: false, record: false });
    return (await this.evalExpr(first, new Map(), ctx, 0)).every((v) => {
      const [head] = compress(v.parts);
      return head?.text !== undefined || given.has(head?.param);
    });
  }

  // Whether the `instance` client `spec` is what `axios` or `ky` gives: the package's own, or one `create` or `extend`
  // makes of it. An instance the program writes reads its arguments its own way.
  async isPackageInstance(spec) {
    if (spec.package !== null) return URL_FIRST_PACKAGES.has(spec.package);
    const decls = [...this.clientByDecl].filter(([, each]) => each === spec).map(([decl]) => decl);
    for (const decl of decls) if (!URL_FIRST_PACKAGES.has((await this.instanceOrigin(this.instanceValue(decl)))?.from)) return false;
    return decls.length > 0;
  }

  // What the declaration of an exported instance is given, where it cannot be given another.
  instanceValue(decl) {
    const ts = this.ts;
    if (ts.isVariableDeclaration(decl)) return this.isConstDeclaration(decl) ? decl.initializer : null;
    // `exports.api = …`, which the checker declares by its left side.
    if (ts.isPropertyAccessExpression(decl)) return ts.isBinaryExpression(decl.parent) && decl.parent.left === decl ? decl.parent.right : null;
    return this.givenAt(decl)?.[1] ?? null;
  }

  // What made the instance `expr` holds: { from, made }, the package and the `create` and `extend` calls on its
  // default export, the first one first; null where no package did. Followed through the names that import or require
  // it and the consts and exports that hold it.
  // `held`: also through what may hold it when the request runs, a `let`, a class member or a function's return.
  async instanceOrigin(expr, met = new Set(), held = false) {
    const ts = this.ts;
    const e = expr && unwrap(ts, expr);
    if (!e || met.has(e)) return null;
    met.add(e);
    if (ts.isCallExpression(e)) {
      const loaded = this.requiredModule(e);
      if (loaded !== null) return { from: loaded, made: [] };
      const callee = unwrap(ts, e.expression);
      if (!ts.isPropertyAccessExpression(callee) || !["create", "extend"].includes(callee.name.text)) {
        const helper = held ? await this.helperOf(e) : null;
        return helper ? this.anyOrigin(helper.returns, met) : null;
      }
      const origin = await this.instanceOrigin(callee.expression, met, held);
      return origin && { from: origin.from, made: [...origin.made, e] };
    }
    const imported = this.importedNamespace(e);
    if (imported !== null) return URL_FIRST_PACKAGES.has(imported) ? { from: imported, made: [] } : null;
    // `require("m").default`, and the `default` of a namespace
    if (ts.isPropertyAccessExpression(e) && e.name.text === "default") {
      const origin = await this.instanceOrigin(e.expression, met, held);
      return origin?.made.length === 0 ? origin : null;
    }
    if (held && ts.isPropertyAccessExpression(e)) {
      const member = (await this.declsOf(e.name))[0];
      if (!member || !ts.isPropertyDeclaration(member)) return null;
      return this.anyOrigin([member.initializer, ...(await this.assignmentsOf(member)).map((write) => write.value)], met);
    }
    if (!ts.isIdentifier(e)) return null;
    const own = await this.rawDeclOf(e);
    const taken = own && this.packageTaken(own);
    if (taken && URL_FIRST_PACKAGES.has(taken.from)) return ["default", "*"].includes(taken.exported) ? { from: taken.from, made: [] } : null;
    const decl = (await this.declsOf(e))[0];
    if (!decl) return null;
    if (held && ts.isVariableDeclaration(decl) && !this.isConstDeclaration(decl)) {
      return this.anyOrigin([decl.initializer, ...(await this.assignmentsOf(decl)).map((write) => write.value)], met);
    }
    return this.instanceOrigin(this.instanceValue(decl), met, held);
  }

  // instanceOrigin of the first of `values` that a package made.
  async anyOrigin(values, met) {
    for (const value of values) {
      const origin = value && (await this.instanceOrigin(value, met, true));
      if (origin) return origin;
    }
    return null;
  }

  // An instance as a `call` client reads it, for that form; its rows stay an instance's.
  urlFirst(spec) {
    let found = this.urlFirstSpecs.get(spec);
    if (!found) this.urlFirstSpecs.set(spec, (found = { ...spec, kind: "call", rowKind: spec.kind, of: spec, urlArg: 0, initArg: 1 }));
    return found;
  }

  // The request a call written in a client makes, as knownClientCall answers: the built-in `fetch`, however the
  // client reaches it, is one whether or not a config names it, so what a client does with its init does not depend on
  // that. `call` is the node whose arguments the request takes. Only a client is read with this: elsewhere an
  // unconfigured `fetch` is no client.
  async requestIn(call, reading = { on: new Set(), now: null, circles: 0, seen: new Map() }) {
    const ts = this.ts;
    let known = await this.knownClientCall(call);
    const global = this.globalClients.get("fetch") || BUILTIN_FETCH;
    // What a client gives `fetch.apply` is not followed.
    if (known?.applied) return null;
    if (!known) {
      const callee = unwrap(ts, call.expression);
      if (await this.fetchIn(callee)) known = { spec: global, verb: null, nameNode: null };
      // `fetch.call(thisArg, url, init)`
      else if (ts.isPropertyAccessExpression(callee) && callee.name.text === "call" && (await this.fetchIn(callee.expression))) {
        known = { spec: this.calledFetch(global), verb: null, nameNode: null };
      } else return this.passedRequest(call, reading);
    }
    // `fetch(new Request(url, init))` requests with what the `Request` is made of.
    const [first, second] = call.arguments;
    const made = known.spec === global && !second && first && (await this.constValue(first));
    const request = made && this.isMadeRequest(made) && (await this.isUnshadowed(made.expression));
    return { ...known, call: request ? made : call };
  }

  // requestIn of a call to a helper that sends `fetch(url, init)` with its own parameters as they are, standing where
  // `fetch` takes them: the call is then that request. `reading`, of one question: the helpers being read `on` the way
  // here and the one read `now`, how many `circles` it has met, and what each helper `seen` answered.
  async passedRequest(call, reading) {
    const helper = await this.helperOf(call);
    const known = helper && (await this.helperRequest(helper, reading));
    return known && { ...known, call };
  }

  // The request a helper passes on, or null: that of the call it returns, or else of the only request in it, where the
  // helper itself makes that whatever it is given. A helper is read once in a question, since helpers that call one
  // another can be reached in every order. Many may pass on to one another, so answers are kept, none depending on
  // what was asked before: one read through no circle holds anywhere (helperRequests) and is taken until the question
  // meets a circle, and any other only answers a question that starts at its helper (circleRequests).
  async helperRequest({ fn, returns }, reading) {
    if (reading.on.has(fn)) {
      // A call of itself says the same however the helper was reached; one back to a helper further up does not.
      if (fn !== reading.now) reading.circles += 1;
      return null;
    }
    if (reading.circles === 0 && this.helperRequests.has(fn)) return this.helperRequests.get(fn);
    if (reading.on.size === 0 && this.circleRequests.has(fn)) return this.circleRequests.get(fn);
    if (reading.seen.has(fn)) {
      reading.circles += 1;
      return reading.seen.get(fn);
    }
    const { circles, now } = reading;
    reading.on.add(fn);
    reading.now = fn;
    const returned = returns.length === 1 ? this.unawaited(returns[0]) : null;
    const known = (returned && (await this.passedOn(returned, fn, reading))) || (await this.onlyPassedOn(fn, reading));
    reading.on.delete(fn);
    reading.now = now;
    reading.seen.set(fn, known);
    if (reading.circles === circles) this.helperRequests.set(fn, known);
    else if (reading.on.size === 0) this.circleRequests.set(fn, known);
    return known;
  }

  // requestIn of `inner`, when that is the built-in `fetch` with parameters of `fn` standing where `fetch` takes them.
  async passedOn(inner, fn, reading) {
    const ts = this.ts;
    const named = (at) => {
      const arg = inner.arguments[at];
      const param = fn.parameters[at];
      return Boolean(arg && param && ts.isIdentifier(arg) && ts.isIdentifier(param.name) && param.name.text === arg.text);
    };
    if (ts.isCallExpression(inner) && (await this.forwardsRest(inner, fn))) {
      const all = await this.requestIn(inner, reading);
      return all?.spec.kind === "global" ? all : null;
    }
    // As written, before anything is asked of the compiler: the URL and the init, one later through `fetch.call`.
    if (!ts.isCallExpression(inner) || !named(1) || !(named(0) || named(2))) return null;
    const known = await this.requestIn(inner, reading);
    if (known?.spec.kind !== "global" || known.call !== inner) return null;
    for (const at of [known.spec.urlArg, known.spec.initArg]) {
      if (at === null || !named(at)) return null;
      const d = (await this.declsOf(inner.arguments[at]))[0];
      if (d !== fn.parameters[at] || (await this.assignmentsOf(d)).length > 0) return null;
    }
    // The helper's own default takes the place of one further in: what it passes on is then never missing.
    const initDefault = fn.parameters[known.spec.initArg].initializer;
    return initDefault ? { ...known, initDefault } : known;
  }

  // Whether `inner` is given all that `fn` is, as in `(...args) => fetch(...args)`.
  async forwardsRest(inner, fn) {
    const ts = this.ts;
    const [rest, second] = fn.parameters;
    const [given, more] = inner.arguments;
    if (!rest?.dotDotDotToken || second || !given || more || !ts.isSpreadElement(given) || !ts.isIdentifier(given.expression)) return false;
    return (await this.declsOf(given.expression))[0] === rest && (await this.assignmentsOf(rest)).length === 0;
  }

  async onlyPassedOn(fn, reading) {
    const ts = this.ts;
    const calls = [];
    walkNodes(ts, ts.bodyOf(fn), (n) => {
      if (ts.isCallExpression(n)) calls.push(n);
      return true;
    });
    for (const inner of calls) {
      // A guard that leaves before it says when the helper runs, not what it sends.
      if (this.enclosingFunction(inner) !== fn || this.conditionsAbove(inner, fn, false).length > 0) continue;
      const known = await this.passedOn(inner, fn, reading);
      if (!known) continue;
      for (const other of calls) if (other !== inner && (await this.requestIn(other, reading))) return null;
      return known;
    }
    return null;
  }

  // What the client `spec` of the init `k` requests through `call`, a call of a function of the program that takes
  // the client's URL and requests it: { known } where that function is read as a client of its own, or passes on a
  // `Request` it is given; { sends } where it always sends one method; { unread } where what it sends cannot be told;
  // else null.
  async helperClientRequest(call, k, spec, takes) {
    const url = spec.kind === "call" || spec.kind === "method" ? k.parent.parameters[spec.urlArg] : k;
    if (!url) return null;
    if (await this.isXhrSend(call, url, spec.basePath)) return { unread: true };
    const helper = await this.helperOf(call);
    if (!helper) return null;
    for (const [at, arg] of call.arguments.entries()) {
      if (!(takes ? await takes(arg) : await this.carriesUrl(arg, new Map(), url, spec.basePath))) continue;
      const shape = await this.helperShape(helper.fn, at, spec.basePath, new Map());
      if (!shape) continue;
      if (shape.unread) return { unread: true };
      // All arguments handed on to `fetch` make the call of the helper that request.
      if (shape.forwards) return shape.inits.size || shape.methods.size ? { unread: true } : { known: { spec: BUILTIN_FETCH, verb: null, nameNode: null, call } };
      const made = await this.constValue(arg);
      if (this.isMadeRequest(made)) {
        const asGiven = shape.inits.size === 0 && shape.methods.size === 1 && shape.methods.has("GET");
        return asGiven && (await this.isUnshadowed(made.expression)) ? { known: { spec: BUILTIN_FETCH, verb: null, nameNode: null, call: made } } : { unread: true };
      }
      if (shape.inits.size === 0) return shape.methods.size === 1 ? { sends: [...shape.methods][0] } : { unread: true };
      // Of several parameters an init is made of, the one the client hands its own init to.
      let initAt = null;
      for (const each of shape.inits) {
        const given = call.arguments[each];
        const own = Boolean(given) && (await this.mentionedParams(given, new Set([k]), new Set(), new Set(), true)).size > 0;
        if (initAt === null || initAt === at || (own && each !== at)) initAt = each;
      }
      // One parameter that holds both the URL and the init is not followed into its members.
      if (initAt === at) return { unread: true };
      return { known: { spec: this.helperClient(helper.fn, at, initAt, spec), verb: null, nameNode: null, call } };
    }
    return null;
  }

  helperClient(fn, urlArg, initArg, { label, basePath }) {
    let specs = this.helperClients.get(fn);
    if (!specs) this.helperClients.set(fn, (specs = new Map()));
    const key = JSON.stringify([urlArg, initArg, basePath]);
    if (!specs.has(key)) specs.set(key, { kind: "call", label, urlArg, initArg, basePath, defaultMethod: "GET", helper: fn });
    return specs.get(key);
  }

  isMadeRequest(expr) {
    const ts = this.ts;
    return ts.isNewExpression(expr) && ts.isIdentifier(expr.expression) && expr.expression.text === "Request" && Boolean(expr.arguments?.length);
  }

  // A request of axios or ky where no config names them.
  async packageRequest(call) {
    const ts = this.ts;
    let root = unwrap(ts, call.expression);
    let member = null;
    if (ts.isPropertyAccessExpression(root)) {
      member = root.name.text;
      root = unwrap(ts, root.expression);
    }
    if (member !== null && member !== INSTANCE_REQUEST && !INSTANCE_VERBS.has(member)) return null;
    const origin = await this.instanceOrigin(root, new Set(), true);
    if (!origin || !URL_FIRST_PACKAGES.has(origin.from)) return null;
    // An instance made with a method of its own may send that.
    for (const made of origin.made) if (made.arguments[0] && (await this.literalMethod(made.arguments[0], "method"))) return null;
    let spec = this.packageRequests.get(origin.from);
    if (!spec) this.packageRequests.set(origin.from, (spec = { kind: "instance", label: origin.from, package: origin.from, export: "default", basePath: "", defaultMethod: "GET" }));
    const verb = member ?? INSTANCE_REQUEST;
    if (verb === INSTANCE_REQUEST && (await this.takesUrlFirst(call, spec))) return { spec: this.urlFirst(spec), verb: null, nameNode: null, call };
    return { spec, verb, nameNode: null, call };
  }

  // How `fn` requests the URL it takes as parameter `at`, after `basePath` at most, itself or through what it hands
  // that to: { inits, the parameters its requests copy into an init or read a member of; methods, those the other
  // requests send; unread, one of them cannot be told; forwards, `...args` go to `fetch` whole }. Null where it
  // requests nothing with it but a preflight.
  // `read`: what each parameter of this question's helpers answered, null while it is being read.
  async helperShape(fn, at, basePath, read) {
    const ts = this.ts;
    const url = fn.parameters[at];
    if (!url) return null;
    if (read.has(url)) return read.get(url);
    read.set(url, null);
    const shape = { inits: new Set(), methods: new Set(), unread: false, forwards: false };
    const sendsInit = async (init, call) => {
      const absent = !init || isUndefinedValue(ts, unwrap(ts, init));
      const literal = !absent && unwrap(ts, init);
      const named = literal && (await this.literalMethod(literal, "method"));
      if (PROBE_METHODS.has(named?.value?.toUpperCase()) && !(await this.isReturned(call))) return;
      let copies = false;
      if (!absent) {
        for (const [index, param] of fn.parameters.entries()) {
          // A parameter the init is only built from, such as `{ method }`, is no init of the caller's.
          if (!(await this.initCopy(init, param, "method")) && !(await this.readsMember(init, param))) continue;
          shape.inits.add(index);
          copies = true;
        }
      }
      if (copies) return;
      const written = literal && ts.isObjectLiteralExpression(literal) && !literal.properties.some((p) => ts.isSpreadAssignment(p));
      if (absent || (written && !named)) shape.methods.add("GET");
      else if (written && named.value !== null) shape.methods.add(named.value.toUpperCase());
      else shape.unread = true;
    };
    for (const call of this.fileFacts(fn.getSourceFile()).calls) {
      if (call.pos < fn.pos || call.end > fn.end) continue;
      let known = await this.requestIn(call);
      if (!known || known.spec === UNRESOLVED) known = await this.packageRequest(call);
      // Of `...args`, only all of them handed on say which is the URL and which the init.
      if (url.dotDotDotToken) {
        await this.restShape(call, known, fn, url, basePath, read, shape);
        continue;
      }
      if (known) {
        const sent = await this.requestUrl(known.call, known.spec, known.verb);
        if (!sent) continue;
        const verb = known.verb && known.verb !== INSTANCE_REQUEST && INSTANCE_VERBS.get(known.verb);
        const init = verb ? undefined : this.initArgument(known.call, known.spec, known.verb);
        // A request with a parameter's init counts under whatever the helper has made of the URL.
        const ofInit = async () => !(await this.requestsFixedUrl(known.call, known.spec, known.verb)) && (await this.copiesParameter(init, fn));
        if (!(await this.carriesUrl(sent.expr, sent.env, url, basePath)) && !(await ofInit())) continue;
        if (!verb) await sendsInit(init, call);
        else if (!PROBE_METHODS.has(verb) || (await this.isReturned(call))) shape.methods.add(verb);
        continue;
      }
      if (await this.isXhrSend(call, url, basePath)) {
        shape.unread = true;
        continue;
      }
      const inner = await this.helperOf(call);
      if (!inner) continue;
      for (const [index, arg] of call.arguments.entries()) {
        if (!(await this.carriesUrl(arg, new Map(), url, basePath))) continue;
        const through = await this.helperShape(inner.fn, index, basePath, read);
        if (!through) continue;
        shape.unread ||= through.unread;
        for (const method of through.methods) shape.methods.add(method);
        for (const each of through.inits) await sendsInit(call.arguments[each], call);
        if (through.forwards) await sendsInit(call.arguments[1], call);
      }
    }
    read.set(url, shape.unread || shape.forwards || shape.inits.size || shape.methods.size ? shape : null);
    return read.get(url);
  }

  async copiesParameter(init, fn) {
    if (!init) return false;
    for (const param of fn.parameters) if (await this.initCopy(init, param, "method")) return true;
    return false;
  }

  // What `call`, in a helper `fn` of the parameter `...rest`, adds to helperShape's `shape`.
  async restShape(call, known, fn, rest, basePath, read, shape) {
    const whole = await this.forwardsRest(call, fn);
    const mentions = async (node) => (await this.mentionedParams(node, new Set([rest]), new Set(), new Set(), true)).size > 0;
    if (known) {
      if (whole && known.spec.kind === "global") shape.forwards = true;
      else shape.unread ||= await mentions(call);
      return;
    }
    const inner = await this.helperOf(call);
    if (!inner) return;
    for (const [index, arg] of call.arguments.entries()) {
      if (!(await mentions(arg))) continue;
      const through = await this.helperShape(inner.fn, index, basePath, read);
      if (!through) continue;
      if (whole && through.forwards && !through.unread && !through.inits.size && !through.methods.size) shape.forwards = true;
      else shape.unread = true;
    }
  }

  // Whether `expr` reads a member of the parameter `param`, as `o.method` or a name a pattern takes from it.
  async readsMember(expr, param) {
    const ts = this.ts;
    const ids = [];
    walkNodes(ts, expr, (n) => {
      if (ts.isIdentifier(n)) ids.push(n);
      return true;
    });
    for (const id of ids) {
      let d = (await this.declsOf(id))[0];
      if (d === param) {
        if (ts.isPropertyAccessExpression(id.parent) && id.parent.expression === id) return true;
        continue;
      }
      if (!d || !ts.isBindingElement(d)) continue;
      while (d && ts.isBindingElement(d)) d = d.parent.parent;
      if (d === param) return true;
      if (d && ts.isVariableDeclaration(d) && d.initializer && (await this.declsOf(unwrap(ts, d.initializer)))[0] === param) return true;
    }
    return false;
  }

  // The expression that stands for the URL in `expr`: the first argument of `new URL`, `new Request`, `String` or
  // `encodeURI`, what `.toString()` or `.href` is taken of, and the `url` of an object, else what it spreads.
  async urlOperand(expr) {
    const ts = this.ts;
    let e = await this.constValue(expr);
    const met = new Set(); // `const url = new URL(url)` leads back to itself
    for (;;) {
      let next = null;
      if ((ts.isNewExpression(e) || ts.isCallExpression(e)) && ts.isIdentifier(e.expression) && URL_WRAPPERS.has(e.expression.text)) next = e.arguments?.[0];
      else if (ts.isCallExpression(e) && ts.isPropertyAccessExpression(e.expression) && e.expression.name.text === "toString") next = e.expression.expression;
      else if (ts.isPropertyAccessExpression(e) && e.name.text === "href") next = e.expression;
      else if (ts.isObjectLiteralExpression(e)) {
        const url = e.properties.find((p) => (ts.isPropertyAssignment(p) || ts.isShorthandPropertyAssignment(p)) && ts.isIdentifier(p.name) && p.name.text === "url");
        if (url) next = ts.isPropertyAssignment(url) ? url.initializer : url.name;
        else next = e.properties.find((p) => ts.isSpreadAssignment(p))?.expression;
      }
      if (!next || met.has(e)) return e;
      met.add(e);
      e = await this.constValue(next);
    }
  }

  // Whether `before`, a text before a client's URL, is an origin written out that this reading takes for none of its
  // path; one that does not notes that it met one.
  isOrigin(before) {
    if (!ORIGIN_RE.test(before)) return false;
    this.metOrigin = true;
    return this.readsOrigins;
  }

  // Whether `expr` may be the URL the parameter `param` is given, after `basePath` at most and with a query at most.
  // With `sender`, after any path, and reshaped, as by `url.replace(…)`.
  async carriesUrl(expr, env, param, basePath, sender = false) {
    const ctx = this.newContext({ propFlow: false, record: false });
    ctx.destructuredParams = true;
    ctx.ownUrl = new Set([param]);
    ctx.reshaped = sender;
    return (await this.evalExpr(await this.urlOperand(expr), env, ctx, 0)).some((variant) => {
      const parts = compress(variant.parts);
      const at = parts.findIndex((part) => part.param === param);
      if (at < 0 || (at + 1 < parts.length && !addsNoPath(parts[at + 1]))) return false;
      const before = parts.slice(0, at).map((part) => part.text || "").join("");
      return before === "" || before === basePath || (sender && PATH_BEFORE.test(before)) || this.isOrigin(before);
    });
  }

  // Whether `call` opens an XMLHttpRequest to the URL the parameter `param` is given.
  async isXhrSend(call, param, basePath) {
    const url = await this.xhrUrl(call);
    return Boolean(url) && (await this.carriesUrl(url, new Map(), param, basePath));
  }

  // The URL that `call` opens an XMLHttpRequest to, else null. With `ofGlobal`, also one a global object names.
  async xhrUrl(call, ofGlobal = false) {
    const ts = this.ts;
    const callee = unwrap(ts, call.expression);
    const url = call.arguments[1];
    if (!url || !ts.isPropertyAccessExpression(callee) || callee.name.text !== "open") return null;
    const receiver = unwrap(ts, callee.expression);
    const decl = ts.isIdentifier(receiver) && (await this.declsOf(receiver))[0];
    const values = [receiver];
    // `this.x = new XMLHttpRequest()`, which JavaScript takes as the member's declaration.
    const member = ofGlobal && ts.isPropertyAccessExpression(receiver) && (await this.declsOf(receiver.name))[0];
    if (member && ts.isBinaryExpression(member)) values.push(member.right);
    if (decl && ts.isVariableDeclaration(decl)) values.push(...[decl.initializer, ...(await this.assignmentsOf(decl)).map((write) => write.value)].filter(Boolean));
    for (const value of values) {
      const made = unwrap(ts, value);
      if (!ts.isNewExpression(made)) continue;
      let maker = made.expression;
      if (ofGlobal && ts.isPropertyAccessExpression(maker) && (await this.isGlobalObject(maker.expression))) maker = maker.name;
      if (ts.isIdentifier(maker) && maker.text === "XMLHttpRequest") return url;
    }
    return null;
  }

  // `fetch` as `.call` takes it: the URL and the init stand one argument later.
  calledFetch(spec) {
    let called = this.calledFetches.get(spec);
    if (!called) this.calledFetches.set(spec, (called = { ...spec, urlArg: spec.urlArg + 1, initArg: spec.initArg === null ? null : spec.initArg + 1 }));
    return called;
  }

  // `window`, `globalThis`, `self` or Node's `global`, also as a member of one (`globalThis.window`).
  async isGlobalObject(expr, met = new Set()) {
    const ts = this.ts;
    const e = await this.constValue(expr);
    // `const w = w.window` goes round.
    if (met.has(e)) return false;
    met.add(e);
    if (ts.isPropertyAccessExpression(e)) return GLOBAL_OBJECTS.has(e.name.text) && (await this.isGlobalObject(e.expression, met));
    return ts.isIdentifier(e) && GLOBAL_OBJECTS.has(e.text) && (await this.isUnshadowed(e));
  }

  // What `expr` is written as, through the consts that hold it.
  async constValue(expr) {
    let e = unwrap(this.ts, expr);
    const met = new Set();
    while (this.ts.isIdentifier(e)) {
      const d = (await this.declsOf(e))[0];
      if (!d || met.has(d) || !this.isConstDeclaration(d) || !this.ts.isIdentifier(d.name) || !d.initializer) break;
      met.add(d);
      e = unwrap(this.ts, d.initializer);
    }
    return e;
  }

  // Whether a name is the global one: no local binding or import shadows it. The hermetic program has no lib files, so
  // a real global has no declaration at all.
  async isUnshadowed(id) {
    const sym = await this.symbolAt(id);
    if (!sym) return true;
    if (sym.flags & this.ts.SymbolFlags.Alias) return false;
    return (await sym.declarationNodes()).every((d) => d.getSourceFile().isDeclarationFile);
  }

  // TypeScript refuses a call of a `private` member, and `#name` cannot be written, outside the class: a name that
  // only such members of method clients carry, outside those classes, is some other object's member when the
  // receiver is a platform value or its type is known to have no such member. Through `any`, `unknown` or a string
  // index signature TypeScript refuses nothing, so such a call may be the client's.
  async isPrivateElsewhere(nameNode) {
    if (isJavaScriptFile(nameNode)) return false;
    const hosts = this.privateHosts.get(nameNode.text);
    if (!hosts || this.openClientNames.has(nameNode.text)) return false;
    if (hosts.some((cls) => nameNode.pos >= cls.pos && nameNode.end <= cls.end && nameNode.getSourceFile() === cls.getSourceFile())) return false;
    const receiver = await this.receiverOf(nameNode);
    if (!receiver) return true;
    return (await this.isPlatformChain(receiver)) || !(await this.acceptsAnyMember(await this.checker.checker.getTypeAtLocation(receiver), 0));
  }

  // The expression a member name is read from: the object of `a.f` and `a["f"]`, or what `const { f } = a` takes it from.
  async receiverOf(nameNode) {
    const ts = this.ts;
    const access = nameNode.parent;
    if (ts.isPropertyAccessExpression(access) && access.name === nameNode) return access.expression;
    if (ts.isElementAccessExpression(access) && access.argumentExpression === nameNode) return access.expression;
    const decl = (await this.declsOf(nameNode))[0];
    const holder = decl && ts.isBindingElement(decl) && decl.parent.parent;
    return holder ? holder.initializer || holder.name : null;
  }

  // A platform value, or a chain of properties no program file declares (`res.headers`) rooted in one.
  async isPlatformChain(receiver) {
    const ts = this.ts;
    let e = receiver;
    while (ts.isPropertyAccessExpression(e)) {
      if ((await this.declsOf(e.name)).length > 0) return false;
      e = e.expression;
    }
    return this.isPlatformValue(e, 0);
  }

  // Whether a type may have any member: it is `any` or `unknown`, or it or a member of its union or intersection
  // has a string index signature.
  async acceptsAnyMember(type, depth) {
    const ts = this.ts;
    if (type.flags & (ts.TypeFlags.Any | ts.TypeFlags.Unknown)) return true;
    const uncallable = ts.TypeFlags.NumberLike | ts.TypeFlags.StringLike | ts.TypeFlags.BooleanLike | ts.TypeFlags.BigIntLike | ts.TypeFlags.Null | ts.TypeFlags.Undefined | ts.TypeFlags.Void;
    if ((await type.getIndexInfos()).some((info) => info.keyType.flags & ts.TypeFlags.String && !(info.valueType.flags & uncallable))) return true;
    if (depth > this.req.limits.max_eval_depth || !(type.isUnionType() || type.isIntersectionType())) return false;
    for (const member of await type.getTypes()) if (await this.acceptsAnyMember(member, depth + 1)) return true;
    return false;
  }

  // Whether a receiver's type may come from JSDoc in a JavaScript declaration: a declaration in a JS file with a
  // type no code wrote (a `@type`, `@param` or `@returns`) on the name, the function called or the value a const holds.
  async isTypedByJsDoc(expr, depth) {
    const ts = this.ts;
    if (depth > this.req.limits.max_eval_depth) return false;
    const e = unwrap(ts, expr);
    if (ts.isAwaitExpression(e)) return this.isTypedByJsDoc(e.expression, depth + 1);
    if (ts.isCallExpression(e)) {
      // A function written in JavaScript has no return type but JSDoc, or a cast comment in its body, unless it
      // returns `new K()` itself.
      const callee = unwrap(ts, e.expression);
      const calleeName = ts.isIdentifier(callee) ? callee : ts.isPropertyAccessExpression(callee) ? callee.name : null;
      for (const d of calleeName ? await this.declsOf(calleeName) : []) {
        const fn = ts.isVariableDeclaration(d) && d.initializer ? unwrap(ts, d.initializer) : d;
        if (isJavaScriptFile(d) && (ts.isFunctionLike(fn) || ts.isFunctionExpression(fn) || ts.isArrowFunction(fn)) && !(await this.returnsNewClass(fn))) return true;
      }
      return this.isTypedByJsDoc(e.expression, depth + 1);
    }
    const name = ts.isIdentifier(e) ? e : ts.isPropertyAccessExpression(e) ? e.name : null;
    if (!name) return false;
    if (ts.isPropertyAccessExpression(e) && (await this.isTypedByJsDoc(e.expression, depth + 1))) return true;
    for (const d of await this.declsOf(name)) {
      if (isJavaScriptFile(d) && d.type && (d.type.flags & ts.NodeFlags.Reparsed) !== 0) return true;
      if (ts.isVariableDeclaration(d) && !d.type && d.initializer && (await this.isTypedByJsDoc(d.initializer, depth + 1))) return true;
    }
    return false;
  }

  // Whether a function returns, and returns only, `new K()` for an identifier `K` whose one declaration is a
  // class: then what it returns is that class's instance whatever a comment says. `K` may be a variable that is
  // reassigned, a conditional, or typed in JSDoc, none of which proves a class.
  async returnsNewClass(fn) {
    const ts = this.ts;
    const body = fn.body;
    if (!body || (fn.modifiers || []).some((m) => m.kind === ts.SyntaxKind.AsyncKeyword) || fn.asteriskToken) return false;
    const returned = [];
    if (!ts.isBlock(body)) returned.push(body);
    else {
      walkNodes(ts, body, (node) => {
        if (node !== body && ts.isFunctionLike(node)) return false;
        if (ts.isReturnStatement(node)) returned.push(node.expression || null);
        return true;
      });
    }
    if (returned.length === 0) return false;
    for (const expr of returned) {
      const made = expr && unwrap(ts, expr);
      if (!made || !ts.isNewExpression(made) || !ts.isIdentifier(unwrap(ts, made.expression))) return false;
      const decls = await this.declsOf(unwrap(ts, made.expression));
      if (decls.length !== 1 || !ts.isClassDeclaration(decls[0])) return false;
    }
    return true;
  }

  // A JavaScript file's types are comments nothing checks, so a method client's member counts there only through
  // a receiver no type is needed for: the `this` of one of its classes, the class itself or its `prototype`, `new` of
  // the class, written there or held by a const, or a default export that is one.
  async provenMethodClient(nameNode, spec) {
    const ts = this.ts;
    if (spec.kind !== "method") return true;
    if (!nameNode) return false;
    const access = nameNode.parent;
    if (!isJavaScriptFile(nameNode)) {
      const held = access && (ts.isPropertyAccessExpression(access) || ts.isElementAccessExpression(access)) ? access.expression : null;
      return !held || !(await this.isTypedByJsDoc(held, 0));
    }
    const isAccess = access && (ts.isPropertyAccessExpression(access) || ts.isElementAccessExpression(access));
    const receiver = isAccess ? unwrap(ts, access.expression) : null;
    if (!receiver) return false;
    const { classes } = this.methodClasses.find((m) => m.spec === spec);
    if (receiver.kind === ts.SyntaxKind.ThisKeyword) return classes.includes(this.classOfThis(receiver));
    const isClass = async (expr, met = new Set()) => {
      const e = unwrap(ts, expr);
      // `lib.Api` of a module, which no comment types; an object's `Api` may be anything.
      const member = ts.isPropertyAccessExpression(e) && (await this.moduleOf(e.expression, 0)) && !(await this.isRewrittenMember(e.expression, e.name.text));
      const name = member ? e.name : e;
      if (!ts.isIdentifier(name) || met.has(name)) return false;
      met.add(name);
      const decls = await this.declsOf(name);
      if (decls.some((d) => classes.includes(d))) return true;
      // `require()` names the property of `module.exports = { Api }`, and `const Api = require("m").Api` a const.
      const [only] = decls;
      if (decls.length !== 1) return false;
      if (this.isConstDeclaration(only) && only.initializer && ts.isPropertyAccessExpression(unwrap(ts, only.initializer))) return isClass(only.initializer, met);
      if (!ts.isShorthandPropertyAssignment(only) && !ts.isPropertyAssignment(only)) return false;
      // The property is that file's first write of the member: a second, or one from elsewhere, may put another class there.
      const again = this.fileFacts(only.getSourceFile()).ownWrites.filter((write) => sameMember(write.member, only.name.text)).length > 1;
      return !again && !(await this.writeOf(only.parent, only.name.text)) && (await isClass(ts.isShorthandPropertyAssignment(only) ? only.name : only.initializer, met));
    };
    const isMade = async (expr) => {
      const made = expr && unwrap(ts, expr);
      return Boolean(made) && ts.isNewExpression(made) && (await isClass(made.expression));
    };
    if ((await isClass(receiver)) || (await isMade(receiver))) return true;
    if (ts.isPropertyAccessExpression(receiver) && receiver.name.text === "prototype") return isClass(receiver.expression);
    if (!ts.isIdentifier(receiver)) return false;
    const decls = await this.declsOf(receiver);
    if (decls.length !== 1) return false;
    const [decl] = decls;
    let init = null;
    if (this.isConstDeclaration(decl) && ts.isIdentifier(decl.name)) init = decl.initializer;
    else if (ts.isExportAssignment(decl) && !decl.isExportEquals) init = decl.expression;
    return isMade(init);
  }

  // The class whose instance `this` is at `node`: the member of a class around it, through arrow functions.
  classOfThis(node) {
    const ts = this.ts;
    for (let p = node.parent; p; p = p.parent) {
      if (ts.isFunctionDeclaration(p) || ts.isFunctionExpression(p)) return null;
      if (p.parent && ts.isClassLike(p.parent)) return p.parent;
    }
    return null;
  }

  // A client call inside a configured client's declaration is that client's
  // own request, read where the enclosing client is called, when its URL is
  // the enclosing client's URL parameter alone or after the enclosing
  // client's base path (less the inner client's own). Any other call inside a
  // client (a token refresh, a fallback to another path) is a request of its
  // own. Arguments spread on (`(...args) => apiFetch(...args)`) cannot be
  // read, so such a call of a non-global client stays skipped.
  async ownRequestOfClient(call, spec, verb) {
    const owners = await this.clientsAround(call);
    if (owners.length === 0) return false;
    const url = await this.requestUrl(call, spec, verb);
    if (url === null) {
      if (spec.kind === "global") return false;
      const params = new Set(owners.flatMap((o) => [...o.params]));
      const found = new Set();
      for (const arg of call.arguments) await this.mentionedParams(arg, params, found);
      return found.size > 0;
    }
    for (const { owner, decl, params } of owners) {
      // A client that prefixes only where missing sends its URL behind the `base_path`, as written or not.
      const once = (await this.prefixesWhereMissing(owner)) ? owner.basePath : null;
      const sent = await this.ownUrlParam(url, params, this.madeClients.get(decl)?.args, once);
      if (!sent) continue;
      const { param, path, prefix } = sent;
      if (!params.has(param) || path !== this.urlPath(owner, param)) continue;
      if ((spec.basePath || "") + prefix !== owner.basePath) continue;
      // Before call clients took a base_path, a prefixed call inside an instance was always a call of its own;
      // it stays one, so no request a config could describe before is lost.
      if (prefix !== "" && owner.kind !== "call" && owner.kind !== "method") continue;
      if (await this.sameRequestInit(call, spec, verb, owner, decl, param)) return true;
    }
    return false;
  }

  // Whether `call` sends the URL a configured client around it was given in a way that is not its own request as
  // written, say behind a base nobody can read. As a row it would match every route under what stands before the URL.
  async sendsCallersUrl(call, known) {
    for (const { owner, params } of await this.clientsAround(call)) {
      const [param] = params;
      if (param && (owner.kind === "call" || owner.kind === "method") && (await this.requestsOwnUrl(call, known, param, owner))) return true;
    }
    return false;
  }

  // The configured clients written as a call whose function `fn` is, so that what it requests is read where they are
  // called. A maker that anything else uses also makes what no config names, and then none.
  async madeClientsOf(fn) {
    if (!this.ts.isFunctionLike(fn)) return [];
    const makes = async (call) => this.madeClients.has(parentThroughTransparent(this.ts, call).parent);
    const found = [];
    for (const [decl, made] of this.madeClients) {
      if (made.fn === fn && decl !== fn && (!made.maker || (await this.isOnlyCalled(made.maker, makes)))) found.push(decl);
    }
    return found;
  }

  // The configured clients whose function `node` is in, each with its URL parameters.
  async clientsAround(node) {
    const found = [];
    for (let p = node.parent; p; p = p.parent) {
      // A client written as a call has its function in its maker.
      for (const decl of [...(this.clientByDecl.has(p) ? [p] : []), ...(await this.madeClientsOf(p))]) {
        const owner = this.clientByDecl.get(decl);
        found.push({ owner, decl, params: new Set(this.urlParams(decl, owner)) });
      }
    }
    return found;
  }

  // Whether `url` carries the URL parameter of a configured client `node` is in.
  async isInReadClient(node, url) {
    if (!url) return false;
    for (const { params } of await this.clientsAround(node)) {
      if ((await this.mentionedParams(url, params, new Set(), new Set(), true)).size > 0) return true;
    }
    return false;
  }

  // Whether the function `fn` is only ever called, and `accepts` each of its calls.
  async isOnlyCalled(fn, accepts) {
    const ts = this.ts;
    const decl = ts.isArrowFunction(fn) || ts.isFunctionExpression(fn) ? parentThroughTransparent(ts, fn).parent : fn;
    if (!decl.name || !ts.isIdentifier(decl.name)) return false;
    for (const use of await this.valueUses(decl)) {
      const { node, parent } = parentThroughTransparent(ts, use);
      if (!ts.isCallExpression(parent) || parent.expression !== node || !(await accepts(parent))) return false;
    }
    return true;
  }

  // { param, path, prefix } where `url`, as requestUrl gives it, is in every value a parameter or a property of one
  // after the text `prefix`, with at most a query added, the client's maker having been given `made`; else null.
  // `params`: the client's URL parameters.
  async ownUrlParam(url, params, made = new Map(), once = null) {
    const ts = this.ts;
    const ctx = this.newContext({ propFlow: false, record: false });
    ctx.destructuredParams = true;
    ctx.ownUrl = params;
    ctx.once = once;
    const read = (await this.evalExpr(url.expr, new Map([...made, ...url.env]), ctx, 0)).map((v) => {
      const parts = compress(v.parts);
      const at = parts.length > 1 && parts[0].text !== undefined ? 1 : 0;
      const hole = parts[at];
      if (!hole || hole.hole === undefined || !hole.param || (at + 1 < parts.length && !addsNoPath(parts[at + 1]))) return null;
      return { hole, prefix: at ? parts[0].text : "" };
    });
    const named = ({ hole, prefix }) => JSON.stringify([hole.param.pos, hole.propPath || [], prefix]);
    if (ctx.truncated || read.length === 0 || read.some((r) => !r || named(r) !== named(read[0]))) return null;
    let [{ hole, prefix }] = read;
    const param = hole.param;
    const path = (hole.propPath || []).join(".");
    // A URL parameter the client reassigns may hold another URL by the time of the call.
    if (!ts.isIdentifier(param.name)) return null;
    const reassigned = path
      ? this.assignmentTo(param.parent, new Set([param.name.text]), path)
      : await this.isReassigned(param.name, () => [[{ hole: "param" }]], url.expr);
    if (reassigned) {
      // `url = "/api" + url; fetch(url)` requests with what the assignments give.
      const assigned = path ? null : await this.assignedPrefix(url.expr, param);
      if (assigned === null) return null;
      prefix += assigned;
    }
    return { param, path, prefix };
  }

  // The path the assignments of the URL parameter `param` put before it, where `expr` reads the parameter itself; null
  // where they give anything else.
  async assignedPrefix(expr, param) {
    const e = unwrap(this.ts, expr);
    if (!this.ts.isIdentifier(e) || (await this.declsOf(e))[0] !== param) return null;
    const ctx = this.newContext({ propFlow: false, record: false });
    const reaching = await this.writesReaching(param.name, e);
    const after = await this.afterWrites(param.name, reaching, await this.evalExpr(e, new Map(), ctx, 0), new Map(), ctx, 0);
    if (after.write || after.variants.length !== 1) return null;
    const shape = this.forwardShape([compress(after.variants[0].parts)]);
    return shape?.param === param ? shape.prefix : null;
  }

  // Whether an inner call makes the enclosing client's request rather than
  // another one to the same URL. A client that reads its method from an init
  // makes it with any init the analysis can read, changed or new (methodChange
  // reads what that does to the callers), unless the call is a preflight. Any
  // other client makes it with no init, or setting the client's own method.
  async sameRequestInit(call, spec, verb, owner, decl, param) {
    const ts = this.ts;
    const fn = param.parent;
    const ownFn = this.clientFunction(decl);
    const ownInit = (owner.kind === "call" || owner.kind === "method") && ownFn === fn && owner.initArg !== null ? fn.parameters[owner.initArg] || null : null;
    let own = ownInit;
    if (owner.kind === "options" && ownFn === fn && owner.methodProperty !== null) own = param;
    if (owner.kind === "instance" && this.urlPath(owner, param) !== "") own = param;
    if (own) {
      const made = await this.initUseOfCall(call, { spec, verb }, own, owner);
      if (made) return !(await this.isPreflight(call, made, own, owner));
    }
    const init = this.initArgument(call, spec, verb);
    const bare = init && unwrap(ts, init);
    const passesInit = Boolean(bare) && !isUndefinedValue(ts, bare);
    const m = await this.forwardMethod(call, { spec, verb }, fn, param);
    if (m.refuse) return false;
    if (m.initParam) return m.initParam === ownInit;
    if (spec.kind === "instance" || spec.kind === "options") return !ownInit && m.fixed === owner.defaultMethod;
    if (!passesInit) return true;
    return !ownInit && m.fixed === owner.defaultMethod;
  }

  // The property of the URL parameter `param` of the client `spec` that holds the URL, "" when it is the URL itself.
  urlPath(spec, param) {
    if (spec.kind === "options") return spec.urlProperty;
    if (spec.kind !== "instance") return "";
    const fn = param.parent;
    const named = this.ts.isMethodDeclaration(fn) ? fn : fn.parent;
    return named.name && named.name.text === INSTANCE_REQUEST && fn.parameters[0] === param ? "url" : "";
  }

  // The parameters a client's URL arrives in: the `url_arg` or `options_arg`
  // parameter of a function client, or the first parameter of each request
  // member (`get`, `post`, ..., `request`) of an instance written as an object.
  urlParams(decl, spec) {
    const fn = this.clientFunction(decl);
    const index = spec.kind === "options" ? spec.optionsArg : spec.urlArg;
    if (fn && index !== null && (spec.kind === "call" || spec.kind === "options" || spec.kind === "method")) {
      return fn.parameters[index] ? [fn.parameters[index]] : [];
    }
    if (spec.kind !== "instance") return [];
    const requests = (m) => (INSTANCE_VERBS.has(m.name) || m.name === INSTANCE_REQUEST) && m.fn.parameters[0];
    return this.instanceMembers(decl).filter(requests).map((m) => m.fn.parameters[0]);
  }

  // { name, fn } of each function an instance written as an object or a class holds under a name.
  instanceMembers(decl) {
    const ts = this.ts;
    const members = [];
    walkNodes(ts, decl, (n) => {
      let fn = null;
      if (ts.isMethodDeclaration(n)) fn = n;
      else if (ts.isPropertyAssignment(n)) {
        const init = unwrap(ts, n.initializer);
        if (ts.isArrowFunction(init) || ts.isFunctionExpression(init)) fn = init;
      }
      if (fn && n.name && ts.isIdentifier(n.name)) members.push({ name: n.name.text, fn });
      return true;
    });
    return members;
  }

  // The expression a client call's URL is read from, and its environment:
  // the URL argument, or the `url` property of an options object (`options`
  // true). Null when the call passes none the evaluator can find.
  async requestUrl(call, spec, verb) {
    const ts = this.ts;
    const args = call.arguments;
    let objectArg = null;
    let urlArg = null;
    let property = "url";
    if (spec.kind === "instance") {
      if (verb === INSTANCE_REQUEST) objectArg = 0;
      else urlArg = 0;
    } else if (spec.kind === "options") {
      objectArg = spec.optionsArg;
      property = spec.urlProperty;
    } else urlArg = spec.urlArg;
    const index = objectArg === null ? urlArg : objectArg;
    if (args.slice(0, index + 1).some((a) => ts.isSpreadElement(a)) || !args[index]) return null;
    if (objectArg === null) return { expr: args[index], env: new Map(), options: false };
    const found = await this.objectLiteralOf(args[index], new Map(), 0);
    const prop = found && (await this.propertyValue(found.object, property, found.env));
    if (!prop || prop.value === null || prop.ambiguous) return null;
    return { expr: prop.value, env: found.env, options: true };
  }

  // The parameters among `params` (any parameter when null) that an
  // identifier in `expr` names, read, destructured or through the initializer
  // of a const it names; with `assigned`, also through any variable and what is assigned to it.
  async mentionedParams(expr, params, found = new Set(), seen = new Set(), assigned = false) {
    const ts = this.ts;
    if (seen.size > this.req.limits.max_eval_depth) return found;
    const ids = [];
    walkNodes(ts, expr, (n) => {
      if (ts.isIdentifier(n)) ids.push(n);
      return true;
    });
    for (const id of ids) {
      for (const declared of await this.declsOf(id)) {
        let d = declared;
        while (d && ts.isBindingElement(d)) d = d.parent && d.parent.parent;
        if (!d) continue;
        // Each name a `let` takes apart has writes of its own.
        const key = this.isConstDeclaration(d) ? d : declared;
        if (seen.has(key)) continue;
        if (params === null ? this.ts.isParameter(d) : params.has(d)) found.add(d);
        else if ((this.isConstDeclaration(d) || (assigned && ts.isVariableDeclaration(d))) && !d.getSourceFile().isDeclarationFile) {
          seen.add(key);
          const values = [d.initializer];
          // What `url += path` adds stands right of the assignment.
          if (!this.isConstDeclaration(d) && ts.isIdentifier(declared.name)) {
            for (const w of await this.assignmentsOf(declared)) values.push(w.value || w.pattern || parentThroughTransparent(ts, w.at)?.parent.right);
          }
          for (const value of values) if (value) await this.mentionedParams(value, params, found, seen, assigned);
        }
      }
    }
    return found;
  }

  // The configured global function a callee names (`fetch`), unless it is shadowed.
  async globalClientOf(callee) {
    const id = unwrap(this.ts, callee);
    if (!this.ts.isIdentifier(id)) return null;
    const spec = this.globalClients.get(id.text);
    return spec && (await this.isUnshadowed(id)) ? spec : null;
  }

  // For `api.get(...)`, `api["post"](...)`, `api[method](...)`: the instance, the node naming it and the member
  // called. Null when the callee is not a request member of a configured instance; the spec is UNRESOLVED when `api`
  // may be one.
  async instanceMemberOf(callee) {
    const ts = this.ts;
    const e = unwrap(ts, callee);
    if (!(ts.isPropertyAccessExpression(e) || ts.isElementAccessExpression(e))) return null;
    const member = this.calleeName(e);
    if (member && !isRequestMember(member.text)) return null;
    const made = await this.madeInstance(e.expression);
    const object = made ? made.object : this.calleeName(e.expression);
    // A `require()` that the member is read from where it is written has no name.
    const spec = made ? made.spec : (object && (await this.clientOf(e.expression))) || (await this.packageClientOf(e.expression));
    if (!spec || (spec !== UNRESOLVED && spec.kind !== "instance")) return null;
    const name = await this.requestMember(e);
    if (name === null) return null;
    if (made) return { spec, object, name, based: made.based, memberNode: member };
    const written = spec !== UNRESOLVED && name !== UNREAD_MEMBER && (await this.isRewrittenMember(e.expression, name)) && !(await this.isDefinedByItsWrite(e.expression, name));
    return { spec: written ? UNRESOLVED : spec, object, name };
  }

  // `axios.create(options)` of a configured package instance, written where its request is made: { spec, object,
  // based }, `based` where the options may give it a baseURL; else null.
  async madeInstance(expr) {
    const ts = this.ts;
    const e = unwrap(ts, expr);
    const callee = ts.isCallExpression(e) ? unwrap(ts, e.expression) : null;
    if (!callee || !ts.isPropertyAccessExpression(callee) || callee.name.text !== "create") return null;
    const spec = await this.packageClientOf(callee.expression);
    if (!spec || spec.package !== "axios") return null;
    const [options] = e.arguments;
    return { spec, object: this.calleeName(callee.expression), based: Boolean(options) && (await this.maySetBaseUrl(options)) };
  }

  // Whether the options `expr` of a new instance may give it a baseURL. An empty one, like none, is no base.
  async maySetBaseUrl(expr) {
    const ts = this.ts;
    const options = await this.constValue(expr);
    if (this.givesNothing(options)) return false;
    if (!ts.isObjectLiteralExpression(options) || (await this.writeOf(expr, "baseURL", false))) return true;
    return !options.properties.every((p) => {
      const key = ts.isSpreadAssignment(p) ? null : nameText(ts, p.name);
      return key !== null && (key !== "baseURL" || (ts.isPropertyAssignment(p) && this.givesNothing(p.initializer)));
    });
  }

  // The request member an access of an instance names: a verb or `request`, UNREAD_MEMBER where its key cannot be
  // read, null for another member.
  async requestMember(access) {
    const named = this.calleeName(access);
    const key = named ? named.text : await this.constantKey(access.argumentExpression);
    if (key === UNKNOWN_KEY) return UNREAD_MEMBER;
    return isRequestMember(key) ? key : null;
  }

  // The names that may hold a configured package instance, by syntax alone, so packageClientOf asks only about those:
  // what a file takes from the package, every `import x = require()`, and what these are renamed to.
  async heldPackageNames() {
    const ts = this.ts;
    const names = new Set();
    if (this.packageClients.length === 0) return names;
    for (const src of this.readSources) {
      for (const statement of src.sf.statements) {
        if (ts.isImportEqualsDeclaration(statement)) names.add(statement.name.text);
        if (!ts.isImportDeclaration(statement) || !statement.importClause) continue;
        if (!this.packageClients.some((spec) => spec.package === statement.moduleSpecifier.text)) continue;
        const { name, namedBindings } = statement.importClause;
        if (name) names.add(name.text);
        for (const element of (namedBindings && ts.isNamedImports(namedBindings) && namedBindings.elements) || []) names.add(element.name.text);
        if (namedBindings && ts.isNamespaceImport(namedBindings)) names.add(namedBindings.name.text);
      }
      if (src.sf.text.includes("import(")) {
        for (const call of this.fileFacts(src.sf).calls) {
          const [handler] = call.arguments;
          if (!handler || !ts.isFunctionLike(handler) || this.thenedModule(handler) === null || !handler.parameters[0]) continue;
          const [param] = handler.parameters;
          for (const held of ts.isObjectBindingPattern(param.name) ? param.name.elements : [param]) {
            if (ts.isIdentifier(held.name) && this.packageSpecOf(held, true)) names.add(held.name.text);
          }
        }
      } else if (!src.sf.text.includes("require")) continue;
      for (const node of this.fileFacts(src.sf).bindings) {
        if (!node.kind || !ts.isVariableDeclaration(node)) continue;
        for (const held of ts.isObjectBindingPattern(node.name) ? node.name.elements : [node]) {
          if (ts.isIdentifier(held.name) && this.packageSpecOf(held, true)) names.add(held.name.text);
        }
      }
    }
    return this.aliasNames(names);
  }

  // The configured package instance an identifier holds: an import of it, a `require()` of it, or a const that only
  // hands one on. The package is outside the program, so nothing resolves beyond that.
  async packageClientOf(expr) {
    let id = unwrap(this.ts, expr);
    // The `default` of an instance, a namespace or a `require()` is that instance.
    const defaulted = this.ts.isPropertyAccessExpression(id) && id.name.text === "default";
    if (defaulted) id = unwrap(this.ts, id.expression);
    const imported = this.importedNamespace(id);
    let loaded = this.requiredModule(id);
    if (imported !== null && (defaulted || URL_FIRST_PACKAGES.has(imported))) loaded = imported;
    if (loaded !== null) return this.packageClients.find((spec) => spec.package === loaded && spec.export === "default") || null;
    if (!this.ts.isIdentifier(id) || !this.packageNames.has(id.text)) return null;
    const sym = await this.checker.getSymbolAtLocation(await this.handedOn(id));
    const decl = sym && (await sym.declarationNodes())[0];
    return decl ? this.packageSpecOf(decl, defaulted) : null;
  }

  // The configured package instance a declaration takes from its package. `defaulted`: its `.default` is what is read.
  packageSpecOf(decl, defaulted = false) {
    const taken = this.packageTaken(decl);
    if (!taken) return null;
    // axios and ky are called and read on a namespace as on their default export; another package's namespace is not.
    const exported = taken.exported === "*" && (defaulted || URL_FIRST_PACKAGES.has(taken.from)) ? "default" : taken.exported;
    return this.packageClients.find((spec) => spec.package === taken.from && spec.export === exported) || null;
  }

  // { from, exported } where a declaration imports or requires a name of a module, "*" its namespace; else null.
  packageTaken(decl) {
    const ts = this.ts;
    if (!decl) return null;
    if (ts.isImportClause(decl) || ts.isImportSpecifier(decl) || ts.isNamespaceImport(decl)) {
      let owner = decl.parent;
      while (owner && !ts.isImportDeclaration(owner)) owner = owner.parent;
      const exported = ts.isImportClause(decl) ? "default" : ts.isNamespaceImport(decl) ? "*" : nameText(ts, decl.propertyName || decl.name);
      return owner && { from: owner.moduleSpecifier.text, exported };
    }
    const holder = ts.isBindingElement(decl) && ts.isObjectBindingPattern(decl.parent) ? decl.parent.parent : decl;
    // A rest is what is left of the module, not the export of its name.
    const takenName = (element) => (element.dotDotDotToken ? null : nameText(ts, element.propertyName || element.name));
    if (ts.isParameter(holder) && holder.parent.parameters[0] === holder) {
      const from = this.thenedModule(holder.parent);
      return from === null ? null : { from, exported: holder === decl ? "*" : takenName(decl) };
    }
    const init = ts.isVariableDeclaration(holder) && holder.initializer ? unwrap(ts, holder.initializer) : null;
    if (!init) return null;
    const name = holder === decl ? null : takenName(decl);
    const whole = this.importedNamespace(init);
    if (whole !== null) return { from: whole, exported: holder === decl ? "*" : name };
    if (holder === decl && ts.isPropertyAccessExpression(init) && init.name.text === "default") {
      const from = this.importedNamespace(unwrap(ts, init.expression));
      if (from !== null) return { from, exported: "default" };
    }
    const from = holder === decl ? this.requiredDefault(init) : this.requiredModule(init);
    return from === null ? null : { from, exported: holder === decl ? "default" : name };
  }

  // The module whose default `require("m")` or `require("m").default` gives; null for any other expression.
  requiredDefault(e) {
    const ts = this.ts;
    return this.requiredModule(ts.isPropertyAccessExpression(e) && e.name.text === "default" ? unwrap(ts, e.expression) : e);
  }

  // The module `require("m")` loads; null for any other expression.
  requiredModule(e) {
    const ts = this.ts;
    if (!ts.isCallExpression(e) || !ts.isIdentifier(e.expression) || e.expression.text !== "require") return null;
    const [arg] = e.arguments;
    return arg && ts.isStringLiteralLike(arg) ? arg.text : null;
  }

  // The module whose namespace `await import("m")` gives; null for any other expression.
  importedNamespace(e) {
    const ts = this.ts;
    return ts.isAwaitExpression(e) ? this.dynamicImport(unwrap(ts, e.expression)) : null;
  }

  // The module `import("m")` loads; null for any other expression.
  dynamicImport(e) {
    const ts = this.ts;
    if (!ts.isCallExpression(e) || e.expression.kind !== ts.SyntaxKind.ImportKeyword) return null;
    const [arg] = e.arguments;
    return arg && ts.isStringLiteralLike(arg) ? arg.text : null;
  }

  // The module whose namespace `fn` is handed as `import("m").then(fn)`; null where it is not.
  thenedModule(fn) {
    const ts = this.ts;
    const { node, parent } = parentThroughTransparent(ts, fn);
    if (!parent || !ts.isCallExpression(parent) || parent.arguments[0] !== node) return null;
    const callee = unwrap(ts, parent.expression);
    return ts.isPropertyAccessExpression(callee) && callee.name.text === "then" ? this.dynamicImport(unwrap(ts, callee.expression)) : null;
  }

  // How a reference to an instance is used: "request" for a request member read from it (`api.get`, `api[key]`,
  // `const { get } = api`), "setup" for another member (`api.interceptors`), null for any other use.
  async instanceMemberUse(target) {
    const ts = this.ts;
    const c = parentThroughTransparent(ts, target);
    const access = c && c.parent;
    if (!access) return null;
    if (ts.isVariableDeclaration(access) && access.initializer === c.node && ts.isObjectBindingPattern(access.name)) {
      return this.takesRequestMember(access.name) ? "request" : "setup";
    }
    if (!(ts.isPropertyAccessExpression(access) || ts.isElementAccessExpression(access)) || access.expression !== c.node) {
      return null;
    }
    const name = await this.requestMember(access);
    return name === null || (name === UNREAD_MEMBER && this.isSetupAccess(access)) ? "setup" : "request";
  }

  // Whether an object pattern takes a request member, or may: by the rest of the object or a key that cannot be read.
  takesRequestMember(pattern) {
    const ts = this.ts;
    return pattern.elements.some((element) => {
      const key = element.dotDotDotToken ? null : nameText(ts, element.propertyName || element.name);
      return key === null || isRequestMember(key);
    });
  }

  // Whether the member an unreadable key names is only set up: written, deleted, or read into what is written to the
  // same object (`api[key] = wrap(api[key])`).
  isSetupAccess(access) {
    const ts = this.ts;
    const object = access.expression.getText();
    for (let n = access; n.parent && !ts.isStatement(n); n = n.parent) {
      const parent = n.parent;
      if (ts.isDeleteExpression(parent)) return true;
      if (!ts.isBinaryExpression(parent)) continue;
      const { kind } = parent.operatorToken;
      if (kind < ts.SyntaxKind.FirstAssignment || kind > ts.SyntaxKind.LastAssignment) continue;
      for (let to = unwrap(ts, parent.left); ts.isPropertyAccessExpression(to) || ts.isElementAccessExpression(to); to = unwrap(ts, to.expression)) {
        if (to.expression.getText() === object) return true;
      }
    }
    return false;
  }

  // `call` and `global` clients take the URL at `urlArg` and the method from
  // the init object at `initArg`; `options` clients take both from one object.
  async clientCall(call, spec, src, at = null) {
    const ts = this.ts;
    const env = at ? at.env : new Map();
    const where = at ? at.site : call;
    const args = at?.args || call.arguments;
    const needed = spec.kind === "options" ? spec.optionsArg : spec.urlArg;
    const spreadAt = args.findIndex((a) => ts.isSpreadElement(a));
    if (spreadAt !== -1 && spreadAt <= Math.max(needed, spec.initArg === null ? -1 : spec.initArg)) {
      this.addUnresolved(src, call, spec.label, "spread_arguments");
      return;
    }
    let urlExpr;
    let urlEnv = env;
    let method = { method: spec.defaultMethod, source: "default" };
    if (spec.kind !== "options") {
      urlExpr = args[spec.urlArg];
      if (!urlExpr) {
        this.addUnresolved(src, where, spec.label, "url_not_static");
        return;
      }
      if (spec.initArg !== null) method = await this.methodOf(args[spec.initArg], spec, src, where, env);
    } else {
      const options = args[spec.optionsArg] && await this.objectLiteralOf(args[spec.optionsArg], env, 0);
      const prop = options && await this.propertyValue(options.object, spec.urlProperty, options.env);
      if (!options || prop.value === null || prop.ambiguous) {
        this.addUnresolved(src, where, spec.label, prop?.write ? "url_written" : "options_not_object", prop?.write);
        return;
      }
      urlExpr = prop.value;
      urlEnv = options.env;
      if (spec.methodProperty !== null) {
        method = await this.methodOf(args[spec.optionsArg], spec, src, where, env, spec.methodProperty);
      } else {
        const set = await this.propertyValue(options.object, "method", options.env, 0, spec.defaultMethod);
        if (set.value !== null || set.ambiguous) {
          const why = set.write ? this.whyWritten(set.write, src.sf) : "the options object sets method, which an options client reads only with method_property";
          this.addLimitation("unresolved_http_method", src, where, `${spec.label} call: HTTP method could not be evaluated (${why}); reported as UNKNOWN`);
          method = { method: "UNKNOWN", source: "unresolved" };
        }
      }
    }
    await this.emitClientCall(call, spec, urlExpr, urlEnv, method, src, at);
  }

  // A call on an `instance` client: `member` is a verb (its URL is the first
  // argument, its method the verb) or `request`, which reads `url` and `method`
  // from its config object. Calling the instance itself reads the same object.
  async instanceCall(call, spec, member, src, at = null) {
    const ts = this.ts;
    const args = call.arguments;
    const env = at ? at.env : new Map();
    const where = at ? at.site : call;
    if (args.length > 0 && ts.isSpreadElement(args[0])) {
      this.addUnresolved(src, call, spec.label, "spread_arguments");
      return;
    }
    let urlExpr;
    let urlEnv = env;
    let method = { method: INSTANCE_VERBS.get(member), source: "member" };
    const unread = member === UNREAD_MEMBER;
    if (unread) {
      this.addLimitation("unresolved_http_method", src, where, `${spec.label} call: HTTP method could not be evaluated (the member it calls is not a string constant); reported as UNKNOWN`);
      method = { method: "UNKNOWN", source: "unresolved" };
    }
    // An unread member called with an object may be `request`, which takes its URL from it.
    if (member === INSTANCE_REQUEST || (unread && args[0] && (await this.objectLiteralOf(args[0], env, 0)))) {
      const options = args[0] && await this.objectLiteralOf(args[0], env, 0);
      const prop = options && await this.propertyValue(options.object, "url", options.env);
      if (!options || prop.value === null || prop.ambiguous) {
        this.addUnresolved(src, where, spec.label, prop?.write ? "url_written" : "options_not_object", prop?.write);
        return;
      }
      urlExpr = prop.value;
      urlEnv = options.env;
      if (!unread) method = await this.methodOf(args[0], spec, src, where, env);
    } else {
      urlExpr = args[0];
      if (!urlExpr) {
        this.addUnresolved(src, where, spec.label, "url_not_static");
        return;
      }
    }
    await this.emitClientCall(call, spec, urlExpr, urlEnv, method, src, at);
  }

  // `at` is the call of a private method that a client call inside it is read at: its site, the environment its
  // parameters are bound in, and the argument that carries the URL.
  async emitClientCall(call, spec, urlExpr, urlEnv, method, src, at = null) {
    const site = at ? at.site : call;
    const ctx = this.newContext({ propFlow: true, record: true, src });
    ctx.asked = { at: call, url: urlExpr };
    // A private method client's own request, read at its callers, sends what its test makes of each URL.
    if (at) {
      for (const { owner } of await this.clientsAround(call)) if (await this.prefixesWhereMissing(owner)) ctx.once = owner.basePath;
    }
    const variants = await this.finishVariants(await this.evalExpr(urlExpr, urlEnv, ctx, 0), ctx, src, site);
    this.emitCall(src, site, (at && at.raw) || urlExpr, variants, {
      kind: spec.rowKind || spec.kind,
      client: spec.label,
      builder: null,
      method,
      unresolvedClient: spec.label,
      basePath: spec.basePath,
      whereMissing: await this.prefixesWhereMissing(spec),
      sameOriginOnly: spec.sameOriginOnly,
    });
  }

  emitCall(src, node, urlExpr, allVariants, info) {
    const keeps = (v) => info.whereMissing && startsWithText(compress(v.parts), info.basePath) === true;
    let variants = info.basePath ? allVariants.map((v) => (keeps(v) ? v : withBasePath(v, info.basePath))) : allVariants;
    if (info.sameOriginOnly) variants = variants.filter((v) => !isAbsoluteUrl(v.parts));
    const paths = variants.filter((v) => startsWithPath(v.parts));
    // A variant that starts with a value the evaluator cannot read is not
    // static, or reads a written member; one that starts with known text other than "/" is not a path.
    const reasons = new Map(); // reason -> the write behind the first variant giving it
    // A configured client given an absolute URL of another host requests another service.
    const ownUrls = CLIENT_KINDS.includes(info.kind) && info.kind !== "global";
    const input = this.inputAt.get(node);
    const isInput = (parts) => parts.length === 1 && Boolean(input?.has(parts[0].param));
    for (const v of variants.filter((v) => !startsWithPath(v.parts) && !(ownUrls && isAbsoluteUrl(v.parts) && !LOOPBACK_URL_RE.test(v.parts[0].text)) && !isInput(v.parts))) {
      const first = v.parts[0];
      let reason = "url_not_path";
      if (first && first.hole !== undefined) reason = !first.write ? "url_not_static" : first.write.assigned ? "url_assigned" : "url_written";
      if (!reasons.has(reason)) reasons.set(reason, first?.write);
    }
    for (const [reason, write] of reasons) this.addUnresolved(src, node, info.unresolvedClient, reason, write);
    if (paths.length === 0) return;
    const caller = this.enclosingCaller(node, src.sf);
    const loc = this.location(node, src);
    const callee = this.calleeName(node.expression) || this.firstName(node.expression);
    // A member call can put its callee on a later line than the call starts.
    const at = this.location(callee, src);
    this.calls.push({
      ...loc,
      callee: this.rawText(callee),
      callee_line: at.line,
      callee_column: at.column,
      is_test: src.isTest,
      kind: info.kind,
      client: info.client,
      builder: info.builder,
      function: caller.name,
      def_line: caller.defLine,
      name_line: caller.nameAt[0],
      name_column: caller.nameAt[1],
      method: info.method.method,
      method_source: info.method.source,
      urls: paths.map((v) => variantJson(v)),
      raw: this.rawText(urlExpr),
    });
  }

  // A client call inside a private method whose URL, options or init mention the method's parameters is read at
  // each call of the method, where those parameters are bound to the call's arguments. False when the call is read
  // where it stands.
  async readAtForwardedSites(call, spec, verb, src) {
    const reads = await this.forwardedReadsOf(call, spec, verb);
    if (reads === null) return false;
    for (const read of reads) {
      if (read.spread) this.addUnresolved(src, read.site, spec.label, "spread_arguments");
      else if (spec.kind === "instance") await this.instanceCall(call, spec, verb, src, read);
      else await this.clientCall(call, spec, src, read);
    }
    return true;
  }

  // The reads of a client call at each call of the private method around it (see forwardedReads); null when the
  // call is read where it stands. init skips the forwards this reads.
  async forwardedReadsOf(call, spec, verb) {
    const ts = this.ts;
    const f = this.enclosingMethod(call);
    if (!f || call.arguments.some((a) => ts.isSpreadElement(a))) return null;
    const args = spec.kind === "instance" ? [call.arguments[0]] : spec.kind === "options" ? [call.arguments[spec.optionsArg]] : [call.arguments[spec.urlArg], spec.initArg === null ? undefined : call.arguments[spec.initArg]];
    const mentioned = new Set();
    for (const arg of args) if (arg) await this.mentionedParams(arg, new Set(f.parameters), mentioned);
    const url = await this.requestUrl(call, spec, verb);
    return mentioned.size > 0 ? await this.forwardedReads(f, mentioned, url && url.expr, []) : null;
  }

  // The reads of a call in private method `fn` that mentions the parameters `mentioned`: { site, env, raw }, one
  // per call of `fn` that no followed private method makes with arguments of its own parameters, `env` binding
  // the parameters of every method on the way and `raw` the outermost argument that carries `track`, the URL.
  // { site, spread } for a call whose spread arguments hide a mentioned parameter. Null when the method cannot be
  // followed.
  async forwardedReads(fn, mentioned, track, stack) {
    const ts = this.ts;
    const sites = await this.forwarderSites(fn, mentioned);
    if (sites === null || stack.length > this.req.limits.max_eval_depth) return null;
    const indexes = fn.parameters.flatMap((p, i) => (mentioned.has(p) ? [i] : []));
    const urlParams = track ? await this.mentionedParams(track, new Set(fn.parameters)) : new Set();
    const urlIndex = fn.parameters.findIndex((p) => urlParams.has(p));
    const out = [];
    for (const site of sites) {
      const g = this.enclosingMethod(site);
      if (g === fn || stack.includes(g)) return null;
      if (site.arguments.findIndex((a) => ts.isSpreadElement(a)) !== -1 && site.arguments.findIndex((a) => ts.isSpreadElement(a)) <= Math.max(...indexes)) {
        out.push({ site, spread: true });
        continue;
      }
      const raw = (urlIndex === -1 ? null : site.arguments[urlIndex]) || track;
      const carried = new Set();
      if (g) for (const i of indexes) if (site.arguments[i]) await this.mentionedParams(site.arguments[i], new Set(g.parameters), carried);
      const followed = carried.size > 0 && (await this.forwarderSites(g, carried)) !== null;
      const above = followed ? await this.forwardedReads(g, carried, raw, [...stack, fn]) : undefined;
      if (above === null) return null;
      if (above === undefined) out.push({ site, env: this.bindParams(fn, site.arguments, new Map()), raw });
      else {
        for (const read of above) {
          out.push(read.spread ? read : { site: read.site, env: this.bindParams(fn, site.arguments, read.env), raw: read.raw });
        }
      }
    }
    return out;
  }

  // The calls of a private method `fn`, when it can be followed: it is a non-static method declared `private` or
  // named `#f` of a class that never lets `this` escape, nothing refers to it but as the callee of a call, and it
  // assigns to none of the parameters `mentioned`. References are matched by name within the class, not by symbol.
  async forwarderSites(fn, mentioned) {
    const ts = this.ts;
    const cls = fn.parent;
    if (!ts.isMethodDeclaration(fn) || !ts.bodyOf(fn) || !cls || !ts.isClassLike(cls) || hasModifier(ts, fn, ts.SyntaxKind.StaticKeyword)) return null;
    if (!hasModifier(ts, fn, ts.SyntaxKind.PrivateKeyword) && !ts.isPrivateIdentifier(fn.name)) return null;
    const names = new Set();
    for (const param of mentioned) walkNodes(ts, param.name, (n) => {
      if (ts.isIdentifier(n)) names.add(n.text);
      return true;
    });
    if (this.assignmentTo(fn, names) !== null) return null;
    let sites = this.forwarders.get(fn);
    if (sites === undefined) {
      sites = await this.callsOfPrivateMethod(fn, cls);
      this.forwarders.set(fn, sites);
    }
    return sites;
  }

  async callsOfPrivateMethod(fn, cls) {
    const ts = this.ts;
    if (this.thisUse(cls).escape || (await this.classIndex()).prototypes.has(cls)) return null;
    const name = memberNameText(ts, fn.name);
    if (!name) return null;
    const refs = [];
    walkNodes(ts, cls, (n) => {
      if (ts.isPropertyAccessExpression(n) || ts.isElementAccessExpression(n)) {
        const key = this.memberNameNode(n);
        if (key && key.text === name) refs.push({ node: n, key });
      } else if (ts.isBindingElement(n) && ts.isObjectBindingPattern(n.parent)) {
        const key = n.propertyName || n.name;
        if (nameText(ts, key) === name) refs.push({ node: null, key });
      }
      return true;
    });
    const sites = [];
    for (const { node, key } of refs) {
      if (node === null) return null;
      const decls = await this.declsOf(key);
      if (decls.length === 0) {
        if (await this.isPlatformValue(node.expression, 0)) continue;
        return null;
      }
      if (!decls.includes(fn)) continue;
      const c = parentThroughTransparent(ts, node);
      if (!c || !ts.isCallExpression(c.parent) || c.parent.expression !== c.node) return null;
      sites.push(c.parent);
    }
    return sites;
  }

  // Whether a value comes from the platform: it is declared as a platform type (`Response`, `Promise<Response>`,
  // `typeof fetch`) or is made by a platform global (`new URL()`, `fetch()`). The program has no lib, so these
  // names have no symbol and their members have no declarations, but they are not a class of the program and so
  // not the class that owns a private method. Only the names in PLATFORM_NAMES count: any other name with no
  // symbol, a utility type or an undeclared global, may be anything, and one with a symbol that resolves to nothing
  // (a broken import) may be the class.
  async isPlatformValue(e, depth) {
    const ts = this.ts;
    if (depth > this.req.limits.max_eval_depth) return false;
    if (ts.isAwaitExpression(e)) {
      // `await new Promise<T>(...)` is a `T`; an untyped promise resolves to anything.
      const inner = unwrap(ts, e.expression);
      if (ts.isNewExpression(inner) && ts.isIdentifier(inner.expression) && inner.expression.text === "Promise") {
        const arg = inner.typeArguments && inner.typeArguments[0];
        if (!arg) return false;
        return this.isPlatformType(arg);
      }
    }
    if (ts.isParenthesizedExpression(e) || ts.isNonNullExpression(e) || ts.isAwaitExpression(e) || ts.isNewExpression(e)) {
      return this.isPlatformValue(e.expression, depth + 1);
    }
    if (ts.isAsExpression(e) || ts.isTypeAssertionExpression(e)) return this.isPlatformType(e.type);
    if (ts.isCallExpression(e)) {
      let callee = unwrap(ts, e.expression);
      // `Object(x)` is `x`, whatever it is.
      if (ts.isIdentifier(callee) && callee.text === "Object") return false;
      if (ts.isPropertyAccessExpression(callee) && ["call", "apply", "bind"].includes(callee.name.text)) callee = callee.expression;
      return this.isPlatformValue(callee, depth + 1);
    }
    const name = ts.isIdentifier(e) ? e : ts.isPropertyAccessExpression(e) ? e.name : null;
    if (!name) return false;
    const decls = await this.declsOf(name);
    if (decls.length === 0) return ts.isIdentifier(e) && PLATFORM_NAMES.has(e.text) && (await this.isUndeclared(e));
    for (const d of decls) {
      if (d.type ? !(await this.isPlatformType(d.type)) : !(ts.isVariableDeclaration(d) && d.initializer && (await this.isPlatformValue(d.initializer, depth + 1)))) return false;
    }
    return true;
  }

  async isPlatformType(type) {
    const ts = this.ts;
    const name = ts.isTypeReferenceNode(type) ? type.typeName : ts.isTypeQueryNode(type) ? type.exprName : null;
    if (!name || !ts.isIdentifier(name)) return false;
    const arg = ts.isTypeReferenceNode(type) && type.typeArguments && type.typeArguments[0];
    if (name.text === "Promise" && arg) return (await this.isUndeclared(name)) && (await this.isPlatformType(arg));
    return PLATFORM_NAMES.has(name.text) && (await this.isUndeclared(name));
  }

  // A name nothing declares. The checker may stand in a symbol without declarations for a global it needs, such
  // as `Promise`; an alias that resolves to nothing (a broken import) is declared, so it is not undeclared.
  async isUndeclared(id) {
    const sym = await this.checker.getSymbolAtLocation(id);
    return !sym || (!(sym.flags & this.ts.SymbolFlags.Alias) && (await sym.declarationNodes()).length === 0);
  }

  // The method of a class that a node is written in, through nested functions; null for anything else.
  enclosingMethod(node) {
    const ts = this.ts;
    for (let p = node.parent; p; p = p.parent) {
      if (ts.isMethodDeclaration(p)) return ts.isClassLike(p.parent) ? p : null;
      if (ts.isClassLike(p) || ts.isConstructorDeclaration(p) || ts.isGetAccessor(p) || ts.isSetAccessor(p) || ts.isPropertyDeclaration(p) || ts.isClassStaticBlockDeclaration(p)) return null;
    }
    return null;
  }

  async methodOf(initExpr, spec, src, call, env = new Map(), property = "method") {
    const found = await this.readMethod(initExpr, spec, env, 0, property);
    let why = found.why;
    if (found.write) {
      why = this.isInClient(found.write.at, spec) ? this.whyChanged(found.write, spec) : this.whyWritten(found.write, src.sf);
    } else if (!why) {
      const change = await this.methodChange(spec, await this.callerOf(initExpr, env, found));
      if (!change) return { method: found.method, source: found.source };
      why = this.whyChanged(change, spec);
    }
    this.addLimitation(
      "unresolved_http_method",
      src,
      call,
      `${spec.label} call: HTTP method could not be evaluated (${why}); reported as UNKNOWN`,
    );
    return { method: "UNKNOWN", source: "unresolved" };
  }

  // { method, source } of an init, or { why } or { write } when it cannot be read. An init that is a choice is read
  // branch by branch, and counts only when the branches agree.
  async readMethod(initExpr, spec, env, depth, property = "method") {
    const ts = this.ts;
    const fallback = { method: spec.defaultMethod, source: "default" };
    if (!initExpr) return fallback;
    const bare = unwrap(ts, initExpr);
    if (isUndefinedValue(ts, bare)) return fallback;
    const why = (reason) => ({ why: reason });
    if (depth > this.req.limits.max_eval_depth) return why("the init is nested too deeply");
    const choices = choicesOf(ts, bare);
    if (choices) {
      const found = [];
      for (const { value, falsy } of choices) {
        // What chose against the other side of `&&` is no init.
        const one = falsy ? fallback : await this.readMethod(value, spec, env, depth + 1, property);
        if (one.why || one.write) return one;
        found.push(one);
      }
      if (found.some((f) => f.method !== found[0].method)) {
        return why(`method of init \`${truncate(bare.getText(), 60)}\` has several values`);
      }
      // `mayLack`: a branch names no method, so the init may not either.
      const mayLack = found.some((f) => f.source === "default" || f.mayLack);
      const spelled = found.every((f) => f.spelled === found[0].spelled) ? found[0].spelled : null;
      if (found.every((f) => f.source === found[0].source)) return { ...found[0], spelled };
      return { method: found[0].method, source: "init", mayLack };
    }
    if (ts.isIdentifier(bare)) {
      const decl = (await this.declsOf(bare))[0];
      const bound = decl && ts.isParameter(decl) ? env.get(decl) : undefined;
      const branched = Boolean(decl) && this.isConstDeclaration(decl) && Boolean(decl.initializer) && Boolean(choicesOf(ts, unwrap(ts, decl.initializer)));
      if (bound) {
        return bound.expr ? await this.readMethod(bound.expr, spec, bound.env, depth + 1, property) : why(`init \`${bare.text}\` is not an object literal`);
      }
      if (branched) return await this.readMethod(decl.initializer, spec, env, depth + 1, property);
    }
    const found = await this.objectLiteralOf(initExpr, env, 0);
    if (!found) return why(`init argument \`${truncate(initExpr.getText(), 60)}\` is not an object literal`);
    const except = (write) => this.writtenByClient(write, spec);
    const prop = await this.propertyValue(found.object, property, found.env, 0, spec.defaultMethod, except);
    if (prop.write) return { write: prop.write };
    if (prop.ambiguous) return why(`a ${prop.cause} in the init object may set the method`);
    if (prop.value === null) return fallback;
    const ctx = this.newContext({ propFlow: false, record: false });
    const variants = (await this.evalExpr(prop.value, found.env, ctx, 0)).map((v) => compress(v.parts));
    const texts = new Set();
    for (const parts of variants) {
      const written = parts.find((part) => part.write);
      if (written) {
        const { member, file, line } = this.writtenAt(written.write);
        return why(`method \`${truncate(prop.value.getText(), 60)}\` reads a member that the program writes elsewhere: \`${member}\`, written at ${this.repoPath(file)}:${line}`);
      }
      if (parts.length !== 1 || parts[0].text === undefined) return why(`method \`${truncate(prop.value.getText(), 60)}\` is not a string constant`);
      texts.add(parts[0].text.toUpperCase());
    }
    if (texts.size !== 1) return why(`method \`${truncate(prop.value.getText(), 60)}\` has several values`);
    const value = [...texts][0];
    const spelled = new Set(variants.map((parts) => parts[0].text));
    if (!HTTP_METHODS.has(value)) return why(`method ${JSON.stringify(value)} is not an HTTP method`);
    return { method: value, source: "init", spelled: spelled.size === 1 ? [...spelled][0] : null };
  }

  // What a caller's init says of its method, for what a client does to it: whether it gives an init (`given`),
  // whether that names a method (`has`), the method read for it (`stated`) and which members it is made without.
  async callerOf(initExpr, env, found) {
    const bare = initExpr && unwrap(this.ts, initExpr);
    const given = Boolean(bare) && !isUndefinedValue(this.ts, bare);
    const has = found.source !== "default" && !found.mayLack;
    let spelled = null;
    if (has) spelled = found.spelled ?? null;
    else if (!found.mayLack) spelled = undefined;
    return {
      given,
      has,
      // As the caller writes it: undefined where it names none, null where that is not known.
      spelled,
      stated: found.method,
      lacks: this.lackedBy(given ? initExpr : null, env),
    };
  }

  // lacksMember of one object, as one function, under which the answers about its writes are kept.
  lackedBy(expr, env) {
    const lacks = (name, at = null) => this.lacksMember(expr, env, name, at, lacks);
    return lacks;
  }

  // Whether the object `expr` gives is made without member `name` and nothing adds it later, or nothing before `at`
  // reads it; with no `expr` there is no object, and none. `lacks`: lackedBy of the object.
  async lacksMember(expr, env, name, at = null, lacks = this.lackedBy(expr, env)) {
    if (!expr) return true;
    const found = await this.objectLiteralOf(expr, env, 0);
    if (!found) return false;
    const prop = await this.literalProperty(found.object, name, found.env);
    const except = async (write) => (at && (await this.standsAfter(write, at))) || (await this.memberWrites.unmade(write, name, [found.object], lacks));
    return prop.value === null && !prop.ambiguous && !(await this.memberWrites.findWrite([found.object], name, { except }));
  }

  // readChange with a written origin before a URL read as part of its path and, where that met one and found no change,
  // as no part of it too: reading an origin only ever adds a change.
  async methodChange(spec, caller) {
    const change = await this.readChange(spec, caller);
    return change || !this.metOrigin ? change : this.behindOrigins(() => this.readChange(spec, caller));
  }

  // What `read` answers with a written origin taken for no part of a URL's path. What is kept under one reading is not
  // the other's.
  async behindOrigins(read) {
    const plain = [this.initUseCache, this.helperRequests, this.circleRequests];
    [this.initUseCache, this.helperRequests, this.circleRequests] = this.originCaches ||= [new Map(), new Map(), new Map()];
    this.readsOrigins = true;
    try {
      return await read();
    } finally {
      this.readsOrigins = false;
      [this.initUseCache, this.helperRequests, this.circleRequests] = plain;
    }
  }

  // The first write or literal by which `spec` may request with another method than `caller.stated`, or null: what it
  // does to the init it is given, in its own body and in the clients it passes that init to. One walk over those
  // clients, so two that call each other end, and the answer is the same whoever asks first.
  async readChange(spec, caller) {
    // Each client with the method the one before passes it, which is what its own tests of the method see.
    const queue = [[spec, caller]];
    const met = new Map();
    for (const [each, given] of queue) {
      const uses = await this.initUses(each);
      const except = (write) => this.writePassedOver(write, each, given, uses);
      const write = await this.memberWrites.findWrite(uses.holders, uses.property, { ...given, except, handed: uses.handed });
      if (write) return write;
      for (const set of uses.sets) {
        if (await this.passedOver(set, given, uses)) continue;
        // Dropping the caller's method sends what the client sends when it is given none.
        if ((set.dropped ? spec.defaultMethod : set.value) !== given.stated) return set;
      }
      for (const { inner, arg, k, where } of uses.inner) {
        if (await this.passedOver(where, given, uses)) continue;
        // An options object may name the method under another property than this client's init.
        const renamed = inner.kind === "options" && inner.methodProperty !== uses.property;
        let spelled;
        if (renamed) spelled = null;
        else if (arg) spelled = await this.methodGiven(arg, k, uses.property, given);
        const next = await this.callerPassed(arg, k, given, spelled);
        const key = `${typeof spelled} ${spelled} ${next.given}`;
        if (!met.has(inner)) met.set(inner, new Set());
        if (met.get(inner).has(key)) continue;
        met.get(inner).add(key);
        queue.push([inner, next]);
      }
    }
    return null;
  }

  // Whether `expr` may give no object to a caller of the client of the init `k` that gives none, so that a default
  // takes its place: it can read as that init, as `undefined` or as what chose against an `&&`.
  async mayGiveNone(expr, k) {
    const e = unwrap(this.ts, expr);
    const choices = choicesOf(this.ts, e);
    if (!choices) return isUndefinedValue(this.ts, e) || (this.ts.isIdentifier(e) && (await this.declsOf(e))[0] === k);
    // The left of `||` and `??` is taken only where it is there.
    const taken = choices.length === 2 && choices[0].when.length === 0 ? choices.slice(1) : choices;
    for (const { value, falsy } of taken) if (falsy || (await this.mayGiveNone(value, k))) return true;
    return false;
  }

  // `caller` as an inner client has it, handed `arg` by the client of the init `k`: the method that one names, and no
  // member it lacks but where it hands the init on as it is.
  async callerPassed(arg, k, caller, spelled) {
    const id = arg && unwrap(this.ts, arg);
    const same = Boolean(id) && this.ts.isIdentifier(id) && (await this.declsOf(id))[0] === k && (await this.assignmentsOf(k)).length === 0;
    let lacks = async () => !arg;
    const notGiven = (name, at) => async (write) => (at && (await this.standsAfter(write, at))) || (await this.memberWrites.unmade(write, name, [k], caller.lacks));
    if (same) lacks = async (name, at) => (await caller.lacks(name, at)) && !(await this.memberWrites.findWrite([k], name, { except: notGiven(name, at) }));
    const given = same ? caller.given : Boolean(arg) && (caller.given || !(await this.mayGiveNone(arg, k)));
    return { given, has: typeof spelled === "string", spelled, stated: caller.stated, lacks };
  }

  // Whether `caller` never gets what is reached only `where` reachedWhen says: it gives an init, names a method, lacks
  // a member or spells a method that a test there turns away. `holders`: the objects whose writes may give a member.
  async passedOver(where, caller, { holders, property }) {
    if ((where.absent && caller.given) || (where.fill && caller.has)) return true;
    if (await this.memberWrites.lacksOne(where.needs || [], holders, caller.lacks, where.at)) return true;
    return Boolean(where.tests) && (await this.ruledOut(where.tests, property, caller));
  }

  // Whether `write` stands in a function that `spec`, or a client it passes its init to, makes its request in:
  // methodChange judges such a write, by the conditions above it.
  async writtenByClient(write, spec) {
    const queue = [spec];
    for (const each of queue) {
      if (this.clientInits(each).some(({ fn }) => isWithin(write.at, fn))) return true;
      for (const { inner } of (await this.initUses(each)).inner) if (!queue.includes(inner)) queue.push(inner);
    }
    return false;
  }

  // passedOver for a write that the client `spec` makes in one of its own functions, which may also give `caller` the
  // method it has already, as in `init.method = init.method || (init.body ? "POST" : "GET")`.
  async writePassedOver(write, spec, caller, uses) {
    const inits = this.clientInits(spec);
    const own = inits.find(({ fn }) => isWithin(write.at, fn));
    // A client with no parameter for an init writes none of its own: what an inner client writes on the literal it is
    // handed is judged where that client is walked.
    if (!own) return inits.some(({ absent }) => absent) && uses.inner.some(({ inner }) => this.clientInits(inner).some(({ fn }) => isWithin(write.at, fn)));
    if (await this.passedOver(await this.reachedWhen(write.at, own.fn, own.k, uses.property), caller, uses)) return true;
    // A caller that gives none has none for a fill to keep, on the init or on a copy of it.
    const fill = caller.spelled === undefined && ((await this.writtenMethodKept(write)) || write.fill);
    const next = fill
      ? await this.methodSeen(fill, own.k, uses.property, caller)
      : await this.methodWritten(write, own.k, uses.property, caller, await this.methodAt(write.at, own.k, uses.property, caller));
    return typeof next === "string" && next.toUpperCase() === caller.stated;
  }

  // Whether `write` is made only where the member `name` is already there.
  async asksFor(write, name) {
    return this.asking(write.at, `asks ${name}`, false, () => this.readAsksFor(write, name));
  }

  async readAsksFor(write, name) {
    return Boolean(write.needs?.includes(name)) || (await this.needsOf(write)).includes(name);
  }

  // The members that the conditions above `write` ask for: of the object it is made on, and of the init of the client
  // in whose function it stands.
  async needsOf(write) {
    const own = this.allClientInits().find(({ fn }) => isWithin(write.at, fn));
    const reached = own ? (await this.reachedWhen(write.at, own.fn, own.k, "method")).needs : [];
    return [...(write.needs || []), ...reached];
  }

  // The one guard of the questions about an init, which the reads of its writes, of its tests and of what it may be
  // ask in turn: one that is asked again while it is being answered gets `undecided`.
  async asking(node, question, undecided, read) {
    let open = this.openQuestions.get(node);
    if (!open) this.openQuestions.set(node, (open = new Map()));
    const at = open.get(question);
    if (at !== undefined) {
      this.askedAgain += 1;
      this.firstMet = Math.min(this.firstMet, at);
      return undecided;
    }
    open.set(question, this.openCount);
    this.openCount += 1;
    try {
      return await read();
    } finally {
      open.delete(question);
      this.openCount -= 1;
    }
  }

  // [what `read` answers, whether it came back to a question that was open before it began]: such an answer holds only
  // for that question, and is not kept.
  async restingOnOpen(read) {
    const outer = this.firstMet;
    const before = this.openCount;
    this.firstMet = Infinity;
    try {
      const answer = await read();
      return [answer, this.firstMet < before];
    } finally {
      this.firstMet = Math.min(outer, this.firstMet);
    }
  }

  // How the client `spec` reads the init it is given: `holders`, the objects whose writes change it; `sets`, what
  // names a method over it or in its place, { at, file, value (null: no one constant), fill (only for a caller that
  // names no method), absent (only for one that gives no init), needs (only for one that gives these members), dropped
  // (it names none where the caller's was) }; and `inner`, the clients it passes the init on to.
  async initUses(spec) {
    let uses = this.initUseCache.get(spec);
    if (uses) return uses;
    uses = await this.boundedInit(
      () => this.readInitUses(spec),
      (read) => ({ ...read, sets: [this.unreadSet(this.clientInits(spec)[0].k)] }),
    );
    this.initUseCache.set(spec, uses);
    return uses;
  }

  // What `walk` answers, or `cut` of that where it read more than MAX_INIT_STEPS or met a copy too deep to follow: what
  // it left unread may have done anything to the method, for every caller.
  async boundedInit(walk, cut) {
    const outer = this.initWalk;
    this.initWalk = { steps: 0, deepest: 0, deep: false, made: new Map(), met: [] };
    try {
      const read = await walk();
      return this.initWalk.deep || this.initWalk.steps > MAX_INIT_STEPS ? cut(read) : read;
    } finally {
      this.initWalk = outer;
    }
  }

  unreadSet(at) {
    return { ...this.setAt(at, null, false), may: true };
  }

  async readInitUses(spec) {
    const ts = this.ts;
    const property = spec.kind === "options" ? spec.methodProperty : "method";
    const uses = { property, holders: [], sets: [], inner: [], handed: [] };
    const use = (made) => {
      uses.holders.push(...made.holders);
      uses.sets.push(...made.sets);
    };
    const outer = this.makerArgs;
    try {
      for (const { fn, k, args, absent } of this.clientInits(spec)) {
        this.makerArgs = args;
        // What another maker's arguments made of a variable is not this one's.
        this.initWalk.made.clear();
        if (!absent) uses.holders.push(k);
        let requested = false;
        if (k.initializer) {
          const made = await this.defaultInit(k.initializer, k, property);
          use({ holders: made.holders, sets: made.sets.map((set) => ({ ...set, absent: true })) });
        }
        if (ts.isIdentifier(k.name)) use(await this.assignedInit(k, k, property));
        // Whatever `arguments` is handed to may write the init through it.
        const handed = await this.handedArguments(fn);
        if (handed) uses.sets.push(this.setAt(handed, null, false));
        const applyCall = async (call, takes) => {
          const read = await this.requestUse(call, k, spec, takes);
          if (!read) return false;
          if (await this.isPreflight(read.known?.call ?? call, read.made, k, spec)) return false;
          const { made, known } = read;
          const where = await this.reachedWhen(known?.call ?? call, fn, k, property);
          use(this.within(made, where));
          const passesInit = known && (!known.verb || known.verb === INSTANCE_REQUEST);
          if (passesInit && known.spec !== spec) uses.inner.push({ inner: known.spec, arg: this.initArgument(known.call, known.spec, known.verb), k, where });
          return true;
        };
        for (const call of this.fileFacts(fn.getSourceFile()).calls) {
          if (call.pos < fn.pos || call.end > fn.end) continue;
          await this.watchSent(call, fn, k, spec, uses);
          requested ||= await this.requestsItsUrl(call, k, fn, spec);
          await applyCall(call);
        }
        if (!requested && !spec.helper && (spec.kind === "call" || spec.kind === "method")) use(await this.otherSends(fn, k, spec, property, absent, applyCall));
        uses.sets.push(...(await this.secondSenders.setsOf(fn, k, spec, property)));
        if (absent && spec.defaultMethod !== "GET") uses.sets = uses.sets.filter((set) => set.value !== null || set.dropped);
      }
    } finally {
      this.makerArgs = outer;
    }
    return uses;
  }

  // A client may keep the init, or a copy of it, in an object or array it writes out, and send it from there:
  // `req.init`, `list[0]`, or a name taken from one. Adds to `uses` what a write reaches that through. Only the writes
  // count; how the init is read does not change.
  async watchSent(call, fn, k, spec, uses) {
    const ts = this.ts;
    const named = spec.kind === "call" || spec.kind === "method";
    const url = named ? fn.parameters[spec.urlArg] : k;
    let known = await this.requestIn(call);
    if (!known || known.spec === UNRESOLVED) {
      const through = await this.helperClientRequest(call, k, spec, (arg) => this.namesParam(arg, url));
      known = through?.known || (await this.packageRequest(call));
    }
    if (!known) return;
    const arg = this.initArgument(known.call, known.spec, known.verb);
    const sent = arg && unwrap(ts, arg);
    if (!sent || !(named ? await this.requestsItsUrl(call, k, fn, spec) : await this.requestsOwnUrl(known.call, known, url, spec))) return;
    const paths = [];
    for (const path of await this.memberWrites.pathsOf(sent)) {
      const { base } = path;
      const { node, parent } = parentThroughTransparent(ts, base);
      const kept = base.pos >= fn.pos && base.end <= fn.end && this.isConstDeclaration(parent) && parent.initializer === node;
      const held = kept ? this.writtenOut(base, path.keys) : null;
      if (!held) continue;
      const isInit = async (node) => ts.isIdentifier(node) && (await this.declsOf(node))[0] === k;
      if (ts.isObjectLiteralExpression(held)) {
        const spread = [];
        for (const p of held.properties) if (ts.isSpreadAssignment(p)) spread.push(await isInit(unwrap(ts, p.expression)));
        if (!spread.includes(true)) continue;
        uses.holders.push(held);
      } else if (!(await isInit(held))) continue;
      paths.push(path);
    }
    // `send(req)`: a function handed the object may write on what is in it.
    if (paths.length > 0) uses.handed.push(...(await this.memberWrites.handedWrites(sent, uses.property, paths)));
  }

  // What stands under `keys` in an object or array literal as written; null where that is not certain.
  writtenOut(literal, keys) {
    const ts = this.ts;
    let value = literal;
    for (const key of keys) {
      if (ts.isArrayLiteralExpression(value)) value = value.elements[Number(key)];
      else if (ts.isObjectLiteralExpression(value)) {
        const at = value.properties.findLastIndex((p) => p.name && nameText(ts, p.name) === key);
        const property = value.properties[at];
        if (!property || value.properties.slice(at + 1).some((p) => ts.isSpreadAssignment(p))) return null;
        value = ts.isShorthandPropertyAssignment(property) ? property.name : property.initializer;
      } else return null;
      if (!value) return null;
      value = unwrap(ts, value);
    }
    return value;
  }

  // Whether `call`, in the function `fn` of the client `spec`, is a request the scan reads that takes the client's
  // URL, or a part of it.
  async requestsItsUrl(call, k, fn, spec) {
    const url = fn.parameters[spec.urlArg];
    if (!url) return true;
    let known = await this.requestIn(call);
    if (!known || known.spec === UNRESOLVED) {
      if ((spec.kind === "call" || spec.kind === "method") && (await this.helperClientRequest(call, k, spec))) return true;
      known = await this.packageRequest(call);
    }
    if (!known) return false;
    if (this.forwardsArguments(call)) return true;
    const sent = await this.requestUrl(known.call, known.spec, known.verb);
    return Boolean(sent) && (await this.namesParam(sent.expr, url));
  }

  async namesParam(node, param) {
    return (await this.mentionedParams(node, new Set([param]), new Set(), new Set(), true)).size > 0;
  }

  // What a client whose function `fn` has no request of its URL that is read sends, as initCopy answers. A helper of
  // the program is read whatever stands around the URL it is handed (`applyCall`). A call of something outside the program
  // sends what it is handed: a copy of the init `k`, or an object written for it. Where no call that takes the URL is
  // read either way, what is sent is not known, save that a client with no parameter for an init has its configured
  // `default_method` to say.
  async otherSends(fn, k, spec, property, absent, applyCall) {
    const ts = this.ts;
    const url = fn.parameters[spec.urlArg];
    const copied = { holders: [], sets: [] };
    const written = [];
    let read = false;
    let first = null;
    const mentionsUrl = async (arg) => this.namesParam(arg, url);
    for (const call of this.fileFacts(fn.getSourceFile()).calls) {
      if (call.pos < fn.pos || call.end > fn.end) continue;
      let takesUrl = false;
      for (const arg of call.arguments) takesUrl ||= await mentionsUrl(arg);
      const callee = unwrap(ts, call.expression);
      const member = ts.isPropertyAccessExpression(callee) ? callee.name.text : null;
      if (!takesUrl || (member !== null && unwrap(ts, callee.expression).getText() === "console")) continue;
      first ||= call;
      if (await this.helperOf(call)) {
        if (await applyCall(call, mentionsUrl)) read = true;
        continue;
      }
      if (member === "sendBeacon") {
        written.push({ holders: [], sets: [this.setAt(call, "POST", false)], stated: true });
        continue;
      }
      for (const arg of call.arguments) {
        const copy = await this.initCopy(arg, k, property);
        if (copy) {
          copied.holders.push(...copy.holders);
          copied.sets.push(...copy.sets);
          read = true;
        } else if (ts.isObjectLiteralExpression(unwrap(ts, arg))) {
          const made = await this.writtenInit(arg, k, { property, named: "method" }, 0);
          if (made) written.push({ ...made, stated: Boolean(await this.literalMethod(arg, "method")) });
        }
      }
      if (absent && call.arguments.length === 1) read = true;
    }
    // An object with no method says what is sent only where no call is handed the init itself.
    for (const made of written.filter((each) => each.stated || !read)) {
      copied.holders.push(...made.holders);
      copied.sets.push(...made.sets);
    }
    read ||= written.length > 0;
    if (first && !read) copied.sets.push({ ...this.unreadSet(first), unsent: true });
    return copied;
  }

  async requestsTwice(fn) {
    let found = 0;
    for (const call of this.fileFacts(fn.getSourceFile()).calls) {
      if (call.pos < fn.pos || call.end > fn.end) continue;
      if ((await this.helperOf(call)) || (await this.requestIn(call)) || (await this.packageRequest(call))) found += 1;
    }
    return found > 1;
  }

  // What `call`, in the client `spec` whose init is `k`, does to its method: { made, as initCopy answers; known, the
  // request it is read as, null where only what its helper sends is known }. null where it says nothing.
  async requestUse(call, k, spec, takes) {
    let known = await this.requestIn(call);
    // Where a helper that passes a request on makes another, it is read whole, whatever stands around the URL.
    const url = (spec.kind === "call" || spec.kind === "method") && k.parent.parameters[spec.urlArg];
    const helper = url && known && known.spec !== UNRESOLVED ? await this.helperOf(call) : null;
    const passed = Boolean(helper) && (await this.requestsTwice(helper.fn));
    if (!known || known.spec === UNRESOLVED || passed) {
      const through = await this.helperClientRequest(call, k, spec, passed ? (arg) => this.namesParam(arg, url) : takes);
      if (through && !through.known) {
        const set = through.unread ? this.unreadSet(call) : this.setAt(call, through.sends, false);
        return { made: { holders: [], sets: [set] }, known: null };
      }
      if (through) known = through.known;
      else if (!passed) known = await this.packageRequest(call);
    }
    if (!known) return null;
    let made = await this.initUseOfCall(known.call, known, k, spec);
    // A helper's request with its URL that is no reading of its init may send anything.
    if (!made && spec.helper && (await this.sendsOwnUrl(known, k, spec))) made = { holders: [], sets: [this.unreadSet(call)] };
    return made ? { made, known } : null;
  }

  // What the client call `call`, inside the client `spec` whose init is `k`, does to the method, as initCopy answers:
  // for a copy of `k` passed to a URL that is not written out, or for a request of the client's URL with another init.
  // null for another request, and for an init that cannot be read. `cut` marks one not read to the end.
  async initUseOfCall(call, known, k, spec) {
    return this.boundedInit(
      () => this.readInitUseOfCall(call, known, k, spec),
      () => ({ holders: [], sets: [this.unreadSet(call)], cut: true }),
    );
  }

  async readInitUseOfCall(call, known, k, spec) {
    const property = spec.kind === "options" ? spec.methodProperty : "method";
    const arg = this.initArgument(call, known.spec, known.verb);
    // A helper's own default is the init wherever the client gives that helper none.
    const fallback = known.initDefault && (await this.defaultInit(known.initDefault, k, property));
    const names = fallback && fallback.holders.length + fallback.sets.length > 0;
    const none = !arg || isUndefinedValue(this.ts, unwrap(this.ts, arg));
    const copy = !none && (await this.initCopy(arg, k, property));
    if (copy) {
      if (await this.requestsFixedUrl(call, known.spec, known.verb)) return null;
      if (!names || k.initializer || !(await this.mayGiveNone(arg, k))) return copy;
      return { holders: [...copy.holders, ...fallback.holders], sets: [...copy.sets, ...fallback.sets.map((set) => ({ ...set, absent: true }))] };
    }
    // `send(...arguments)` gives the helper what the client was given.
    if (names && this.forwardsArguments(call)) return { holders: fallback.holders, sets: fallback.sets.map((set) => ({ ...set, absent: true })) };
    const own = spec.kind === "call" || spec.kind === "method" ? k.parent.parameters[spec.urlArg] : k;
    if (!(await this.requestsOwnUrl(call, known, own, spec))) return null;
    return names && none ? fallback : this.newInit(call, known, arg, k, property);
  }

  forwardsArguments(call) {
    const [first, second] = call.arguments;
    return Boolean(first && !second && this.ts.isSpreadElement(first) && this.ts.isIdentifier(first.expression) && first.expression.text === "arguments");
  }

  // What a parameter's default puts in the init `k`, as initCopy answers.
  async defaultInit(expr, k, property) {
    const made = await this.initCopy(expr, k, property);
    if (made) return made;
    const written = await this.literalMethod(expr, property);
    if (written) return { holders: [], sets: [written] };
    // A default kept elsewhere, or made by a call or a spread, is asked what a spread of it would be. Of an object
    // written here only its spreads are. What the client writes on its own init is read where it writes it.
    const ts = this.ts;
    const literal = unwrap(ts, expr);
    const spread = ts.isObjectLiteralExpression(literal) ? literal.properties.filter((p) => ts.isSpreadAssignment(p)).map((p) => p.expression) : [expr];
    const sets = [];
    for (const from of spread) {
      const may = await this.spreadMayDefine(from, property, this.makerArgs, 0);
      const own = may.write?.at;
      if (!may || (own && own.getSourceFile() === k.getSourceFile() && own.pos >= k.parent.pos && own.end <= k.parent.end)) continue;
      const method = may.write ? null : await this.spreadMethod(from, property);
      sets.push({ ...this.setAt(expr, method, false), may: method === null });
    }
    return { holders: [], sets };
  }

  async sendsOwnUrl(known, k, spec) {
    const url = await this.requestUrl(known.call, known.spec, known.verb);
    return Boolean(url) && (await this.carriesUrl(url.expr, url.env, k.parent.parameters[spec.urlArg], spec.basePath));
  }

  // Whether a call requests the URL the client `spec` is given, after its base path or a prefix no text gives, with at
  // most a query added.
  async requestsOwnUrl(call, known, param, spec) {
    const url = await this.requestUrl(call, known.spec, known.verb);
    if (!url) return false;
    const ctx = this.newContext({ propFlow: false, record: false });
    ctx.destructuredParams = true;
    ctx.ownUrl = new Set([param]);
    // `new URL(url, origin)` requests the URL it is handed.
    const variants = await this.evalExpr(await this.urlOperand(url.expr), url.env, ctx, 0);
    const own = (variant) => {
      const parts = compress(variant.parts);
      const at = parts.findIndex((part) => part.param && part.param === param && (part.propPath || []).join(".") === this.urlPath(spec, param));
      if (at < 0 || (at < parts.length - 1 && !addsNoPath(parts[at + 1]))) return false;
      const text = parts.slice(0, at).map((part) => part.text || "").join("");
      return text === "" || (known.spec.basePath || "") + text === spec.basePath || this.isOrigin(text);
    };
    return variants.length > 0 && variants.every(own);
  }

  // initCopy of a request made with an init that is no copy of `k`: the method it names for every caller, the
  // caller's own, or none. null when the init cannot be read.
  async newInit(call, known, arg, k, property) {
    const { spec: inner, verb } = known;
    const sends = (method) => ({ holders: [], sets: [this.setAt(call, method, false)] });
    // `api[init.method](url)` sends the caller's method, so the key is read as a method an init names.
    if (verb === UNREAD_MEMBER) return { holders: [], sets: await this.methodSets(call, unwrap(this.ts, call.expression).argumentExpression, k, property) };
    if (verb && verb !== INSTANCE_REQUEST) return sends(INSTANCE_VERBS.get(verb));
    if (call.arguments.some((a) => this.ts.isSpreadElement(a))) return null;
    if (inner.kind !== "instance" && inner.kind !== "options" && inner.initArg === null) return sends(inner.defaultMethod);
    const named = inner.kind === "options" ? inner.methodProperty : "method";
    if (named === null) return null;
    if (!arg) return { holders: [], sets: [this.droppedAt(call, true)] };
    if (inner.helper && this.wraps(arg, k)) return { holders: [], sets: [this.unreadSet(call)] };
    return this.writtenInit(arg, k, { property, named }, 0);
  }

  // Whether the literal `expr` holds the init `k` as a member, as `{ init }`.
  wraps(expr, k) {
    const ts = this.ts;
    const literal = unwrap(ts, expr);
    if (!ts.isObjectLiteralExpression(literal) || !ts.isIdentifier(k.name)) return false;
    return literal.properties.some((p) => {
      const value = ts.isShorthandPropertyAssignment(p) ? p.name : ts.isPropertyAssignment(p) ? unwrap(ts, p.initializer) : null;
      return Boolean(value) && ts.isIdentifier(value) && value.text === k.name.text;
    });
  }

  // Whether boundedInit's walk has read as much as it may; the walk that asks then stops.
  outOfInitSteps() {
    return this.initWalk !== null && ++this.initWalk.steps > MAX_INIT_STEPS;
  }

  // Whether `depth` is more links than a copy is followed through. null from such a reading would say the value is no
  // copy, so boundedInit's walk is marked and cuts its answer.
  tooDeep(depth) {
    const walk = this.initWalk;
    if (walk) walk.deepest = Math.max(walk.deepest, depth);
    if (depth <= MAX_COPY_LINKS) return false;
    if (walk) walk.deep = true;
    return true;
  }

  // The links followed once a variable gives `value`: a name handed on is one, and what copies counts where it is read.
  handedLinks(value, depth) {
    return this.ts.isIdentifier(this.unawaited(value)) ? depth + 1 : depth;
  }

  // Notes that the walk came to a variable or helper whose values are being read, or began to read one's.
  meets(x) {
    this.initWalk?.met.push(x);
  }

  // What `read` makes of the variable `d`, kept for the walk over a client: a variable assigned many times from another
  // is otherwise read once for every path to it. `seen`: the variables and helpers whose values are being read on the
  // way here. A reading that met one of those, or a question open before it, holds only here, and a kept one is taken
  // only where nothing it read is on the way. `depth`: the links followed to `d`; a kept reading counts those it went
  // on from there, so the bound does not depend on which way to `d` was read first. null where the reading is, or where
  // the walk has read too much.
  async perVariable(d, key, seen, depth, read) {
    const walk = this.initWalk;
    if (!walk) return read();
    let byKey = walk.made.get(d);
    if (!byKey) walk.made.set(d, (byKey = new Map()));
    let kept = byKey.get(key);
    const onTheWay = (entry) => entry.read.some((x) => seen.has(x));
    if (kept && !onTheWay(kept)) {
      walk.met.push(...kept.read);
      if (this.tooDeep(depth + kept.links)) return null;
    } else {
      const start = walk.met.length;
      const deepest = walk.deepest;
      walk.deepest = depth;
      const [made, rests] = await this.restingOnOpen(read);
      kept = { made, read: [...new Set([d, ...walk.met.slice(start)])], links: walk.deepest - depth };
      walk.deepest = Math.max(deepest, walk.deepest);
      if (!rests && !onTheWay(kept)) byKey.set(key, kept);
    }
    const { made } = kept;
    if (!made) return null;
    walk.steps += made.sets.length;
    return walk.steps > MAX_INIT_STEPS ? null : { holders: [...made.holders], sets: [...made.sets] };
  }

  // The set of an init that names no method where the caller's was. `whole`: none of the caller's init is passed on.
  droppedAt(at, whole = false) {
    return { ...this.setAt(at, null, false), dropped: true, whole };
  }

  // newInit of the value `expr`: a literal or a const that holds one, a branch of either, or what a one-return helper
  // makes of the init. `names.property` is the member of `k` the client reads, `names.named` the one the request reads.
  async writtenInit(expr, k, names, depth) {
    const ts = this.ts;
    const e = this.unawaited(expr);
    if (this.tooDeep(depth) || this.outOfInitSteps()) return null;
    if (this.givesNothing(e)) return { holders: [], sets: [this.droppedAt(e, true)] };
    const out = { holders: [], sets: [] };
    const add = (made) => {
      out.holders.push(...made.holders);
      out.sets.push(...made.sets);
    };
    const choices = choicesOf(ts, e);
    if (choices) {
      for (const { value, when, falsy } of choices) {
        const made = falsy ? { holders: [], sets: [{ ...this.droppedAt(value, true), may: true }] } : await this.writtenInit(value, k, names, depth + 1);
        if (!made) return null;
        add(this.within(made, await this.givenWhen(when, k, names.property)));
      }
      return out;
    }
    const fresh = { named: names.named, at: e };
    if (ts.isObjectLiteralExpression(e)) {
      const made = await this.copiedInit(this.initItems(e), k, names.property, depth, new Set(), fresh);
      if (made) made.holders.push(e);
      return made;
    }
    if (ts.isCallExpression(e) && this.isObjectAssign(e)) {
      return this.copiedInit(this.assignItems(e), k, names.property, depth, new Set(), fresh);
    }
    if (ts.isIdentifier(e)) {
      const d = (await this.declsOf(await this.handedOn(e)))[0];
      const rest = d && (await this.restTaken(d, e, names.property));
      const from = rest?.holder && (await this.givenTo(rest.holder));
      if (from) return this.restInit(d, from, rest.takes, k, names, depth);
      return d && ts.isVariableDeclaration(d) && ts.isIdentifier(d.name) ? this.localInit(d, k, names, depth) : null;
    }
    if (!ts.isCallExpression(e)) return null;
    const helper = await this.oneReturn(e);
    for (const [i, arg] of helper ? e.arguments.entries() : []) {
      const param = helper.fn.parameters[i];
      const given = param && (await this.initCopy(arg, k, names.property, depth + 1));
      if (!given) continue;
      const made = await this.writtenInit(helper.returned, param, names, depth + 1);
      return made && { holders: [param, ...given.holders, ...made.holders], sets: [...given.sets, ...made.sets] };
    }
    return null;
  }

  // What the object a pattern takes apart is, as it is written: a variable's initializer, and for a parameter, or a
  // variable made of one, what the client's maker is given. A parameter's default says nothing of what it is given, so
  // null for any other parameter.
  async givenTo(holder) {
    const ts = this.ts;
    let param = holder;
    if (!ts.isParameter(holder)) {
      const from = holder.initializer && unwrap(ts, holder.initializer);
      param = from && ts.isIdentifier(from) ? (await this.declsOf(from))[0] : null;
      if (!this.makerArgs.has(param)) return holder.initializer || null;
    }
    if ((await this.assignmentsOf(param)).length > 0) return null;
    return this.makerArgs.get(param)?.expr || null;
  }

  // writtenInit of the `...rest` `d` of the object `from`, which is no copy of the init, `takes` as restOf answers:
  // what that object holds, less the method the pattern takes, under the writes made on the rest.
  async restInit(d, from, takes, k, names, depth) {
    if (this.tooDeep(depth) || this.outOfInitSteps()) return null;
    const made = await this.writtenInit(from, k, names, depth + 1);
    if (!made) return null;
    const sets = takes ? [{ ...this.setAt(takes, null, false), dropped: true }] : made.sets;
    return this.underOwnWrites({ holders: [...made.holders, d], sets }, d, k, names);
  }

  // writtenInit of the variable `d`: its initializer, and the writes of the method made on that object, or, when it is
  // assigned again, any value assigned to it. null when one of them cannot be read, and for a write under a key that
  // cannot be.
  async localInit(d, k, names, depth) {
    const key = `local ${k.pos} ${k.getSourceFile().fileName} ${names.property} ${names.named}`;
    return this.perVariable(d, key, this.spreading, depth, async () => {
      const outer = this.spreading.has(d);
      this.spreading.add(d);
      try {
        return await this.readLocalInit(d, k, names, depth);
      } finally {
        if (!outer) this.spreading.delete(d);
      }
    });
  }

  async readLocalInit(d, k, names, depth) {
    const ts = this.ts;
    const assigned = await this.assignmentsOf(d);
    if (assigned.length > 0) {
      const out = { holders: [], sets: [] };
      for (const { at, value: plain, pattern } of [...(d.initializer ? [{ at: d, value: d.initializer }] : []), ...assigned]) {
        const value = pattern ? this.assignedElement(at) : plain;
        const made = value && (await this.writtenInit(value, k, names, this.handedLinks(value, depth)));
        if (!made) return null;
        const reached = this.within(made, await this.reachedWhen(at, k.parent, k, names.property));
        out.holders.push(...reached.holders);
        out.sets.push(...reached.sets);
      }
      return { holders: [...new Set(out.holders)], sets: out.sets };
    }
    if (!d.initializer) return null;
    const made = await this.writtenInit(d.initializer, k, names, this.handedLinks(d.initializer, depth));
    const literal = unwrap(ts, d.initializer);
    if (!made || !ts.isObjectLiteralExpression(literal)) return made;
    return this.underOwnWrites(made, literal, k, names);
  }

  // What `made` of the object `object`, a literal or a rest, becomes under the writes of the method on that object.
  // null for a write under a key that cannot be read.
  async underOwnWrites(made, object, k, names) {
    const writes = [];
    for (const w of this.fileFacts(object.getSourceFile()).memberWrites) {
      if ((w.member !== null && w.member !== names.named) || !(await this.memberWrites.holdersOf(w.object)).includes(object)) continue;
      if (w.member === null && !(await this.writeMayName(w.at, names.named))) continue;
      // What a key that cannot be read removes is one member or another; what it writes may be anything.
      if (w.member === null && !this.memberWrites.removes(w.at)) return null;
      writes.push(w);
    }
    // With no write of its own the literal stays a holder, and `findWrite` reads the writes of what it is handed to.
    if (writes.length === 0) return made;
    made.holders = made.holders.filter((holder) => holder !== object);
    for (const w of writes) w.own = await this.writtenMethodKept(w);
    made.sets = await this.overwritten(made.sets, writes, k, names.property);
    return made;
  }

  // Whether the write at `at` is made on every run of its function for a caller that names a method: a statement of its
  // body, or the only one of an `if` that asks for that method.
  async alwaysWhenNamed(at, k, property) {
    const ts = this.ts;
    let statement = at;
    while (statement.parent && !ts.isExpressionStatement(statement)) statement = statement.parent;
    if (ts.isBlock(statement.parent) && statement.parent.statements.length === 1) statement = statement.parent;
    const up = statement.parent;
    if (ts.isBlock(up)) return ts.isFunctionLike(up.parent);
    return ts.isIfStatement(up) && up.thenStatement === statement && (await this.givenMethod(unwrap(ts, up.expression), k, property)) !== undefined;
  }

  // Whether a `HEAD` or `OPTIONS` request is a preflight: the client does not return it, and makes another request
  // with its init.
  async isPreflight(call, made, k, spec) {
    const probes = (use) => use.sets.length === 1 && !use.sets[0].fill && PROBE_METHODS.has(use.sets[0].value);
    if (!probes(made) || (await this.isReturned(call))) return false;
    const fn = k.parent;
    for (const other of this.fileFacts(fn.getSourceFile()).calls) {
      if (other.pos < fn.pos || other.end > fn.end || other === call) continue;
      const read = await this.requestUse(other, k, spec);
      // What a walk cut short sends proves no other request.
      if (read && read.known?.call !== call && !read.made.cut && !probes(read.made)) return true;
    }
    return false;
  }

  // Whether what `call` gives is what its function returns: as it is, awaited, chosen, chained on, or through the
  // variables it is put in.
  async isReturned(call) {
    const ts = this.ts;
    const fn = this.enclosingFunction(call);
    const held = new Set(); // the variables it is put in
    const values = [call];
    for (const value of values) {
      for (let node = value, up = node.parent; node !== fn; node = up, up = up.parent) {
        if (ts.isReturnStatement(up) || (up === fn && ts.isArrowFunction(fn) && fn.body === node)) return true;
        // `.then(…)` of the response.
        if (ts.isPropertyAccessExpression(up) && ["then", "catch", "finally"].includes(up.name.text) && ts.isCallExpression(up.parent)) {
          up = up.parent;
          continue;
        }
        let name = null;
        if (ts.isVariableDeclaration(up) && up.initializer === node) name = up.name;
        else if (ts.isBinaryExpression(up) && up.right === node && up.operatorToken.kind === ts.SyntaxKind.EqualsToken) name = unwrap(ts, up.left);
        const d = name && ts.isIdentifier(name) ? (await this.declsOf(name))[0] : null;
        if (d && !held.has(d)) {
          held.add(d);
          values.push(...(await this.readsOf(d, fn)));
        }
        if (!givesValue(ts, up, node)) break;
      }
    }
    return false;
  }

  // The identifiers in `fn` that read the variable `d`.
  async readsOf(d, fn) {
    const ts = this.ts;
    const named = [];
    walkNodes(ts, fn, (n) => {
      if (ts.isIdentifier(n) && n !== d.name && n.text === d.name.text && !isWriteTarget(ts, n)) named.push(n);
      return true;
    });
    const out = [];
    for (const id of named) if ((await this.declsOf(id))[0] === d) out.push(id);
    return out;
  }

  // The first use of the `arguments` of `fn` that hands them on whole, other than to forward them: to `apply`, or
  // spread into a client call.
  async handedArguments(fn) {
    const ts = this.ts;
    const uses = [];
    walkNodes(ts, ts.bodyOf(fn), (n) => {
      if (ts.isFunctionLike(n) && !ts.isArrowFunction(n)) return false;
      if (!ts.isIdentifier(n) || n.text !== "arguments") return true;
      const p = n.parent;
      if (!(ts.isPropertyAccessExpression(p) || ts.isElementAccessExpression(p) || ts.isPropertyAssignment(p))) uses.push(p);
      return true;
    });
    for (const use of uses) {
      if (ts.isCallExpression(use) && ts.isPropertyAccessExpression(use.expression) && use.expression.name.text === "apply") continue;
      const known = ts.isSpreadElement(use) && ts.isCallExpression(use.parent) && (await this.requestIn(use.parent));
      if (!known || known.spec === UNRESOLVED) return use;
    }
    return null;
  }

  // What stands between `fn` and `node`: the conditions of the `if`s, ternaries, `&&`s and `||`s around it and of the
  // `if`s before it that leave, each { condition, holds }; { clause } for a `switch` clause around it; and a null
  // `condition` for what no reading of one decides. `earlier`: with those `if`s before it, each of which says only what
  // does not hold.
  conditionsAbove(node, fn, earlier = true) {
    const ts = this.ts;
    const K = ts.SyntaxKind;
    const out = [];
    const test = (condition, holds) => out.push({ condition, holds });
    for (let at = node; at.parent && at !== fn; at = at.parent) {
      const up = at.parent;
      const op = ts.isBinaryExpression(up) && at === up.right ? up.operatorToken.kind : null;
      if (ts.isIfStatement(up) && at !== up.expression) test(up.expression, at === up.thenStatement);
      else if (ts.isConditionalExpression(up) && at !== up.condition) test(up.condition, at === up.whenTrue);
      else if (op === K.AmpersandAmpersandToken || op === K.BarBarToken) test(up.left, op === K.AmpersandAmpersandToken);
      else if (op === K.QuestionQuestionToken || ts.isCatchClause(at)) test(null, true);
      else if (ts.isCaseOrDefaultClause(at)) out.push({ clause: at, condition: null, holds: true });
      // A function declaration is hoisted: what returns above it in its block does not keep it from being called.
      if (earlier && !ts.isFunctionDeclaration(at) && (ts.isBlock(up) || ts.isCaseOrDefaultClause(up))) {
        for (const before of this.leavingIfs(up)) {
          if (at !== up.expression && before.pos >= at.pos) break;
          test(before.expression, !this.leaves(before.thenStatement));
        }
      }
    }
    return out;
  }

  // The `if`s of a block or a `switch` clause that leave it by one branch, in order. Kept: every write in a block asks for them, and a
  // block may hold tens of thousands of statements.
  leavingIfs(block) {
    let found = this.leavingIfCache.get(block);
    if (!found) {
      found = block.statements.filter((s) => this.ts.isIfStatement(s) && this.leaves(s.thenStatement) !== this.leaves(s.elseStatement));
      this.leavingIfCache.set(block, found);
    }
    return found;
  }

  // What an init must be for `node` of the client function `fn` to be reached, read from conditionsAbove: { absent }
  // (only when the caller gives none), { fill } (only when it names no method), { needs } (only when it gives these
  // members) and { tests } of its method.
  async reachedWhen(node, fn, k, property) {
    const above = this.conditionsAbove(node, fn);
    const out = await this.givenWhen(above.filter((test) => test.condition).map((test) => [test.condition, test.holds]), k, property);
    out.at = node;
    out.tests.push(...above.filter((test) => test.clause).map((test) => this.clauseTest(test.clause, k)));
    return out;
  }

  // What the value a `switch` is on must be for `clause` to run: one of its own labels or of those that run on into it
  // (`holds`), or, for the `default`, none of the other labels.
  clauseTest(clause, k) {
    const ts = this.ts;
    const { clauses } = clause.parent;
    const ends = (statement) => this.leaves(statement);
    const reached = [clause];
    for (let i = clauses.indexOf(clause) - 1; i >= 0 && !clauses[i].statements.some(ends); i -= 1) reached.push(clauses[i]);
    const holds = !reached.some((c) => ts.isDefaultClause(c));
    const labels = (holds ? reached : clauses.filter((c) => ts.isCaseClause(c) && !reached.includes(c))).map((c) => unwrap(ts, c.expression));
    return { on: clause.parent.parent.expression, labels, holds, k };
  }

  // The caller's method as `expr` gives it for `caller` (callerOf): a text, undefined where `expr` then gives none, or
  // null where `expr` is not known to be read from the method.
  async methodSeen(expr, k, property, caller, depth = 0) {
    return this.asking(expr, `seen ${k.pos} ${property} ${caller.spelled}`, null, () => this.readMethodSeen(expr, k, property, caller, depth));
  }

  async readMethodSeen(expr, k, property, caller, depth) {
    const ts = this.ts;
    const K = ts.SyntaxKind;
    if (depth > MAX_COPY_HOPS) return null;
    const e = unwrap(ts, expr);
    const seen = (x) => this.methodSeen(x, k, property, caller, depth + 1);
    const given = await this.givenMethod(e, k, property);
    if (given !== undefined) {
      // A destructured `method` is read where its pattern stands, and is another value once assigned.
      const d = ts.isIdentifier(e) ? (await this.declsOf(e))[0] : null;
      if (d && (await this.assignmentsOf(d)).some((write) => !write.pattern || ts.isBindingElement(d))) return null;
      const held = await this.methodAt(d && ts.isBindingElement(d) ? d : e, k, property, caller);
      return held === undefined && given ? seen(given) : held;
    }
    // Another member of the init: nothing where the caller lacks it and no write gives it.
    const name = await this.memberReadBy(e);
    const taken = name === null || name === property ? undefined : await this.givenMethod(e, k, name);
    if (taken !== undefined) {
      // A destructured member that is assigned again is another value.
      const d = ts.isIdentifier(e) ? (await this.declsOf(e))[0] : null;
      if (d && (await this.assignmentsOf(d)).some((write) => !write.pattern || ts.isBindingElement(d))) return null;
      if (!(await this.lacksGiven(name, k, caller, e))) return null;
      return taken ? seen(taken) : undefined;
    }
    const copied = ts.isPropertyAccessExpression(e) ? await this.copiedMember(e) : null;
    if (copied) return seen(copied);
    if (ts.isStringLiteralLike(e)) return e.text;
    if (ts.isPropertyAccessExpression(e)) {
      const key = await this.constantKey(e);
      return key === UNKNOWN_KEY ? null : key;
    }
    if (ts.isConditionalExpression(e)) {
      const holds = await this.decides(e.condition, k, property, caller);
      if (holds !== null) return seen(holds ? e.whenTrue : e.whenFalse);
      const [first, second] = [await seen(e.whenTrue), await seen(e.whenFalse)];
      return first === second ? first : null;
    }
    if (ts.isBinaryExpression(e) && [K.BarBarToken, K.QuestionQuestionToken].includes(e.operatorToken.kind)) {
      const left = await seen(e.left);
      return left === null || left ? left : seen(e.right);
    }
    if (ts.isIdentifier(e)) {
      const test = await this.constValueOf(e);
      return test ? seen(test) : null;
    }
    const callee = ts.isCallExpression(e) && e.arguments.length === 0 ? unwrap(ts, e.expression) : null;
    if (!callee || !ts.isPropertyAccessExpression(callee) || !["toUpperCase", "toLowerCase"].includes(callee.name.text)) return null;
    const value = await seen(callee.expression);
    if (value === undefined) return callee.questionDotToken ? undefined : null;
    return value === null ? null : value[callee.name.text]();
  }

  // What the object `access` reads was made to hold there, as `init.body` for `rest.body`: `access` of a literal that
  // spells its members, through consts and `...rest`s, where nothing writes that member; else null.
  async copiedMember(access) {
    const ts = this.ts;
    const name = access.name.text;
    const holders = [];
    let object = unwrap(ts, access.expression);
    while (ts.isIdentifier(object) && holders.length < MAX_COPY_HOPS) {
      const d = (await this.declsOf(object))[0];
      const rest = d && (await this.restTaken(d, object, name));
      const from = rest?.holder && !rest.takes ? rest.holder : d && this.isConstDeclaration(d) && ts.isIdentifier(d.name) ? d : null;
      if (!from?.initializer) return null;
      holders.push(d);
      object = unwrap(ts, from.initializer);
    }
    // A spread, or a key nobody can read, may give the member again.
    if (!ts.isObjectLiteralExpression(object) || object.properties.some((p) => !p.name || nameText(ts, p.name) === null)) return null;
    const prop = object.properties.findLast((p) => nameText(ts, p.name) === name);
    if (!prop || (await this.memberWrites.findWrite([...holders, object], name))) return null;
    return ts.isPropertyAssignment(prop) ? prop.initializer : ts.isShorthandPropertyAssignment(prop) ? prop.name : null;
  }

  // The member that `e` reads, as a property access or an element of a binding pattern; null for anything else.
  async memberReadBy(e) {
    const ts = this.ts;
    if (ts.isPropertyAccessExpression(e)) return e.name.text;
    const d = ts.isIdentifier(e) ? (await this.declsOf(e))[0] : null;
    if (d && ts.isVariableDeclaration(d)) return (await this.takenByAssignment(d, e))?.key ?? null;
    return d && ts.isBindingElement(d) ? nameText(ts, d.propertyName || d.name) : null;
  }

  // Whether the init `k` of `caller` has no member `name` where `at` reads it, and the client gives it none by then.
  async lacksGiven(name, k, caller, at) {
    return this.memberWrites.lacksOne([name], [k], caller.lacks, at);
  }

  // Whether `write` stands after `at`, both in the function that takes a client's init itself, so that a read at `at`
  // never sees it. A write or a read in another function may run at any time.
  async standsAfter(write, at) {
    const fn = this.enclosingFunction(at);
    const own = this.allClientInits().find((each) => each.fn === fn);
    return Boolean(own) && isWithin(write.at, fn) && (await this.precedes(write, at, own.k)) === false;
  }

  allClientInits() {
    this.everyClientInit ||= [...new Set(this.clientByDecl.values())].flatMap((spec) => this.clientInits(spec));
    return this.everyClientInit;
  }

  // The initializer of the const `id` names; null where it names no const variable of its own.
  async constValueOf(id) {
    const d = (await this.declsOf(id))[0];
    return d && this.isConstDeclaration(d) && this.ts.isIdentifier(d.name) && d.initializer ? d.initializer : null;
  }

  // `!`, `&&` and `||` of what `truth` answers (null: not decided); undefined for any other expression.
  async logical(e, truth) {
    const ts = this.ts;
    const K = ts.SyntaxKind;
    if (ts.isPrefixUnaryExpression(e) && e.operator === K.ExclamationToken) {
      const inner = await truth(e.operand);
      return inner === null ? null : !inner;
    }
    const op = ts.isBinaryExpression(e) ? e.operatorToken.kind : null;
    if (op !== K.AmpersandAmpersandToken && op !== K.BarBarToken) return undefined;
    const sides = [await truth(e.left), await truth(e.right)];
    // `&&` fails on either side and `||` holds on either.
    const decisive = op === K.BarBarToken;
    if (sides.includes(decisive)) return decisive;
    return sides.includes(null) ? null : !decisive;
  }

  // Whether `condition` holds for `caller`; null where that does not decide it.
  async decides(condition, k, property, caller, depth = 0) {
    return this.asking(condition, `holds ${k.pos} ${property} ${caller.spelled}`, null, () => this.readDecides(condition, k, property, caller, depth));
  }

  async readDecides(condition, k, property, caller, depth) {
    const ts = this.ts;
    const K = ts.SyntaxKind;
    if (depth > MAX_COPY_HOPS) return null;
    const e = unwrap(ts, condition);
    const truth = (x) => this.decides(x, k, property, caller, depth + 1);
    const read = (x) => this.methodSeen(x, k, property, caller);
    const joined = await this.logical(e, truth);
    if (joined !== undefined) return joined;
    const callee = ts.isCallExpression(e) ? unwrap(ts, e.expression) : null;
    if (callee && e.arguments.length === 1 && ts.isPropertyAccessExpression(callee) && callee.name.text === "includes") {
      const texts = await this.listedTexts(callee.expression);
      const value = texts && (await read(e.arguments[0]));
      return !texts || value === null ? null : texts.includes(value);
    }
    const op = ts.isBinaryExpression(e) ? e.operatorToken.kind : null;
    // What is not there is no instance of anything, and no member of the init.
    if (op === K.InstanceOfKeyword) return (await read(e.left)) === undefined ? false : null;
    if (op === K.InKeyword) {
      const name = ts.isStringLiteralLike(e.left) && e.left.text !== property ? e.left.text : null;
      return name !== null && (await this.isInit(e.right, k, name)) && (await this.lacksGiven(name, k, caller, e)) ? false : null;
    }
    const equal = op === K.EqualsEqualsEqualsToken || op === K.EqualsEqualsToken;
    if (equal || op === K.ExclamationEqualsEqualsToken || op === K.ExclamationEqualsToken) {
      const literal = [e.right, e.left].map((x) => unwrap(ts, x)).find((x) => ts.isStringLiteralLike(x));
      const typed = [e.right, e.left].map((x) => unwrap(ts, x)).find((x) => ts.isTypeOfExpression(x));
      if (literal && typed) {
        const value = await read(typed.expression);
        // A method that is there is a string.
        return value === null ? null : ((value === undefined ? "undefined" : "string") === literal.text) === equal;
      }
      // Each side a string or nothing: a written one, or a constant that holds one, as `Method.GET`.
      const sides = [await read(e.left), await read(e.right)];
      if (!sides.includes(null) && sides.some((side) => typeof side === "string")) return (sides[0] === sides[1]) === equal;
      const there = this.presenceTest(e);
      if (!there || ts.isTypeOfExpression(unwrap(ts, e.left)) || ts.isTypeOfExpression(unwrap(ts, e.right))) return null;
      const value = await read(there.of);
      return value === null ? null : (value !== undefined) === there.given;
    }
    // The init itself, where the client never assigns it.
    if (caller.given && ts.isIdentifier(e) && (await this.declsOf(e))[0] === k && (await this.assignmentsOf(k)).length === 0) return true;
    // `if (init.method)`, and `method` under any other test of its truth.
    const value = await read(e);
    if (value !== null) return Boolean(value);
    const test = ts.isIdentifier(e) ? await this.constValueOf(e) : null;
    return test ? truth(test) : null;
  }

  // The strings of the list `expr` holds; null where it is no list of strings, or one the program changes later.
  async listedTexts(expr) {
    const ts = this.ts;
    const list = unwrap(ts, expr);
    const held = ts.isIdentifier(list) ? await this.heldValue(list) : list;
    const array = held && unwrap(ts, held);
    if (!array || !ts.isArrayLiteralExpression(array) || !array.elements.every((x) => ts.isStringLiteralLike(x))) return null;
    if (ts.isIdentifier(list) && (await this.isChangedList(list))) return null;
    return array.elements.map((x) => x.text);
  }

  // Whether the array `id` names has its elements written, under any name of it in the files that write them.
  async isChangedList(id) {
    const ts = this.ts;
    const d = (await this.declsOf(id))[0];
    if (!d || !ts.isIdentifier(d.name)) return false;
    const writers = ["push", "pop", "shift", "unshift", "splice", "sort", "reverse", "fill", "copyWithin"];
    const uses = [];
    for (const sf of new Set([d.getSourceFile(), id.getSourceFile()])) {
      walkNodes(ts, sf, (node) => {
        const at = ts.isPropertyAccessExpression(node) || ts.isElementAccessExpression(node) ? unwrap(ts, node.expression) : null;
        if (!at || !ts.isIdentifier(at)) return;
        const changes = this.isWriteTarget(node) || (ts.isPropertyAccessExpression(node) && writers.includes(node.name.text) && ts.isCallExpression(node.parent) && node.parent.expression === node);
        if (changes) uses.push(at);
      });
    }
    for (const use of uses) if ((await this.declsOf(use))[0] === d) return true;
    return false;
  }

  // Whether `test`, one reachedWhen gives, holds for `caller`; null where that does not decide it.
  async testHolds(test, property, caller) {
    if (test.condition) {
      const holds = await this.decides(test.condition, test.k, property, caller);
      return holds === null ? null : holds === test.holds;
    }
    const read = (x) => this.methodSeen(x, test.k, property, caller);
    const value = await read(test.on);
    if (value === null) return null;
    const labels = [];
    for (const label of test.labels) labels.push(await read(label));
    return labels.every((label) => typeof label === "string") ? labels.includes(value) === test.holds : null;
  }

  // Whether one of `tests` keeps `caller` from what stands under it. A `mustRead` one does also where nothing decides it.
  async ruledOut(tests, property, caller) {
    for (const test of tests) {
      const holds = await this.testHolds(test, property, caller);
      if (holds === false || (holds === null && test.mustRead)) return true;
    }
    return false;
  }

  // The method the init `k` holds where `at` reads it, for `caller`: its own, after each write of it the client may
  // have made by then; null where that is not known.
  async methodAt(at, k, property, caller) {
    let byCaller = this.methodsAt.get(at);
    if (!byCaller) this.methodsAt.set(at, (byCaller = new Map()));
    const key = `${k.pos}:${property}`;
    let found = byCaller.get(key);
    if (!found) byCaller.set(key, (found = new WeakMap()));
    if (found.has(caller)) return found.get(caller);
    // A write whose condition reads, through a `const` declared below it, what the write decides comes back here.
    found.set(caller, null);
    let held = caller.spelled;
    // The writes that have no place in that order.
    const whenever = [];
    for (const write of await this.initWrites(k, property)) {
      const before = await this.precedes(write, at, k);
      if (before === null) whenever.push(write);
      if (!before) continue;
      const runs = await this.runsFor(write, at, k, property, caller);
      if (runs === false) continue;
      const next = await this.methodWritten(write, k, property, caller, held);
      held = runs || next === held ? next : null;
    }
    // A fill leaves a method that is there, however often and whenever it runs.
    if (whenever.some((write) => !(write.fill && held))) held = null;
    found.set(caller, held);
    return held;
  }

  // The writes of the method of the init `k`, in the order they stand: assignments of `k` itself (`whole`), and writes
  // of the member on it, under any name and in any function it is handed to.
  async initWrites(k, property) {
    let byProperty = this.initWriteCache.get(k);
    if (!byProperty) this.initWriteCache.set(k, (byProperty = new Map()));
    let found = byProperty.get(property);
    if (found) return found;
    const assigned = this.ts.isIdentifier(k.name) ? await this.assignmentsOf(k) : [];
    const every = [];
    await this.memberWrites.findWrite([k], property, { every });
    const members = new Map(every.map((write) => [write.at, write]));
    found = [...assigned.map((write) => ({ ...write, whole: true })), ...members.values()].sort((a, b) => a.at.pos - b.at.pos);
    byProperty.set(property, found);
    return found;
  }

  // Whether `write` of the init `k` is made before `at` reads it: true, false, or null where it may be, in a loop, a
  // callback or a function that the init is handed to.
  async precedes(write, at, k) {
    const ts = this.ts;
    const fn = k.parent;
    const c = parentThroughTransparent(ts, write.at);
    const stores = c && ((ts.isBinaryExpression(c.parent) && c.parent.left === c.node) || ts.isDeleteExpression(c.parent));
    const node = stores ? c.parent : write.at;
    if (!isWithin(node, fn)) return this.handsInit(k, at) ? null : false;
    if (this.enclosingFunction(node) !== fn) return null;
    // An assignment stores after its right side is read.
    if (node.end > at.pos) {
      for (let p = node; p !== fn; p = p.parent) if (ts.isIterationStatement(p, false) && isWithin(at, p)) return null;
      return false;
    }
    for (let p = node; p !== fn && !isWithin(at, p); p = p.parent) {
      const up = p.parent;
      // The other side of the `if` or `? :` that `at` stands on, or a branch that returns with what it wrote.
      if ((ts.isIfStatement(up) || ts.isConditionalExpression(up)) && isWithin(at, up)) return false;
      if (ts.isStatement(p) && this.leaves(p, false)) return false;
    }
    return true;
  }

  // Whether a call before `at` is handed the init `k`, as far as the syntax shows.
  handsInit(k, at) {
    const ts = this.ts;
    if (!ts.isIdentifier(k.name)) return true;
    let handed = false;
    walkNodes(ts, k.parent, (node) => {
      if (handed || node.pos >= at.pos) return false;
      if (ts.isCallExpression(node) && node.end <= at.pos) {
        for (const arg of node.arguments) walkNodes(ts, arg, (n) => void (handed ||= ts.isIdentifier(n) && (n.text === k.name.text || n.text === "arguments")));
      }
      return true;
    });
    return handed;
  }

  // Whether `write`, which precedes `at`, runs on the way there: null where no reading decides it. What stands above
  // both says nothing of the write.
  async runsFor(write, at, k, property, caller) {
    const shared = this.conditionsAbove(at, k.parent);
    const own = this.conditionsAbove(write.at, k.parent).filter((test) => !shared.some((other) => other.condition === test.condition && other.clause === test.clause && other.holds === test.holds && (test.condition || test.clause)));
    const where = await this.givenWhen(own.filter((test) => test.condition).map((test) => [test.condition, test.holds]), k, property);
    where.at = write.at;
    if (await this.passedOver(where, caller, { holders: [k], property })) return false;
    let runs = true;
    for (const test of own) {
      const read = test.clause ? this.clauseTest(test.clause, k) : { ...test, k };
      const holds = await this.testHolds(read, property, caller);
      if (holds === false) return false;
      if (holds === null) runs = null;
    }
    return runs;
  }

  // The method the init `k` holds after `write`, having held `held`.
  async methodWritten(write, k, property, caller, held) {
    const ts = this.ts;
    const K = ts.SyntaxKind;
    const { at, value, whole } = write;
    const seen = (x) => (this.givesNothing(unwrap(ts, x)) ? undefined : this.methodSeen(x, k, property, caller));
    if (whole) {
      if (!value) return null;
      const next = await this.methodGiven(value, k, property, caller);
      // `init ||= {…}` assigns only a caller that gives no init, which holds no method.
      return at.operatorToken.kind === K.EqualsToken || next === held || next === undefined ? next ?? (at.operatorToken.kind === K.EqualsToken ? undefined : held) : null;
    }
    if (this.memberWrites.removes(at)) return undefined;
    if (ts.isCallExpression(at)) {
      if (calledMember(ts, at) === "Reflect.set" && at.arguments[2]) return seen(at.arguments[2]);
      if (!this.isObjectAssign(at)) return null;
      return this.overlaid(held, at.arguments.slice(1), (source) => this.methodGiven(source, k, property, caller));
    }
    const assignment = parentThroughTransparent(ts, at)?.parent;
    if (write.member === null || !assignment || !ts.isBinaryExpression(assignment)) return null;
    const op = assignment.operatorToken.kind;
    if (op === K.QuestionQuestionEqualsToken) return held === null ? null : held ?? (await seen(assignment.right));
    if (op === K.BarBarEqualsToken) return held === null ? null : held || (await seen(assignment.right));
    return op === K.EqualsToken ? seen(assignment.right) : null;
  }

  // The method after `sources` are spread over an object that held `held`: each replaces it where it names one.
  async overlaid(held, sources, read) {
    let out = held;
    for (const source of sources) {
      const next = await read(source);
      if (next !== undefined) out = next;
    }
    return out;
  }

  // The method the init `expr` gives where it is read, for `caller` of the client of the init `k`; undefined where it
  // names none, null where that is not known.
  async methodGiven(expr, k, property, caller, depth = 0) {
    const ts = this.ts;
    const K = ts.SyntaxKind;
    if (depth > MAX_COPY_HOPS) return null;
    const e = this.unawaited(expr);
    if (this.givesNothing(e)) return undefined;
    const given = (x) => this.methodGiven(x, k, property, caller, depth + 1);
    const choices = choicesOf(ts, e);
    if (choices) {
      if (ts.isConditionalExpression(e)) {
        const holds = await this.decides(e.condition, k, property, caller);
        if (holds !== null) return given(holds ? e.whenTrue : e.whenFalse);
      }
      const op = ts.isBinaryExpression(e) ? e.operatorToken.kind : null;
      if (op === K.EqualsToken || op === K.CommaToken) return given(e.right);
      const [first, second] = [await given(choices[0].value), await given(choices[1].value)];
      // `init || {}` and `init ?? {}` give a method only as `init` does.
      if (second === undefined && (op === K.BarBarToken || op === K.QuestionQuestionToken)) return first;
      return first === second ? first : null;
    }
    if (ts.isObjectLiteralExpression(e)) {
      let out;
      for (const p of e.properties) {
        const key = ts.isSpreadAssignment(p) ? UNKNOWN_KEY : await this.propertyName(p);
        if (key === property) {
          const value = this.entryValue(p);
          if (!value) out = null;
          else out = this.givesNothing(unwrap(ts, value)) ? undefined : await this.methodSeen(value, k, property, caller);
        } else if (key === UNKNOWN_KEY) {
          const next = ts.isSpreadAssignment(p) ? await given(p.expression) : null;
          if (next !== undefined) out = next;
        }
      }
      return out;
    }
    if (ts.isCallExpression(e)) {
      if (this.isObjectAssign(e)) return this.overlaid(undefined, e.arguments, given);
      // A helper with one return reads its own parameter as the client reads the init.
      const helper = await this.oneReturn(e);
      for (const [i, arg] of helper ? e.arguments.entries() : []) {
        const param = helper.fn.parameters[i];
        if (!param || !(await this.initCopy(arg, k, property))) continue;
        return this.methodGiven(helper.returned, param, property, { ...caller, spelled: await given(arg) }, depth + 1);
      }
      return null;
    }
    const d = ts.isIdentifier(e) ? (await this.declsOf(e))[0] : null;
    const holders = await this.memberWrites.holdersOf(e);
    // A copy, or a rest of the init, has writes of its own.
    const own = d && d !== k && holders.filter((holder) => holder !== k);
    if (own && own.length > 0 && (await this.memberWrites.findWrite(own, property))) return null;
    if (d === k || (holders.includes(k) && !(await this.mayBeOther(e, k)))) return this.methodAt(e, k, property, caller);
    const rest = d && this.restOf(d, property);
    if (rest && !rest.takes) return rest.holder === k ? this.methodAt(d, k, property, caller) : rest.holder.initializer ? given(rest.holder.initializer) : null;
    const value = d ? await this.constValueOf(e) : null;
    return value ? given(value) : null;
  }

  // reachedWhen of `[condition, whether it holds]` pairs.
  async givenWhen(conditions, k, property) {
    const ts = this.ts;
    const K = ts.SyntaxKind;
    const out = { absent: false, fill: false, needs: [], tests: [] };
    const queue = [...conditions];
    const followed = new Set();
    for (const [condition, holds] of queue) {
      const e = unwrap(ts, condition);
      const held = ts.isIdentifier(e) ? await this.constValueOf(e) : null;
      const op = ts.isBinaryExpression(e) ? e.operatorToken.kind : null;
      if (held && !followed.has(held)) {
        followed.add(held);
        queue.push([held, holds]);
      } else if (holds && op === K.InstanceOfKeyword) queue.push([e.left, true]);
      else if (holds && op === K.InKeyword && ts.isStringLiteralLike(e.left) && (await this.isInit(e.right, k, property))) {
        if (e.left.text !== property) out.needs.push(e.left.text);
      } else if (ts.isPrefixUnaryExpression(e) && e.operator === K.ExclamationToken) queue.push([e.operand, !holds]);
      else if (ts.isBinaryExpression(e) && e.operatorToken.kind === (holds ? K.AmpersandAmpersandToken : K.BarBarToken)) queue.push([e.left, holds], [e.right, holds]);
      else if (this.presenceTest(e)) {
        const test = this.presenceTest(e);
        queue.push([test.of, holds === test.given]);
      } else if (!holds && ts.isBinaryExpression(e) && e.operatorToken.kind === K.AmpersandAmpersandToken && (await this.truthyWhenGiven(e.left, k))) {
        // `!(init && init.method)`: a caller that gives an init has the left side.
        queue.push([e.right, false]);
      } else if (!holds && (await this.truthyWhenGiven(e, k))) out.absent = true;
      else {
        let name = null;
        if (ts.isPropertyAccessExpression(e)) name = e.name.text;
        else if (ts.isIdentifier(e)) {
          const d = (await this.declsOf(e))[0];
          if (d && ts.isBindingElement(d)) name = nameText(ts, d.propertyName || d.name);
        }
        if (name === null || (await this.givenMethod(e, k, name)) === undefined) out.tests.push({ condition: e, holds, k });
        else if (name === property) out.fill ||= !holds;
        else if (holds) out.needs.push(name);
      }
    }
    return out;
  }

  // `{ of, given }` of a condition that asks whether a value is there: it tests `of`, and holds when that is given
  // (`given`) or when it is not. Null for any other condition.
  presenceTest(e) {
    const ts = this.ts;
    const K = ts.SyntaxKind;
    if (ts.isCallExpression(e) && ts.isIdentifier(e.expression) && e.expression.text === "Boolean" && e.arguments.length === 1) return { of: e.arguments[0], given: true };
    if (!ts.isBinaryExpression(e)) return null;
    const op = e.operatorToken.kind;
    const equal = op === K.EqualsEqualsEqualsToken || op === K.EqualsEqualsToken;
    if (!equal && op !== K.ExclamationEqualsEqualsToken && op !== K.ExclamationEqualsToken) return null;
    for (const [a, b] of [[e.left, e.right], [e.right, e.left]]) {
      const tested = unwrap(ts, a);
      const against = unwrap(ts, b);
      if (against.kind === K.NullKeyword || ts.isVoidExpression(against) || (ts.isIdentifier(against) && against.text === "undefined")) return { of: tested, given: !equal };
      if (ts.isTypeOfExpression(tested) && ts.isStringLiteralLike(against) && (against.text === "object" || against.text === "undefined")) {
        return { of: tested.expression, given: (against.text === "object") === equal };
      }
    }
    return null;
  }

  // initCopy's answer for what is reached only `where` reachedWhen says.
  within(made, where) {
    const sets = made.sets.map((set) => ({ ...set, absent: set.absent || where.absent, fill: set.fill || where.fill, needs: [...(set.needs || []), ...where.needs], tests: [...(set.tests || []), ...(where.tests || [])] }));
    return { holders: made.holders, sets };
  }

  // { fn, returns } of the function of the program a call makes; null when there is none, or a write replaced it.
  async helperOf(call) {
    const callee = unwrap(this.ts, call.expression);
    const fn = await this.helperNamed(call);
    if (!fn) return null;
    if (!this.ts.isIdentifier(callee) && (await this.writeOf(callee.expression, this.calleeName(callee).text))) return null;
    return { fn, returns: this.returnsOf(fn) };
  }

  // The function of the program that the name `call` calls is declared as, else null; null too for a class method that
  // another value may stand for when the call runs.
  async helperNamed(call) {
    const callee = unwrap(this.ts, call.expression);
    const name = this.calleeName(callee);
    const decl = name && (await this.declsOf(name))[0];
    const fn = this.functionOfDecl(decl);
    if (!fn || !this.ts.bodyOf(fn) || fn.getSourceFile().isDeclarationFile) return null;
    return (await this.overridesAt(callee, decl)).length > 0 || (await this.severalDeclarations(callee)) ? null : fn;
  }

  // The declarations of the member `access` reads where more than one class, interface or literal may declare it, as
  // on `x: A | B`, so that taking one of them would drop the others; else null.
  async severalDeclarations(access) {
    const ts = this.ts;
    const e = unwrap(ts, access);
    if (!ts.isPropertyAccessExpression(e) && !ts.isElementAccessExpression(e)) return null;
    const nameNode = this.memberNameNode(e);
    const declared = nameNode ? await this.declsOf(nameNode) : [];
    if (declared.length === 0) return null;
    const decls = [...declared];
    // The checker types `c ? new A() : new Sub()` as `A` alone, so each value is asked too.
    if ((await this.wayTo(e.expression)).several) {
      // The compiler dies on a name with a lone surrogate, so which declarations it has is not known.
      if (!isWellFormed(nameNode.text)) return [];
      const checker = this.checker.checker;
      for (const object of await this.objectChoices(e.expression, new Map())) {
        if (!object?.expr) continue;
        const type = await checker.getNonNullableType(await checker.getTypeAtLocation(object.expr));
        const property = await this.checker.getPropertyOfType(type, nameNode.text);
        if (property) decls.push(...(await property.declarationNodes()));
      }
    }
    const owners = new Set();
    for (const decl of decls) {
      // `export * as ns` declares `ns` as the module itself, which has no parent.
      let owner = decl.parent ?? decl;
      while (!ownsMembers(ts, owner)) owner = owner.parent;
      // By symbol, under which a class and an interface of one name are one.
      owners.add((owner.name && (await this.checker.getSymbolAtLocation(owner.name))) || owner);
    }
    return owners.size > 1 ? decls : null;
  }

  // What `read` gives for every one of `decls`, which `access` may read; null where they differ, or where it gives null
  // for one. The hole `node` where one is written, and where one is already being compared: entries that call back into
  // their table would be read in every order.
  async agreedValue(node, access, decls, read) {
    if (decls.some((decl) => this.comparing.has(decl))) return this.hole(node);
    for (const decl of decls) this.comparing.add(decl);
    try {
      let agreed = null;
      let key = null;
      for (const decl of decls) {
        const written = await this.writtenRead(access, decl);
        if (written) return this.hole(node, written);
        const variants = await read(decl);
        if (!variants) return null;
        const each = JSON.stringify([...new Set(variants.map((v) => JSON.stringify(compress(v.parts).map(valueKey))))].sort());
        if (agreed && each !== key) return null;
        agreed = variants;
        key = each;
      }
      return agreed;
    } finally {
      for (const decl of decls) this.comparing.delete(decl);
    }
  }

  // The values that may run where `callee` calls the class member `decl`: what a subclass declares by its name, and
  // what is written under it on an instance. `super.m` runs the member it names.
  async overridesAt(callee, decl) {
    const ts = this.ts;
    const access = ts.isPropertyAccessExpression(callee) || ts.isElementAccessExpression(callee);
    if (access && unwrap(ts, callee.expression).kind === ts.SyntaxKind.SuperKeyword) return [];
    if (!decl?.parent || !ts.isClassLike(decl.parent) || !decl.name) return [];
    let found = this.overrides.get(decl);
    if (!found) this.overrides.set(decl, (found = await this.readOverrides(decl)));
    return found;
  }

  // Whether a subclass of the class whose `this` makes the call declares the method `decl` again, so what `this` runs
  // is not known. A call on any other value is read as TypeScript types it.
  async redeclaredAt(callee, decl) {
    const ts = this.ts;
    const access = ts.isPropertyAccessExpression(callee) || ts.isElementAccessExpression(callee);
    if (!access || !decl?.parent || !ts.isClassLike(decl.parent) || !decl.name || ts.isPrivateIdentifier(decl.name)) return false;
    let receiver = unwrap(ts, callee.expression);
    if (ts.isIdentifier(receiver)) {
      const held = (await this.declsOf(receiver))[0];
      if (held && this.isConstDeclaration(held) && held.initializer?.kind === ts.SyntaxKind.ThisKeyword) receiver = held.initializer;
    }
    const cls = receiver.kind === ts.SyntaxKind.ThisKeyword ? this.thisContainer(receiver)?.parent : null;
    if (!cls || !ts.isClassLike(cls)) return false;
    let byClass = this.redeclared.get(decl);
    if (!byClass) this.redeclared.set(decl, (byClass = new Map()));
    let found = byClass.get(cls);
    if (found === undefined) byClass.set(cls, (found = (await this.readOverrides(decl, cls, true)).length > 0));
    return found;
  }

  async readOverrides(decl, from = decl.parent, declared = false) {
    const ts = this.ts;
    const name = await this.classMemberName(decl.name);
    if (typeof name !== "string") return [];
    const isStatic = (member) => hasModifier(ts, member, ts.SyntaxKind.StaticKeyword);
    const { subclasses, unnamed } = await this.classIndex();
    const family = new Set([from]);
    for (const cls of family) for (const sub of subclasses.get(cls) || []) family.add(sub);
    const members = [...family].flatMap((cls) => (cls === from ? [] : [...cls.members]));
    const writes = declared ? [] : await this.writesNamed(name);
    const mixedIn = !declared && unnamed.size > 0 ? await this.mixedMembers(unnamed, name) : [];
    // A class that extends what a mixin is handed extends each class of the family that is handed on.
    const mixed = (mixedIn.length > 0 || writes.some((write) => unnamed.has(write.within))) && (await this.isHandedOn(family));
    if (mixed) members.push(...mixedIn);
    const out = [];
    for (const member of members) {
      if (!member.name || isStatic(member) !== isStatic(decl)) continue;
      const key = await this.classMemberName(member.name);
      if (key !== name && key !== UNKNOWN_KEY) continue;
      if (ts.isPropertyDeclaration(member) ? member.initializer : (ts.isGetAccessor(member) || ts.isMethodDeclaration(member)) && member.body) {
        out.push(ts.isPropertyDeclaration(member) ? member.initializer : member);
      }
    }
    let classes = null;
    for (const { value, fn, on } of writes) {
      // `this.m = this.m.bind(this)` gives the member itself.
      if (fn === decl) continue;
      if (on === true || (await on((classes ||= mixed ? new Set([...family, ...unnamed]) : family)))) out.push(value);
    }
    return out;
  }

  // The writes under `name` that may give an object a function, read once per name: every method of that name asks, and
  // most writes are on an object that may be of any class. Each with the function of the program its value is, `on` as
  // `writtenOn` has it, and the class it is written `within` when written on `this`.
  async writesNamed(name) {
    let found = this.writesByName.get(name);
    if (found) return found;
    found = [];
    for (const write of this.memberWrites.sitesNamed(name)) {
      if (this.memberWrites.removes(write.at)) continue;
      for (const value of this.writtenValues(write, name)) {
        if (this.givesNothing(value) || this.givesNoFunction(value)) continue;
        const on = await this.writtenOn(write.object);
        const object = unwrap(this.ts, write.object);
        const within = object.kind === this.ts.SyntaxKind.ThisKeyword ? this.thisContainer(object)?.parent : null;
        if (on) found.push({ value, fn: await this.functionValue(value), on, within });
      }
    }
    this.writesByName.set(name, found);
    return found;
  }

  // The members of the classes of an opaque base that may be named `name`: every mixin of a program is asked for every
  // method that is handed on, so they are grouped once.
  async mixedMembers(unnamed, name) {
    const grouped = (this.mixedByName ||= await this.groupByName([...unnamed].flatMap((cls) => [...cls.members])));
    return [...(grouped.get(name) || []), ...(grouped.get(UNKNOWN_KEY) || [])];
  }

  async groupByName(members) {
    const grouped = new Map();
    for (const member of members) {
      const key = member.name ? await this.classMemberName(member.name) : null;
      if (key === null) continue;
      if (!grouped.has(key)) grouped.set(key, []);
      grouped.get(key).push(member);
    }
    return grouped;
  }

  // The name a class member named by `node` has, UNKNOWN_KEY for a computed one that may be any, null for a symbol.
  async classMemberName(node) {
    const ts = this.ts;
    if (!ts.isComputedPropertyName(node)) return memberNameText(ts, node);
    let key = unwrap(ts, node.expression);
    const [d] = ts.isIdentifier(key) ? await this.declsOf(key) : [];
    if (d && ts.isVariableDeclaration(d) && this.isConstDeclaration(d) && d.initializer) key = unwrap(ts, d.initializer);
    if (ts.isStringLiteralLike(key)) return key.text;
    let root = ts.isCallExpression(key) ? key.expression : key;
    while (ts.isPropertyAccessExpression(root)) root = root.expression;
    return root !== key && ts.isIdentifier(root) && root.text === "Symbol" ? null : UNKNOWN_KEY;
  }

  // Whether one of `family` may be handed to a mixin, by names alone: finding each use of every such class walks the
  // whole program once per class, so another value of the same name counts too.
  async isHandedOn(family) {
    const handed = (this.handedNames ||= this.readHandedNames());
    for (const cls of family) {
      const bound = this.ts.isClassExpression(cls) ? this.classBinding(cls) : cls.name?.text;
      // Handed on where it is written, or under no name at all.
      if (!bound) return true;
      const names = new Set(cls.name ? [bound, cls.name.text] : [bound]);
      for (const name of await this.aliasNames(names, { copies: false })) if (handed.has(name)) return true;
    }
    return false;
  }

  // The name the class expression `cls` is bound to, null where it is used as it is written.
  classBinding(cls) {
    const ts = this.ts;
    const { node, parent } = parentThroughTransparent(ts, cls);
    if ((ts.isVariableDeclaration(parent) || ts.isPropertyAssignment(parent) || ts.isPropertyDeclaration(parent)) && parent.initializer === node) return nameText(ts, parent.name);
    const assigned = ts.isBinaryExpression(parent) && parent.right === node && parent.operatorToken.kind >= ts.SyntaxKind.FirstAssignment && parent.operatorToken.kind <= ts.SyntaxKind.LastAssignment;
    const to = assigned && unwrap(ts, parent.left);
    // `module.exports` is read under whatever name `require` gives it.
    return to && !isModuleExports(ts, to) ? this.calleeName(to)?.text ?? null : null;
  }

  // The names read as a value that could reach a mixin: other than to make one, extend it or read a member of it.
  readHandedNames() {
    const ts = this.ts;
    const names = new Set();
    this.eachSource(this.readByPath, (src) => {
      if (src.isTest) return;
      walkNodes(ts, src.sf, (id) => {
        if (id.kind !== ts.SyntaxKind.Identifier || !this.isValueReference(id)) return true;
        const { node, parent } = parentThroughTransparent(ts, ts.isPropertyAccessExpression(id.parent) && id.parent.name === id ? id.parent : id);
        const read = (ts.isPropertyAccessExpression(parent) || ts.isElementAccessExpression(parent) || ts.isNewExpression(parent)) && parent.expression === node;
        const named = ts.isExportAssignment(parent) || ts.isExpressionWithTypeArguments(parent);
        const tested = ts.isBinaryExpression(parent) && parent.operatorToken.kind === ts.SyntaxKind.InstanceOfKeyword && parent.right === node;
        if (!read && !named && !tested) names.add(id.text);
        return true;
      });
    });
    return names;
  }

  // What `write`, of member `name`, may give it. For a call that copies literals or a descriptor: each value spelled
  // for it, and the call itself, which stands for anything, where none is or a later spread or source may win.
  writtenValues(write, name) {
    const ts = this.ts;
    const { at } = write;
    const method = ts.isCallExpression(at) ? calledMember(ts, at) : null;
    if (method !== "Object.assign" && method !== "Object.defineProperty") {
      const given = write.value || write.fill;
      if (given) return [given];
      if (method) return [at];
      // `o.m &&= v` replaces the function `o.m` is, where `||=` and `??=` would leave it.
      const { node, parent } = parentThroughTransparent(ts, at);
      return ts.isBinaryExpression(parent) && parent.left === node && parent.operatorToken.kind === ts.SyntaxKind.AmpersandAmpersandEqualsToken ? [parent.right] : [];
    }
    const assign = method === "Object.assign";
    const key = assign ? name : "value";
    // null stands for a source the call does not write out.
    const entries = at.arguments.slice(assign ? 1 : 2).flatMap((source) => {
      const e = unwrap(ts, source);
      return ts.isObjectLiteralExpression(e) ? [...e.properties] : [null];
    });
    const named = (p) => Boolean(p?.name) && nameText(ts, p.name) === key;
    const values = entries.filter(named).map((p) => (ts.isPropertyAssignment(p) ? p.initializer : ts.isShorthandPropertyAssignment(p) ? p.name : p));
    const overridden = entries.slice(entries.findLastIndex(named) + 1).some((p) => !p || ts.isSpreadAssignment(p));
    return values.length === 0 || overridden ? [...values, at] : values;
  }

  // Whether no function can be what `expr` gives: an array, an object, a text, a number or what an operator makes.
  givesNoFunction(expr) {
    const ts = this.ts;
    const K = ts.SyntaxKind;
    const e = unwrap(ts, expr);
    if (ts.isArrayLiteralExpression(e) || ts.isObjectLiteralExpression(e) || ts.isStringLiteralLike(e) || ts.isTemplateExpression(e)) return true;
    if (ts.isNumericLiteral(e) || ts.isPrefixUnaryExpression(e) || ts.isTypeOfExpression(e) || ts.isVoidExpression(e)) return true;
    if (ts.isNewExpression(e)) return ts.isIdentifier(e.expression) && GLOBAL_BASES.has(e.expression.text);
    if ([K.TrueKeyword, K.FalseKeyword, K.NullKeyword, K.RegularExpressionLiteral, K.BigIntLiteral].includes(e.kind)) return true;
    if (ts.isConditionalExpression(e)) return this.givesNoFunction(e.whenTrue) && this.givesNoFunction(e.whenFalse);
    if (!ts.isBinaryExpression(e)) return false;
    const op = e.operatorToken.kind;
    if ([K.BarBarToken, K.QuestionQuestionToken, K.BarBarEqualsToken, K.QuestionQuestionEqualsToken].includes(op)) return this.givesNoFunction(e.left) && this.givesNoFunction(e.right);
    // These give their right side, or a left one that is falsy; every other operator makes a value that is no function.
    return ![K.AmpersandAmpersandToken, K.AmpersandAmpersandEqualsToken, K.CommaToken, K.EqualsToken].includes(op) || this.givesNoFunction(e.right);
  }

  // The classes `object` may be an instance of, or be: null for none, true where that cannot be told, else a test of
  // whether it may be one of a family of classes. Read by declarations alone: holdersOf calls helpers, which asks this.
  async writtenOn(object) {
    const ts = this.ts;
    const e = unwrap(ts, object);
    // A literal is no object of a class, unless it names a prototype.
    const isPlain = (literal) => ts.isObjectLiteralExpression(literal) && !this.literalKeys(literal).includes("__proto__");
    if (isPlain(e)) return null;
    // Whether an object of class `cls` may be one of them.
    const related = (cls) => async (family) => {
      if (family.has(cls)) return true;
      for (const each of family) {
        const extended = this.extendedBy(each);
        if (extended && (await this.memberWrites.classChain(extended))?.includes(cls)) return true;
      }
      return false;
    };
    if (e.kind === ts.SyntaxKind.ThisKeyword) {
      const container = this.thisContainer(e);
      let around = container?.parent;
      // `K.prototype.m = function () {}` runs on what `K.prototype` is.
      if (container && ts.isFunctionExpression(container)) {
        const { node, parent } = parentThroughTransparent(ts, container);
        const to = ts.isBinaryExpression(parent) && parent.right === node ? unwrap(ts, parent.left) : null;
        const on = to && ts.isPropertyAccessExpression(to) ? unwrap(ts, to.expression) : null;
        const owner = on && ts.isPropertyAccessExpression(on) && on.name.text === "prototype" ? this.calleeName(on.expression) : null;
        if (owner) around = (await this.declsOf(owner))[0];
      }
      return around && ts.isClassLike(around) ? related(around) : null;
    }
    const made = ts.isNewExpression(e) ? e : (await this.memberWrites.madeBy(e))?.made;
    if (made) return (family) => this.mayMake(made.expression, family);
    if (ts.isPropertyAccessExpression(e) && e.name.text === "prototype") {
      const name = this.calleeName(e.expression);
      const [cls] = name ? await this.declsOf(name) : [];
      if (cls && ts.isClassLike(cls)) return related(cls);
    }
    const [d] = ts.isIdentifier(e) ? await this.declsOf(e) : [];
    if (d && ts.isClassLike(d)) return async (family) => family.has(d);
    const literal = d && ts.isVariableDeclaration(d) && this.isConstDeclaration(d) && d.initializer;
    if (literal && isPlain(unwrap(ts, literal))) return null;
    // A declared class, of the program or a global, says what the object is.
    const type = d && (ts.isParameter(d) || ts.isVariableDeclaration(d)) && d.type;
    if (!type || !ts.isTypeReferenceNode(type) || !ts.isIdentifier(type.typeName)) return true;
    const [declared] = await this.declsOf(type.typeName);
    if (declared) return ts.isClassDeclaration(declared) ? related(declared) : true;
    const global = type.typeName.text;
    if (global === "Object" || !(HTML_ELEMENTS.has(global) || GLOBAL_BASES.has(global))) return true;
    // A class of the family that extends a global is one of its type.
    return async (family) => {
      for (const each of family) {
        const extended = this.extendedBy(each);
        if (extended && !(await this.memberWrites.classChain(extended))) return true;
      }
      return false;
    };
  }

  // Whether `new expr` may give an instance of one of `classes`.
  async mayMake(expr, classes) {
    const ts = this.ts;
    const seen = new Set();
    for (let e = expr; e; ) {
      const name = this.calleeName(e);
      if (!name) return true;
      const [d] = await this.declsOf(name);
      const cls = d && this.isConstDeclaration(d) && d.initializer ? unwrap(ts, d.initializer) : d;
      // A constructor function makes its own object unless it returns another; a global or a package makes no class of
      // the program.
      if (d && ts.isFunctionDeclaration(d)) return Boolean(d.body) && this.returnsOf(d).length > 0;
      if (!cls || !ts.isClassLike(cls)) return Boolean(d) && (await this.isOpaqueBase(e, new Set()));
      if (classes.has(cls)) return true;
      if (seen.has(cls)) return false;
      seen.add(cls);
      e = this.extendedBy(cls);
    }
    return false;
  }

  // The expression after `extends` of the class `cls`, if it has one.
  extendedBy(cls) {
    return cls.heritageClauses?.find((clause) => clause.token === this.ts.SyntaxKind.ExtendsKeyword)?.types[0]?.expression;
  }

  // The function of the program that `value` is, names or binds, else null.
  async functionValue(value) {
    const ts = this.ts;
    let e = ts.isMethodDeclaration(value) ? value : unwrap(ts, value);
    if (ts.isCallExpression(e)) {
      const via = this.functionMethodOf(unwrap(ts, e.expression));
      if (via?.method !== "bind") return null;
      e = unwrap(ts, via.target);
    }
    if (ts.isArrowFunction(e) || ts.isFunctionExpression(e) || ts.isMethodDeclaration(e)) return e;
    const name = this.calleeName(e);
    return name ? this.functionOfDecl((await this.declsOf(name))[0]) : null;
  }

  // { fn, returned } of the helper a call makes, when the program has it and it has one return; else null.
  async oneReturn(call) {
    const helper = await this.helperOf(call);
    return helper && helper.returns.length === 1 ? { fn: helper.fn, returned: helper.returns[0] } : null;
  }

  // What the assignments to the parameter or variable `d` put in it, as initCopy answers; `copies` says whether any
  // of them is made from `k`.
  async assignedInit(d, k, property, depth = 0, seen = new Set()) {
    const ts = this.ts;
    const K = ts.SyntaxKind;
    const out = { copies: false, always: false, holders: [], sets: [] };
    for (const id of await this.writingNames(d)) {
      const c = parentThroughTransparent(ts, id);
      const n = c && c.parent;
      const assigns = n && ts.isBinaryExpression(n) && n.left === c.node && [K.EqualsToken, K.BarBarEqualsToken, K.QuestionQuestionEqualsToken, K.AmpersandAmpersandEqualsToken].includes(n.operatorToken.kind);
      // `[init] = [{ ...o }]` gives it a value as `init = { ...o }` does.
      const source = assigns ? null : this.patternSource(id);
      const value = assigns ? n.right : source && this.assignedElement(id);
      if (!value) continue;
      const assignment = assigns ? n : source.parent;
      if (this.outOfInitSteps()) break;
      const links = this.handedLinks(value, depth);
      const made = await this.initCopy(value, k, property, links, seen);
      const sets = (made || (await this.otherInit(value, k, property, links, seen))).sets;
      // `init = init || {…}` is what a caller that gives no init gets, as an assignment under `if (!init)` is.
      const where = this.fillOf(id).fill ? { absent: true, fill: false, needs: [] } : await this.reachedWhen(assignment, k.parent, k, property);
      out.sets.push(...this.within({ holders: [], sets }, where).sets);
      if (!made) continue;
      out.copies = true;
      out.always ||= k.parent !== d && (await this.runsWhenGiven(assignment, d, k));
      out.holders.push(...made.holders);
    }
    return out;
  }

  // { fn, k } of each declaration of `spec` that takes the init its request's method is read from, as `k`.
  clientInits(spec) {
    const ts = this.ts;
    if (spec.helper) {
      const k = spec.helper.parameters[spec.initArg];
      return k ? [{ fn: spec.helper, k, args: new Map() }] : [];
    }
    let at = spec.initArg;
    if (spec.kind === "instance") at = 0;
    else if (spec.kind === "options") at = spec.methodProperty === null ? null : spec.optionsArg;
    const out = [];
    if (at === null) return out;
    for (const [decl, each] of this.clientByDecl) {
      if (each !== spec) continue;
      const fns = spec.kind === "instance" ? this.instanceMembers(decl).filter((m) => m.name === INSTANCE_REQUEST).map((m) => m.fn) : [this.clientFunction(decl)];
      const args = this.madeClients.get(decl)?.args || new Map();
      const home = this.repoPath(decl.getSourceFile().fileName) === spec.module;
      for (const fn of fns) {
        if (!fn || !ts.bodyOf(fn)) continue;
        if (fn.parameters[at]) out.push({ fn, k: fn.parameters[at], args, home });
        else if ((spec.kind === "call" || spec.kind === "method") && fn.parameters[spec.urlArg]) out.push({ fn, k: this.noInit(fn), args, absent: true, home });
      }
    }
    // Plain scripts share one scope, so a name gathers the functions of every script. Beside one with an init, or one the
    // client's `module` declares, another script's with none is a namesake.
    return out.some(({ home, absent }) => home || !absent) ? out.filter(({ home, absent }) => home || !absent) : out;
  }

  // What stands for the init of a client that has no parameter for one: no expression of the client is a copy of it,
  // and no write is made on it.
  noInit(fn) {
    let k = this.noInits.get(fn);
    if (!k) {
      k = { kind: this.ts.SyntaxKind.Parameter, parent: fn, pos: -1, end: -1, getSourceFile: () => fn.getSourceFile() };
      k.name = k;
      this.noInits.set(fn, k);
    }
    return k;
  }

  // The argument of a client call that the client reads the method from, null when it reads none from an argument.
  initArgument(call, spec, verb) {
    let at = spec.initArg;
    if (spec.kind === "instance") at = verb === INSTANCE_REQUEST ? 0 : null;
    else if (spec.kind === "options") at = spec.optionsArg;
    return (at !== null && call.arguments[at]) || null;
  }

  // Whether a call's URL is written out, so it is not the URL its function is given.
  async requestsFixedUrl(call, spec, verb) {
    const url = await this.requestUrl(call, spec, verb);
    if (!url) return false;
    const ctx = this.newContext({ propFlow: false, record: false });
    const variants = await this.evalExpr(url.expr, url.env, ctx, 0);
    return variants.every((v) => compress(v.parts).every((part) => part.text !== undefined));
  }

  // What a value that is no copy of the init `k` does to the method where the client may request with it instead: a new
  // init, or none. Nothing where it cannot be read, as what a function makes is trusted. A value that reads a variable
  // of `seen`, whose values are being read, counts only for the method it names, as in `o = { ...o, a }`.
  async otherInit(expr, k, property, depth, seen) {
    const own = await this.reads(expr, new Set([...seen].filter((d) => this.ts.isVariableDeclaration(d))));
    if (own.length > 0) {
      for (const d of own) this.meets(d);
      const set = await this.literalMethod(expr, property);
      return { holders: [], sets: set ? [set] : [] };
    }
    return (await this.writtenInit(expr, k, { property, named: property }, depth + 1)) || { holders: [], sets: [] };
  }

  // Whether `expr` is truthy for every caller of the client that gives the init `k`, so that where it is falsy there
  // is none.
  async truthyWhenGiven(expr, k, depth = 0) {
    return this.onceForInit("truthy", expr, k, depth, false, () => this.readTruthyWhenGiven(expr, k, depth));
  }

  // The answer of `read` about a value, under the guard of the questions about an init: a variable that is assigned or
  // tested by what it holds asks the question again, which gets `undecided`. Kept for a variable, which assigned many
  // times from another is otherwise read once for every path to it.
  async onceForInit(question, expr, k, depth, undecided, read) {
    const e = unwrap(this.ts, expr);
    const d = this.ts.isIdentifier(e) ? (await this.declsOf(e))[0] : null;
    const asked = `${question} ${k.pos} ${k.getSourceFile().fileName}`;
    if (!d) return this.asking(e, asked, undecided, read);
    let answers = this.otherInits.get(d);
    if (!answers) this.otherInits.set(d, (answers = new Map()));
    const key = `${asked} ${depth}`;
    if (answers.has(key)) return answers.get(key);
    const [answer, rests] = await this.restingOnOpen(() => this.asking(d, asked, undecided, read));
    if (!rests) answers.set(key, answer);
    return answer;
  }

  async readTruthyWhenGiven(expr, k, depth) {
    const ts = this.ts;
    const K = ts.SyntaxKind;
    const e = unwrap(ts, expr);
    const truthy = (x) => this.truthyWhenGiven(x, k, depth + 1);
    if (depth > MAX_COPY_HOPS) return false;
    if (ts.isObjectLiteralExpression(e) || ts.isArrayLiteralExpression(e) || ts.isNewExpression(e) || ts.isFunctionLike(e)) return true;
    // `init !== undefined`
    const test = this.presenceTest(e);
    if (test) return test.given && (await truthy(test.of));
    if (ts.isConditionalExpression(e)) return (await truthy(e.whenTrue)) && (await truthy(e.whenFalse));
    if (ts.isBinaryExpression(e)) {
      const op = e.operatorToken.kind;
      if (op === K.BarBarToken) return (await truthy(e.left)) || (await truthy(e.right));
      if (op === K.AmpersandAmpersandToken) return (await truthy(e.left)) && (await truthy(e.right));
      if (op === K.QuestionQuestionToken) return truthy(e.left);
      return (op === K.EqualsToken || op === K.CommaToken) && (await truthy(e.right));
    }
    if (ts.isCallExpression(e)) {
      if (this.isObjectAssign(e)) return true;
      // A helper that gives what it is passed, or a copy of it, from every return.
      const helper = await this.helperOf(e);
      if (!helper || (ts.isBlock(ts.bodyOf(helper.fn)) && !this.leaves(ts.bodyOf(helper.fn)))) return false;
      for (const [i, arg] of e.arguments.entries()) {
        const param = helper.fn.parameters[i];
        if (!param || !(await truthy(arg))) continue;
        for (const returned of helper.returns) if (!(await this.truthyWhenGiven(returned, param, depth + 1))) return false;
        return helper.returns.length > 0;
      }
      return false;
    }
    // `!!x`
    if (ts.isPrefixUnaryExpression(e) && e.operator === K.ExclamationToken) {
      const inner = unwrap(ts, e.operand);
      return ts.isPrefixUnaryExpression(inner) && inner.operator === K.ExclamationToken && (await truthy(inner.operand));
    }
    if (!ts.isIdentifier(e)) return false;
    const d = (await this.declsOf(e))[0];
    if (d === k) return true;
    if (d && this.restOf(d)) return true;
    if (!d || !ts.isVariableDeclaration(d) || !ts.isIdentifier(d.name) || !d.initializer) return false;
    for (const value of [d.initializer, ...(await this.assignmentsOf(d)).map((write) => write.value)]) if (!value || !(await truthy(value))) return false;
    return true;
  }

  // Whether `expr`, which may hold the init `k`, may be something else for a caller that gives one, as `flag && init`
  // may.
  async mayBeOther(expr, k, depth = 0) {
    return this.onceForInit("other", expr, k, depth, true, () => this.readMayBeOther(expr, k, depth));
  }

  async readMayBeOther(expr, k, depth) {
    const ts = this.ts;
    const e = unwrap(ts, expr);
    // Nothing proves it is the init and nothing else.
    if (depth > MAX_COPY_HOPS) return true;
    const choices = choicesOf(ts, e);
    if (choices) {
      for (const { value, when, falsy } of choices) {
        if ((await this.givenWhen(when, k, null)).absent) continue;
        if (falsy || !(await this.memberWrites.holdersOf(value)).includes(k) || (await this.mayBeOther(value, k, depth + 1))) return true;
      }
      return false;
    }
    const d = ts.isIdentifier(e) ? (await this.declsOf(e))[0] : null;
    if (!d) {
      const held = ts.isPropertyAccessExpression(e) || ts.isElementAccessExpression(e) ? await this.heldValue(e) : null;
      return Boolean(held) && (await this.mayBeOther(held, k, depth + 1));
    }
    if (d === k || !ts.isVariableDeclaration(d) || !ts.isIdentifier(d.name)) return false;
    const writes = await this.assignmentsOf(d);
    if (!d.initializer && writes.length > 0) {
      for (const { at } of writes) if (!(await this.runsWhenGiven(at, d, k))) return true;
    }
    for (const value of [d.initializer, ...writes.map((write) => write.value)]) if (value && (await this.mayBeOther(value, k, depth + 1))) return true;
    return false;
  }

  // Whether the assignment `node` of the variable `d` runs for every caller of the client that gives the init `k`: in
  // no condition but one that such a caller meets, or an `if` whose other side assigns `d` too.
  async runsWhenGiven(node, d, k) {
    const ts = this.ts;
    const writes = await this.writingNames(d);
    const writesIn = (statement) => writes.some((id) => id.pos >= statement.pos && id.end <= statement.end);
    for (let p = node; p !== k.parent && p.parent && p.parent !== k.parent; p = p.parent) {
      const up = p.parent;
      if (ts.isIfStatement(up)) {
        if (p === up.expression) continue;
        const then = p === up.thenStatement;
        if (then && (await this.truthyWhenGiven(up.expression, k))) continue;
        const other = then ? up.elseStatement : up.thenStatement;
        if (!other || !writesIn(other)) return false;
        continue;
      }
      const runs = ts.isExpressionStatement(up) || ts.isBlock(up) || ts.isParenthesizedExpression(up) || (ts.isTryStatement(up) && p === up.tryBlock) || (ts.isBinaryExpression(up) && up.operatorToken.kind === ts.SyntaxKind.EqualsToken);
      if (!runs) return false;
    }
    return true;
  }

  // What a choice sends that is no copy of the init `k` where another choice is one: what writtenInit reads of it, and
  // no init where it is `falsy`, or cannot be read and is not made from `k`, as what a function makes of the init is
  // trusted.
  async insteadOfCopy(value, falsy, k, property, depth, seen) {
    if ((await this.reads(value, seen)).length > 0) return this.otherInit(value, k, property, depth, seen);
    const dropped = { ...this.droppedAt(value, true), may: true };
    if (!falsy) {
      const made = await this.writtenInit(value, k, { property, named: property }, depth + 1);
      if (made) return { holders: made.holders, sets: made.sets.map((set) => (set.dropped ? { ...set, may: true } : set)) };
      if ((await this.reads(value, new Set([k]))).length > 0) return { holders: [], sets: [] };
    }
    return { holders: [], sets: [dropped] };
  }

  // The declarations of `decls` that `expr` reads, once for each place that reads one.
  async reads(expr, decls) {
    const names = new Set([...decls].map((d) => d.name?.text).filter(Boolean));
    if (names.size === 0) return [];
    const found = [];
    walkNodes(this.ts, expr, (n) => {
      if (this.ts.isIdentifier(n) && names.has(n.text)) found.push(n);
      return true;
    });
    if (this.ts.isIdentifier(expr) && names.has(expr.text)) found.push(expr);
    const out = [];
    for (const id of found) {
      const d = (await this.declsOf(id))[0];
      if (decls.has(d)) out.push(d);
    }
    return out;
  }

  // What the value `expr` does to the method of the init parameter `k` it is made from: { holders, sets }, as in
  // initUses, for `k` itself, a copy of it, or a branch of either; null when it is not made from `k`.
  async initCopy(expr, k, property, depth = 0, seen = new Set()) {
    const ts = this.ts;
    const e = this.unawaited(expr);
    const same = (holders = []) => ({ holders, sets: [] });
    if (this.tooDeep(depth) || this.outOfInitSteps()) return null;
    const choices = choicesOf(ts, e);
    if (choices) {
      const made = [];
      for (const { value } of choices) made.push(await this.initCopy(value, k, property, depth + 1, seen));
      if (!made.some(Boolean)) return null;
      const out = same();
      for (const [i, { value, when, falsy }] of choices.entries()) {
        const one = this.within(made[i] || (await this.insteadOfCopy(value, falsy, k, property, depth, seen)), await this.givenWhen(when, k, property));
        out.holders.push(...one.holders);
        out.sets.push(...one.sets);
      }
      return out;
    }
    if (ts.isObjectLiteralExpression(e)) {
      const made = await this.copiedInit(this.initItems(e), k, property, depth, seen);
      if (made) made.holders.push(e);
      return made;
    }
    if (ts.isCallExpression(e) && this.isObjectAssign(e)) return this.copiedInit(this.assignItems(e), k, property, depth, seen);
    if (ts.isCallExpression(e)) {
      // A helper that makes a copy of the init it is passed.
      const helper = await this.helperOf(e);
      const read = helper && seen.has(helper.fn);
      if (read) this.meets(helper.fn);
      for (const [i, arg] of helper && !read ? e.arguments.entries() : []) {
        const param = helper.fn.parameters[i];
        const given = param && (await this.initCopy(arg, k, property, depth + 1, seen));
        if (!given) continue;
        seen.add(helper.fn);
        this.meets(helper.fn);
        const made = await this.returnedCopies(helper, e, param, property, depth, seen);
        seen.delete(helper.fn);
        return made && { holders: [param, ...given.holders, ...made.holders], sets: [...given.sets, ...made.sets] };
      }
    }
    if (ts.isIdentifier(e)) {
      const d = (await this.declsOf(await this.handedOn(e)))[0];
      if (d === k) return same();
      const rest = d && (await this.restTaken(d, e, property));
      if (rest?.holder) {
        const made = rest.holder === k ? same() : rest.holder.initializer && (await this.initCopy(rest.holder.initializer, k, property, depth + 1, seen));
        if (!made) return null;
        made.holders.push(d);
        // A rest without the method drops the caller's, unless a property beside it puts one back.
        if (rest.takes) made.sets.push({ ...this.setAt(rest.takes, null, false), dropped: true });
        return made;
      }
      if (d && ts.isVariableDeclaration(d) && ts.isIdentifier(d.name)) {
        // `o = { ...o, a }` reads itself.
        if (seen.has(d)) {
          this.meets(d);
          return null;
        }
        const key = `copy ${k.pos} ${k.getSourceFile().fileName} ${property}`;
        const made = await this.perVariable(d, key, seen, depth, () => this.variableCopy(d, k, property, depth, seen));
        return made && { holders: [...made.holders, ...(await this.memberWrites.holdersOf(e))], sets: made.sets };
      }
    }
    if (!(await this.memberWrites.holdersOf(e)).includes(k)) return null;
    // `{ i: flag && init }.i` is the init only where the flag holds.
    return (await this.mayBeOther(e, k)) ? { holders: [], sets: [{ ...this.droppedAt(e, true), may: true }] } : same();
  }

  // initCopy of the variable `d`: of its initializer and of every value it is assigned.
  async variableCopy(d, k, property, depth, seen) {
    seen.add(d);
    this.meets(d);
    const made = d.initializer ? await this.initCopy(d.initializer, k, property, this.handedLinks(d.initializer, depth), seen) : null;
    const later = await this.assignedInit(d, k, property, depth, seen);
    seen.delete(d);
    if (!made && !later.copies) return null;
    const own = made || { holders: [], sets: [d.initializer && (await this.literalMethod(d.initializer, property))].filter(Boolean) };
    // `let o; if (flag) o = init;` may send what `o` held before.
    if (!made && !later.always) own.sets.push({ ...this.droppedAt(d, true), may: true });
    return { holders: [...new Set([...own.holders, ...later.holders])], sets: [...own.sets, ...later.sets] };
  }

  // `expr` without the `await`s around it: an `async` helper gives its caller what it returns.
  unawaited(expr) {
    let e = unwrap(this.ts, expr);
    while (this.ts.isAwaitExpression(e)) e = unwrap(this.ts, e.expression);
    return e;
  }

  // The entries of a literal in order: { at, spread } or { at, prop }.
  initItems(literal) {
    return literal.properties.map((p) => (this.ts.isSpreadAssignment(p) ? { at: p, spread: p.expression } : { at: p, prop: p }));
  }

  // initCopy of every return of a helper, from its parameter `k`: each counts where the returns before it let it be
  // reached. null when none is a copy.
  async returnedCopies(helper, call, k, property, depth, seen) {
    const out = { holders: [], sets: [] };
    let copies = false;
    for (const returned of helper.returns) {
      const made = await this.helperCopy({ fn: helper.fn, returned }, call, k, property, depth, seen);
      copies ||= Boolean(made);
      const one = this.within(made || (await this.otherInit(returned, k, property, depth, seen)), await this.reachedWhen(returned, helper.fn, k, property));
      out.holders.push(...one.holders);
      out.sets.push(...one.sets);
    }
    if (!copies) return null;
    const body = this.ts.bodyOf(helper.fn);
    if (this.ts.isBlock(body) && !this.leaves(body)) {
      const dropped = { holders: [], sets: [{ ...this.droppedAt(call, true), may: true }] };
      out.sets.push(...this.within(dropped, await this.givenWhen(this.leavingIfs(body).map((s) => [s.expression, !this.leaves(s.thenStatement)]), k, property)).sets);
    }
    return out;
  }

  // Whether a statement never runs on to the next one. `breaks`: a `break` counts, as it does but where it ends a
  // `switch` that is the statement asked about.
  leaves(statement, breaks = true) {
    const ts = this.ts;
    if (!statement) return false;
    if (ts.isReturnStatement(statement) || ts.isThrowStatement(statement) || ts.isContinueStatement(statement)) return true;
    if (ts.isBreakStatement(statement)) return breaks;
    const left = (s) => this.leaves(s, breaks);
    if (ts.isBlock(statement)) return statement.statements.some(left);
    if (ts.isIfStatement(statement)) return left(statement.thenStatement) && left(statement.elseStatement);
    if (ts.isTryStatement(statement)) return left(statement.finallyBlock) || (left(statement.tryBlock) && (!statement.catchClause || left(statement.catchClause.block)));
    if (!ts.isSwitchStatement(statement)) return false;
    const { clauses } = statement.caseBlock;
    const stops = (clause) => clause.statements.some((s) => this.leaves(s, false));
    return clauses.some((c) => ts.isDefaultClause(c)) && clauses.every((c, i) => stops(c) || (c.statements.length === 0 && i < clauses.length - 1));
  }

  // initCopy of what a helper returns from its parameter `k`: in a literal or an `Object.assign`, a spread of another
  // parameter is a spread of what it holds in `call`.
  async helperCopy(helper, call, k, property, depth, seen) {
    const ts = this.ts;
    const returned = unwrap(ts, helper.returned);
    let items = null;
    if (ts.isObjectLiteralExpression(returned)) items = this.initItems(returned);
    else if (ts.isCallExpression(returned) && this.isObjectAssign(returned)) items = this.assignItems(returned);
    if (!items) return this.initCopy(returned, k, property, depth + 1, seen);
    const held = [];
    for (const item of items) {
      let name = item.spread && unwrap(ts, item.spread);
      // `...(b || {})` spreads what `...b` does.
      const fallback = name && ts.isBinaryExpression(name) && [ts.SyntaxKind.BarBarToken, ts.SyntaxKind.QuestionQuestionToken].includes(name.operatorToken.kind);
      const right = fallback && unwrap(ts, name.right);
      if (right && ts.isObjectLiteralExpression(right) && right.properties.length === 0) name = unwrap(ts, name.left);
      if (name && ts.isIdentifier(name)) {
        const value = await this.parameterValue(helper.fn, call, name, k, property);
        if (!value) continue;
        if (value !== name) item.spread = value;
      }
      held.push(item);
    }
    const made = await this.copiedInit(held, k, property, depth + 1, seen);
    if (made) made.holders.push(returned);
    return made;
  }

  // What the identifier `name` holds in `call` of `fn`, for a spread of it: for a parameter other than `k`, the
  // argument, or where that is left out or `undefined` its default. null where it then spreads no `property`: with no
  // default, and for a rest, an array. `name`, or the default reached, where nothing more is known.
  async parameterValue(fn, call, name, k, property) {
    const ts = this.ts;
    let value = name;
    // A default names only parameters before its own.
    for (let below = fn.parameters.length; ts.isIdentifier(unwrap(ts, value)); ) {
      const d = (await this.declsOf(unwrap(ts, value)))[0];
      const at = d && d !== k ? fn.parameters.indexOf(d) : -1;
      if (at < 0 || at >= below) break;
      if ((await this.assignmentsOf(d)).length > 0 || (await this.memberWrites.findWrite([d], property))) break;
      if (d.dotDotDotToken) return null;
      // A spread argument may fill any parameter from its place on, with what nothing here can read.
      const spread = call.arguments.slice(0, at + 1).find((a) => ts.isSpreadElement(a));
      if (spread) return spread;
      const passed = call.arguments[at];
      if (passed && !isUndefinedValue(ts, unwrap(ts, passed))) return passed;
      if (!d.initializer) return null;
      [value, below] = [d.initializer, at];
    }
    return value;
  }

  // The entries of an `Object.assign`, its literals' own and its other sources as spreads.
  assignItems(call) {
    return call.arguments.flatMap((a) => {
      const literal = unwrap(this.ts, a);
      return this.ts.isObjectLiteralExpression(literal) ? this.initItems(literal) : [{ at: a, spread: a }];
    });
  }

  // initCopy of the entries of a literal or an `Object.assign`: null when none of them spreads `k`. A method named
  // before the spread of `k`, or that a spread before it may give, only fills a missing one; one after it replaces the
  // caller's. With `fresh` ({ named, at }), entries that spread no `k` make a new init, whose method is the member
  // `named`.
  async copiedInit(items, k, property, depth, seen, fresh = null) {
    const copies = [];
    for (const item of items) copies.push(item.spread && (await this.initCopy(item.spread, k, property, depth + 1, seen)));
    const own = copies.findIndex(Boolean);
    if (own < 0 && !fresh) return null;
    const holders = [];
    let sets = own < 0 ? [this.droppedAt(fresh.at)] : [];
    let entry = false;
    // `{ ...init, ...(flag && init) }` gives the caller's method either way.
    const kept = copies.some((copy) => copy && !copy.sets.some((set) => set.dropped));
    const named = fresh ? fresh.named : property;
    for (const [i, item] of items.entries()) {
      if (copies[i]) {
        holders.push(...copies[i].holders);
        sets.push(...copies[i].sets);
        continue;
      }
      const fill = i < own;
      if (item.spread) {
        const spread = await this.spreadSets(item.at, item.spread, named, k, property, fill, depth + 1);
        if (spread.keeps) sets = this.overridden(sets);
        holders.push(...spread.holders);
        sets.push(...spread.sets);
        continue;
      }
      const key = await this.propertyName(item.prop);
      if (key !== named && key !== UNKNOWN_KEY) continue;
      const value = key === named ? this.entryValue(item.prop) : null;
      // An entry before the copy only fills, so a copy that may be left out still loses the caller's method, unless the
      // entry is that method.
      entry ||= !fill || (Boolean(value) && (await this.keptMethod(value, (x) => this.givenMethod(x, k, property))) !== undefined);
      // The last definition of a member wins.
      if (key === named) sets = [];
      sets.push(...(await this.methodSets(item.at, value, k, property, fill)));
    }
    return { holders: [...new Set(holders)], sets: entry || kept ? sets.filter((set) => !set.dropped) : sets };
  }

  // What the spread `expr`, which copies no init, does to the method `named`: { sets, keeps, holders }, `keeps` where
  // it gives the caller's method whenever the caller names one. A literal and a choice of them are read here branch by
  // branch; a variable, a rest or a helper's object as the request would read it. `links`: the copies followed to here.
  async spreadSets(at, expr, named, k, property, fill, links, depth = 0) {
    const ts = this.ts;
    const e = unwrap(ts, expr);
    const out = { sets: [], keeps: false, holders: [] };
    if (this.givesNothing(e)) return out;
    const choices = depth <= MAX_COPY_HOPS && choicesOf(ts, e);
    if (choices) {
      out.keeps = true;
      for (const { value, when, falsy } of choices) {
        const where = await this.givenWhen(when, k, property);
        // What chose against the other side of `&&` has no member to spread.
        const one = falsy ? { sets: [], keeps: false, holders: [] } : await this.spreadSets(at, value, named, k, property, fill, links, depth + 1);
        out.holders.push(...one.holders);
        out.sets.push(...this.within({ holders: [], sets: one.sets }, where).sets.map((set) => ({ ...set, may: true })));
        // A branch only a caller naming no method takes has none to keep.
        out.keeps &&= one.keeps || where.fill;
      }
      return out;
    }
    if (ts.isObjectLiteralExpression(e)) {
      for (const item of this.initItems(e)) {
        if (item.spread) {
          const inner = await this.spreadSets(at, item.spread, named, k, property, fill, links, depth + 1);
          if (inner.keeps) out.sets = this.overridden(out.sets);
          out.keeps ||= inner.keeps;
          out.holders.push(...inner.holders);
          out.sets.push(...inner.sets);
          continue;
        }
        const key = await this.propertyName(item.prop);
        if (key !== named && key !== UNKNOWN_KEY) continue;
        // The last definition of a member wins.
        if (key === named) out.sets = [];
        const value = key === named ? this.entryValue(item.prop) : null;
        out.keeps = Boolean(value) && (await this.keptMethod(value, (x) => this.givenMethod(x, k, property))) !== undefined;
        out.sets.push(...(await this.methodSets(at, value, k, property, fill)));
      }
      return out;
    }
    const made = await this.builtSpread(e, k, { property, named }, links);
    if (made) {
      // What names no method adds none to what is spread into.
      const sets = made.sets.filter((set) => !set.dropped);
      return { sets: fill ? sets.map((set) => ({ ...set, fill })) : sets, keeps: sets.length === made.sets.length, holders: made.holders };
    }
    const may = await this.spreadMayDefine(e, named, this.makerArgs, 0);
    if (may) {
      const method = may.write ? null : await this.spreadMethod(e, named);
      out.sets.push({ ...this.setAt(at, method, fill), may: method === null });
    }
    return out;
  }

  // writtenInit of what a spread names or calls; null where that cannot be read, and for a variable that is being read,
  // which spreads itself.
  async builtSpread(e, k, names, links) {
    const ts = this.ts;
    const value = this.unawaited(e);
    if (!ts.isIdentifier(value) && !ts.isCallExpression(value)) return null;
    const d = ts.isIdentifier(value) ? (await this.declsOf(value))[0] : null;
    if (d && this.spreading.has(d)) {
      this.meets(d);
      return null;
    }
    return this.writtenInit(value, k, names, links);
  }

  // What the sets named before something that gives the caller's method whenever there is one still do: they are left
  // to the callers that name none, and the method is not dropped.
  overridden(sets) {
    return sets.filter((set) => !set.dropped).map((set) => ({ ...set, fill: true }));
  }

  // The value a literal's entry writes out, null for a method or accessor.
  entryValue(prop) {
    if (this.ts.isPropertyAssignment(prop)) return prop.initializer;
    return this.ts.isShorthandPropertyAssignment(prop) ? prop.name : null;
  }

  // The one constant method the object a spread gives names; null when it has none.
  async spreadMethod(expr, property, env = new Map(), depth = 0) {
    const ts = this.ts;
    const e = this.unawaited(expr);
    const helper = ts.isCallExpression(e) && depth < MAX_COPY_HOPS ? await this.oneReturn(e) : null;
    if (helper) return this.spreadMethod(helper.returned, property, this.bindParams(helper.fn, e.arguments, env), depth + 1);
    const found = await this.objectLiteralOf(e, env, 0);
    const prop = found && (await this.literalProperty(found.object, property, found.env));
    return prop && prop.value && !prop.ambiguous ? this.methodText(prop.value) : null;
  }

  // The sets of a method entry or write at `at` that stores `value` (null: none that can be read): none where it keeps
  // the method `k` gives, a fill where it only defaults it, else its constant; a `? :` is read branch by branch, and a
  // variable that is assigned again with all its assignments.
  async methodSets(at, value, k, property, fill = false, depth = 0) {
    const ts = this.ts;
    if (!value || depth > MAX_COPY_HOPS || this.outOfInitSteps()) return [this.setAt(at, null, fill)];
    const e = unwrap(ts, value);
    const given = (x) => this.givenMethod(x, k, property);
    const d = ts.isIdentifier(e) ? (await this.declsOf(e))[0] : null;
    const variable = d && (ts.isVariableDeclaration(d) || ts.isBindingElement(d)) && ts.isIdentifier(d.name);
    // A variable a pattern assignment gives the caller's method is read as a destructured one is.
    const taken = variable ? await given(e) : undefined;
    let writes = variable ? await this.assignmentsOf(d) : [];
    if (taken !== undefined) writes = writes.filter((write) => !write.pattern);
    if (writes.length > 0) {
      // A destructured `method` starts as the caller's.
      let initial = [this.droppedAt(d)];
      if (taken !== undefined) initial = taken ? [this.setAt(at, await this.methodText(taken), true)] : [];
      else if (ts.isBindingElement(d)) initial = [this.setAt(at, null, fill)];
      else if (d.initializer) initial = await this.methodSets(at, d.initializer, k, property, fill, depth + 1);
      return this.overwritten(initial, writes, k, property, depth);
    }
    const kept = await this.keptMethod(e, given);
    if (kept !== undefined) return kept ? this.methodSets(at, kept, k, property, true, depth + 1) : [];
    if (!ts.isConditionalExpression(e)) return [this.setAt(at, await this.methodText(e), fill)];
    const out = [];
    for (const [branch, holds] of [[e.whenTrue, true], [e.whenFalse, false]]) {
      const sets = await this.methodSets(at, branch, k, property, fill, depth + 1);
      out.push(...this.within({ holders: [], sets }, await this.givenWhen([[e.condition, holds]], k, property)).sets);
    }
    return out;
  }

  // The names in its file that write the variable `d`.
  async writingNames(d) {
    let ids = this.writeIds.get(d);
    if (!ids) {
      ids = [];
      const targets = this.writeTargets(d.getSourceFile()).get(d.name.text) || [];
      await this.checker.prefetchSymbols(targets);
      for (const id of targets) if ((await this.declsOf(id))[0] === d) ids.push(id);
      this.writeIds.set(d, ids);
    }
    return ids;
  }

  // The assignments to the variable `d`, each { at, value, fill, own, pattern }: `value` null for one that is no plain
  // assignment, `own` keptMethod of a value that reads the variable itself, `pattern` what a destructuring assignment
  // takes it from.
  async assignmentsOf(d) {
    let out = this.assignments.get(d);
    if (!out) this.assignments.set(d, (out = await this.readAssignments(d)));
    return out;
  }

  async readAssignments(d) {
    const ts = this.ts;
    const K = ts.SyntaxKind;
    const out = [];
    for (const id of await this.writingNames(d)) {
      const c = parentThroughTransparent(ts, id);
      const n = c && c.parent;
      const pattern = this.patternSource(id);
      const plain = !pattern && n && ts.isBinaryExpression(n) && n.left === c.node && [K.EqualsToken, K.BarBarEqualsToken, K.QuestionQuestionEqualsToken].includes(n.operatorToken.kind);
      const value = plain ? n.right : null;
      const self = async (x) => (ts.isIdentifier(x) && (await this.declsOf(x))[0] === d ? null : undefined);
      out.push({ at: plain ? n : id, value, fill: Boolean(this.fillOf(id).fill), own: value ? await this.keptMethod(value, self) : undefined, pattern });
    }
    return out;
  }

  // The right side of the destructuring assignment that writes `name`, as `args` in `[a, b] = args` and `init` in
  // `({ a: b = 1 } = init)`; null for any other write.
  patternSource(name) {
    const ts = this.ts;
    const literal = (node) => ts.isArrayLiteralExpression(node) || ts.isObjectLiteralExpression(node);
    for (let node = name; node.parent; node = node.parent) {
      const up = node.parent;
      if (ts.isBinaryExpression(up)) {
        if (up.operatorToken.kind !== ts.SyntaxKind.EqualsToken || up.left !== node) return null;
        if (literal(node)) return up.right;
      } else if (!(literal(up) || ts.isPropertyAssignment(up) || ts.isShorthandPropertyAssignment(up) || ts.isSpreadElement(up) || ts.isSpreadAssignment(up))) return null;
    }
    return null;
  }

  // The declaration `let { … } = from` that the variable `d`, read at `use`, is first given its value as: one
  // destructuring assignment of an object pattern, on every run of the block that declares it, before `use` and before
  // every other write. { from, key, fallback } for a property, which may be assigned again as a declared one may;
  // { holder, takes } as restOf answers for a `...rest` that nothing assigns again; else null.
  async takenByAssignment(d, use, property = "method") {
    const ts = this.ts;
    if (!ts.isVariableDeclaration(d) || d.initializer) return null;
    const writes = await this.assignmentsOf(d);
    const patterns = writes.filter((w) => w.pattern);
    if (patterns.length !== 1) return null;
    const id = patterns[0].at;
    let element = id.parent;
    // `{ a: b = 1 }`
    const fallback = ts.isBinaryExpression(element) && element.left === id ? element.right : null;
    if (fallback) element = element.parent;
    const pattern = element.parent;
    const assignment = pattern.parent;
    if (!ts.isObjectLiteralExpression(pattern) || !ts.isBinaryExpression(assignment) || assignment.left !== pattern) return null;
    const statement = ts.isParenthesizedExpression(assignment.parent) ? assignment.parent.parent : assignment.parent;
    if (!ts.isExpressionStatement(statement) || statement.parent !== d.parent.parent.parent || use.pos < statement.end) return null;
    // A `var` of a block that may not run is read after it too.
    if (!(d.parent.flags & ts.NodeFlags.Let) && !ts.isSourceFile(statement.parent) && !ts.isFunctionLike(statement.parent.parent)) return null;
    const from = unwrap(ts, assignment.right);
    if (writes.some((w) => w !== patterns[0] && w.at.pos < statement.end)) return null;
    if (ts.isSpreadAssignment(element)) {
      if (writes.length > 1) return null;
      const takes = pattern.properties.find((x) => x !== element && [null, property].includes(x.name ? nameText(ts, x.name) : null));
      return { holder: { initializer: from }, takes: takes || null };
    }
    return { from, key: nameText(ts, element.name), fallback: fallback || element.objectAssignmentInitializer || null };
  }

  // What a destructuring assignment gives the target `node` where its source is written out, as the `{…}` of
  // `[a] = [{…}]` and `({ a } = { a: {…} })`; else null.
  assignedElement(node) {
    const ts = this.ts;
    const up = node.parent;
    const source = (pattern) => {
      const assignment = pattern.parent;
      const value = ts.isBinaryExpression(assignment) && assignment.left === pattern ? assignment.right : this.assignedElement(pattern);
      return value && unwrap(ts, value);
    };
    if (ts.isArrayLiteralExpression(up)) {
      const from = source(up);
      const at = up.elements.indexOf(node);
      return from && ts.isArrayLiteralExpression(from) && !from.elements.slice(0, at + 1).some((x) => ts.isSpreadElement(x)) ? from.elements[at] || null : null;
    }
    const keyed = (ts.isPropertyAssignment(up) && up.initializer === node) || ts.isShorthandPropertyAssignment(up);
    const from = keyed ? source(up.parent) : null;
    if (!from || !ts.isObjectLiteralExpression(from) || from.properties.some((x) => ts.isSpreadAssignment(x))) return null;
    const held = from.properties.findLast((x) => nameText(ts, x.name) === nameText(ts, up.name));
    if (!held) return null;
    return ts.isPropertyAssignment(held) ? held.initializer : ts.isShorthandPropertyAssignment(held) ? held.name : null;
  }

  // What the sets `initial` of a method become under its later `writes` ({ at, value, fill, own }). A write that keeps
  // the caller's method, made whenever the caller names one, leaves `initial` to the callers that name none.
  async overwritten(initial, writes, k, property, depth = 0) {
    let sets = initial;
    const written = [];
    for (const w of writes) {
      if (this.outOfInitSteps()) break;
      let made;
      if (this.memberWrites.removes(w.at)) made = [this.droppedAt(w.at)];
      else if (w.own !== undefined) made = w.own ? [this.setAt(w.at, await this.methodText(w.own), true)] : [];
      else {
        made = await this.methodSets(w.at, w.value, k, property, w.fill, depth + 1);
        const keeps = w.value && (await this.keptMethod(w.value, (x) => this.givenMethod(x, k, property))) !== undefined;
        if (keeps && (await this.alwaysWhenNamed(w.at, k, property))) sets = this.overridden(sets);
      }
      written.push(...this.within({ holders: [], sets: made }, await this.reachedWhen(w.at, k.parent, k, property)).sets);
    }
    return [...sets, ...written];
  }

  setAt(at, value, fill) {
    return { at, file: this.pathOf(at), value, fill };
  }

  // The method a literal that is no copy of the init names, as a set; null when it names none.
  async literalMethod(expr, property) {
    const literal = unwrap(this.ts, expr);
    if (!this.ts.isObjectLiteralExpression(literal)) return null;
    const prop = await this.literalProperty(literal, property);
    return prop.value && !prop.ambiguous ? this.setAt(literal, await this.methodText(prop.value), false) : null;
  }

  isObjectAssign(call) {
    return calledMember(this.ts, call) === "Object.assign";
  }

  // { holder, takes } of a `...rest` element of an object pattern: the parameter or variable the pattern takes apart,
  // and the element that takes `property` out of the rest, or has a key that cannot be read, if any. Else null.
  restOf(element, property = "method", unassigned = false) {
    const ts = this.ts;
    if (!ts.isBindingElement(element) || !element.dotDotDotToken || !ts.isObjectBindingPattern(element.parent)) return null;
    const holder = element.parent.parent;
    if (!ts.isParameter(holder) && !(ts.isVariableDeclaration(holder) && (unassigned || this.isConstDeclaration(holder)))) return null;
    const takes = element.parent.elements.find((x) => x !== element && [null, property].includes(nameText(ts, x.propertyName || x.name)));
    return { holder, takes: takes || null };
  }

  // restOf the variable `d` that `use` reads, also for a `let` rest that nothing assigns again, and for the rest one
  // pattern assignment takes.
  async restTaken(d, use, property) {
    if (!this.ts.isBindingElement(d)) return this.takenByAssignment(d, use, property);
    return this.restOf(d, property, (await this.assignmentsOf(d)).length === 0);
  }

  // What the init parameter `k` gives `e` as its method: null for `init.method`, the default of the element for a
  // destructured `method`, undefined when `e` is neither.
  async givenMethod(e, k, property) {
    const ts = this.ts;
    const mayHold = (expr) => this.isInit(expr, k, property);
    // `init && init.method` is the method, or nothing without an init.
    if (ts.isBinaryExpression(e) && e.operatorToken.kind === ts.SyntaxKind.AmpersandAmpersandToken && (await mayHold(e.left))) {
      return this.givenMethod(unwrap(ts, e.right), k, property);
    }
    if (ts.isPropertyAccessExpression(e) || ts.isElementAccessExpression(e)) {
      return this.calleeName(e)?.text === property && (await mayHold(e.expression)) ? null : undefined;
    }
    const d = ts.isIdentifier(e) ? (await this.declsOf(e))[0] : null;
    if (d && ts.isVariableDeclaration(d)) {
      const taken = await this.takenByAssignment(d, e);
      return taken?.key === property && (await mayHold(taken.from)) ? taken.fallback : undefined;
    }
    if (!d || !ts.isBindingElement(d) || d.dotDotDotToken || !ts.isObjectBindingPattern(d.parent)) return undefined;
    if (nameText(ts, d.propertyName || d.name) !== property) return undefined;
    const from = d.parent.parent;
    const own = from === k || (ts.isVariableDeclaration(from) && from.initializer && (await mayHold(from.initializer)));
    return own ? d.initializer || null : undefined;
  }

  // Whether `expr` gives the init `k`, a rest of it that keeps `property`, or a copy that has `property` from the init
  // alone.
  async isInit(expr, k, property, depth = 0) {
    return this.asking(expr, `init ${k.pos} ${property}`, false, () => this.readIsInit(expr, k, property, depth));
  }

  async readIsInit(expr, k, property, depth) {
    const ts = this.ts;
    if (depth > MAX_COPY_HOPS) return false;
    if ((await this.memberWrites.holdersOf(expr)).includes(k)) return !(await this.mayBeOther(expr, k));
    const id = unwrap(ts, expr);
    const d = ts.isIdentifier(id) ? (await this.declsOf(id))[0] : null;
    const rest = d && this.restOf(d, property);
    if (rest) return !rest.takes && (rest.holder === k || Boolean(rest.holder.initializer && (await this.isInit(rest.holder.initializer, k, property, depth + 1))));
    const made = d && this.isConstDeclaration(d) && ts.isIdentifier(d.name) && d.initializer ? unwrap(ts, d.initializer) : id;
    if (!ts.isObjectLiteralExpression(made) || !made.properties.some((p) => ts.isSpreadAssignment(p))) return false;
    for (const p of made.properties) {
      if (ts.isSpreadAssignment(p)) {
        if (!(await this.isInit(p.expression, k, property, depth + 1))) return false;
      } else if ([property, UNKNOWN_KEY].includes(await this.propertyName(p))) return false;
    }
    // A write of the method on the copy is not one of the init, so any tells them apart. Another member counts where
    // the copy may have it by the time `expr` reads it.
    const except = property === "method" ? null : async (write) => (await this.standsAfter(write, expr)) || (await this.asksFor(write, property));
    return !(await this.memberWrites.findWrite([made], property, { except }));
  }

  // What `value` makes of the method `given` reads: null when it keeps it, in capitals or as it is, else the value a
  // missing one gets; undefined when it is not that method. `given` answers as givenMethod does.
  async keptMethod(value, given, depth = 0) {
    const ts = this.ts;
    const K = ts.SyntaxKind;
    if (depth > MAX_COPY_HOPS) return undefined;
    const e = unwrap(ts, value);
    const own = await given(e);
    if (own !== undefined) return own;
    const kept = (x) => this.keptMethod(x, given, depth + 1);
    if (ts.isAwaitExpression(e)) return kept(e.expression);
    if (ts.isBinaryExpression(e) && [K.BarBarToken, K.QuestionQuestionToken].includes(e.operatorToken.kind)) {
      const left = await kept(e.left);
      return left === undefined ? undefined : left || e.right;
    }
    if (ts.isBinaryExpression(e) && e.operatorToken.kind === K.AmpersandAmpersandToken) {
      return (await given(unwrap(ts, e.left))) === undefined ? undefined : kept(e.right);
    }
    if (ts.isConditionalExpression(e)) {
      const then = (await given(unwrap(ts, e.condition))) === undefined ? undefined : await kept(e.whenTrue);
      return then === undefined ? undefined : then || e.whenFalse;
    }
    if (ts.isIdentifier(e)) {
      const d = (await this.declsOf(e))[0];
      return d && this.isConstDeclaration(d) && ts.isIdentifier(d.name) && d.initializer ? kept(d.initializer) : undefined;
    }
    if (!ts.isCallExpression(e)) return undefined;
    const callee = unwrap(ts, e.expression);
    // `fetch` upper-cases the methods it knows, and the analysis reads a method in capitals.
    if (ts.isPropertyAccessExpression(callee) && ["toUpperCase", "toLowerCase"].includes(callee.name.text)) return kept(callee.expression);
    // A helper of the program with one return: it is passed the method and returns it recased.
    if (e.arguments.length !== 1) return undefined;
    const passed = await kept(e.arguments[0]);
    if (passed === undefined) return undefined;
    const helper = await this.oneReturn(e);
    const param = helper && helper.fn.parameters[0];
    if (!param) return undefined;
    const isParam = async (x) => (ts.isIdentifier(x) && (await this.declsOf(x))[0] === param ? null : undefined);
    const inside = await this.keptMethod(helper.returned, isParam, depth + 1);
    return inside === undefined ? undefined : passed || inside || param.initializer || null;
  }

  // keptMethod of a write `o.m = value` that reads `o.m`.
  async writtenMethodKept({ at, value }) {
    const ts = this.ts;
    if (!value || ts.isCallExpression(at)) return undefined;
    const isMember = async (e) => {
      const access = ts.isPropertyAccessExpression(e) || ts.isElementAccessExpression(e);
      const same = access && this.calleeName(e)?.text === this.writtenMember(at) && unwrap(ts, e.expression).getText() === unwrap(ts, at.expression).getText();
      return same ? null : undefined;
    };
    return this.keptMethod(value, isMember);
  }

  // Whether `node` is written inside a declaration of the client `spec`.
  isInClient(node, spec) {
    for (let p = node.parent; p; p = p.parent) if (this.clientByDecl.get(p) === spec) return true;
    return false;
  }

  whyChanged(change, spec) {
    const { member, file, line } = this.writtenAt(change);
    let what = `the init ${change.may ? "may be changed" : "is changed"} inside ${spec.label}`;
    if (change.unsent) what = `what ${spec.label} requests its URL with cannot be read`;
    if (change.sender) what = `${spec.label} may send its URL another way`;
    if (change.dropped) what = `${spec.label} ${change.may ? "may not" : "does not"} pass the ${change.whole ? "init" : "init's method"} on`;
    return `${what}, \`${member}\` at ${this.repoPath(file)}:${line}`;
  }

  // An expression that evaluates to an object literal: the literal itself or a
  // const (or bound parameter) whose value is one.
  async objectLiteralOf(expr, env, depth) {
    const ts = this.ts;
    const e = unwrap(ts, expr);
    if (depth > this.req.limits.max_eval_depth) return null;
    if (ts.isObjectLiteralExpression(e)) return { object: e, env };
    if (ts.isIdentifier(e)) {
      const decl = (await this.declsOf(e))[0];
      if (!decl) return null;
      if (ts.isParameter(decl) && env.has(decl)) {
        const bound = env.get(decl);
        if (!bound.expr || (ts.isIdentifier(decl.name) && (await this.isReassigned(decl.name, () => null, e)))) return null;
        return await this.objectLiteralOf(bound.expr, bound.env, depth + 1);
      }
      if (this.isConstDeclaration(decl) && decl.initializer) return await this.objectLiteralOf(decl.initializer, env, depth + 1);
    }
    return null;
  }

  // A property's name; a computed key is evaluated (`[K]` with a const K),
  // and UNKNOWN_KEY when it has no single string value.
  async propertyName(prop, env = new Map()) {
    const ts = this.ts;
    const name = prop.name;
    if (!name) return null;
    if (ts.isIdentifier(name) || ts.isStringLiteral(name) || ts.isNoSubstitutionTemplateLiteral(name) || ts.isNumericLiteral(name)) {
      return name.text;
    }
    if (!ts.isComputedPropertyName(name)) return null;
    return await this.constantKey(name.expression, env);
  }

  // The one string a computed key evaluates to, or UNKNOWN_KEY. Each is read in a context of its own, where neither the
  // depth limit nor `ctx.stack` sees a key that depends on itself, so this is Tarjan's walk: every key of a circle is
  // unreadable, whichever of them is asked for first, and none of them is read twice. A key met again from a question
  // about a write is read again, as `memberWrites.evaluated` ends that circle.
  async constantKey(expr, env = new Map()) {
    const depth = this.memberWrites.depth;
    const outer = this.openKeys.get(expr);
    if (outer?.depth === depth) {
      this.keyReader.low = Math.min(this.keyReader.low, outer.index);
      this.keyReader.circular ||= outer === this.keyReader;
      return UNKNOWN_KEY;
    }
    const index = this.keyReads.length;
    const reading = { expr, depth, outer, index, low: index, circular: false };
    const reader = this.keyReader;
    this.openKeys.set(expr, reading);
    this.keyReads.push(reading);
    this.keyReader = reading;
    let key = UNKNOWN_KEY;
    try {
      key = await this.evaluateKey(expr, env);
    } finally {
      this.keyReader = reader;
      // The first key of a circle closes it; the others stay open until then, for whoever meets them again.
      if (reading.low === index) {
        const circle = this.keyReads.splice(index);
        for (const each of circle) {
          if (each.outer) this.openKeys.set(each.expr, each.outer);
          else this.openKeys.delete(each.expr);
        }
        if (circle.length > 1 || reading.circular) key = UNKNOWN_KEY;
      } else {
        reader.low = Math.min(reader.low, reading.low);
        key = UNKNOWN_KEY;
      }
    }
    return key;
  }

  async evaluateKey(expr, env) {
    const ctx = this.newContext({ propFlow: false, record: false });
    const texts = new Set();
    for (const v of await this.evalExpr(expr, env, ctx, 0)) {
      const parts = compress(v.parts);
      if (parts.length > 1 || (parts.length === 1 && parts[0].text === undefined)) return UNKNOWN_KEY;
      texts.add(parts.length ? parts[0].text : "");
    }
    return texts.size === 1 ? [...texts][0] : UNKNOWN_KEY;
  }

  // The last top-level property called `name` (`value`, null when absent),
  // and whether a later spread or unreadable computed key may set it too
  // (`ambiguous`, with `cause` naming which), or something writes it (`write`).
  // `unset` is the method a client uses where the object gives none, for a
  // reader of the method: a write of the method it would read anyway leaves it.
  async propertyValue(object, name, env = new Map(), depth = 0, unset = null, except = null) {
    const found = await this.literalProperty(object, name, env, depth);
    const given = found.value !== null && !found.ambiguous;
    const has = given && this.stillHas([found.value]);
    const stated = unset === null ? null : given ? found.value : unset;
    const write = await this.memberWrites.findWrite([object], name, { has, stated, except, lacks: this.lackedBy(object, env) });
    if (write) Object.assign(found, { ambiguous: true, cause: "write", write });
    return found;
  }

  // propertyValue of the literal as it is written, whatever writes it later.
  async literalProperty(object, name, env = new Map(), depth = 0) {
    const found = { value: null, ambiguous: false, cause: null, spread: null, write: null };
    for (const prop of object.properties) await this.foldProperty(found, prop, name, env, depth);
    return found;
  }

  // Updates `found` with one property, in source order: a later definition
  // of `name` replaces an earlier one, a spread that may define it or an
  // unreadable computed key makes it ambiguous.
  async foldProperty(found, prop, name, env, depth) {
    const ts = this.ts;
    if (ts.isSpreadAssignment(prop)) {
      const set = !found.ambiguous && (await this.spreadMayDefine(prop.expression, name, env, depth + 1));
      if (set) {
        found.ambiguous = true;
        found.cause = "spread";
        found.spread = prop;
        found.write = set.write || null;
      }
      return;
    }
    const key = await this.propertyName(prop, env);
    if (key === UNKNOWN_KEY) {
      found.ambiguous = true;
      found.cause = "computed key";
      return;
    }
    if (key !== name) return;
    if (ts.isPropertyAssignment(prop)) found.value = prop.initializer;
    else if (ts.isShorthandPropertyAssignment(prop)) found.value = prop.name;
    else found.value = null;
    found.ambiguous = found.value === null;
    found.cause = found.ambiguous ? "method or accessor" : null;
  }

  // False only when every object the spread can produce lacks `name`, as in
  // `...(reason == null ? {} : { body })`; { write } when one is written. A function of the program is read through
  // every return, with its parameters bound, and marked in `env` while it is read; one value that cannot be read may
  // have the member. `awaited`: the value is the one a promise gives.
  async spreadMayDefine(expr, name, env, depth, awaited = false) {
    const ts = this.ts;
    const e = unwrap(ts, expr);
    if (depth > this.req.limits.max_eval_depth) return true;
    if (this.givesNothing(e) || this.keepsItsMember(e)) return false;
    const any = async (values, inner = env, wait = awaited) => {
      for (const value of values) {
        const may = await this.spreadMayDefine(value, name, inner, depth + 1, wait);
        if (may) return may;
      }
      return false;
    };
    const choices = choicesOf(ts, e);
    if (choices) return any(choices.filter((choice) => !choice.falsy).map((choice) => choice.value));
    // A parameter the client's maker, or a helper's call, passes nothing for spreads nothing.
    const param = ts.isIdentifier(e) && env.size > 0 ? (await this.declsOf(e))[0] : null;
    if (param && env.get(param)?.missing && (await this.assignmentsOf(param)).length === 0) return false;
    if (ts.isAwaitExpression(e)) return any([e.expression], env, true);
    if (ts.isCallExpression(e)) {
      if (this.isObjectAssign(e)) return any(e.arguments);
      const helper = await this.helperOf(e);
      if (!helper || env.has(helper.fn)) return true;
      // A promise spreads no member of what it gives.
      if (!awaited && helper.fn.modifiers?.some((m) => m.kind === ts.SyntaxKind.AsyncKeyword)) return false;
      // Not every write on a call's result is followed, so what the helper did not make may have been changed.
      if ((await this.memberWrites.handedBack(helper.fn)).some((back) => !back.parameter)) return true;
      return any(helper.returns, this.bindParams(helper.fn, e.arguments, env).set(helper.fn, null));
    }
    const access = ts.isIdentifier(e) || ts.isPropertyAccessExpression(e) || ts.isElementAccessExpression(e);
    // What is written to a member may spread that member again, so a question judges each member, and each object
    // written to one, once.
    const asked = `judged ${name}`;
    const judged = env.get(asked) || new Set();
    const read = access && this.memberRead(e) !== null ? await this.memberWrites.readKey(e) : null;
    if (read !== null && judged.has(read)) return false;
    // Whether the object has the member is what is asked here.
    const write = access ? await this.writeOf(e, name, false) : null;
    if (write) return { write };
    if (this.memberRead(e) !== null && (await this.keyReplaces(e))) return true;
    const found = await this.objectLiteralOf(e, env, depth + 1);
    if (found) {
      const prop = await this.propertyValue(found.object, name, found.env, depth + 1);
      return prop.write ? prop : prop.value !== null || prop.ambiguous;
    }
    const decl = ts.isIdentifier(e) ? (await this.declsOf(e))[0] : null;
    if (decl && this.isConstDeclaration(decl) && ts.isIdentifier(decl.name) && decl.initializer) return any([decl.initializer]);
    // `...options.init`, a member of what a parameter is given, or a name or a rest a pattern takes from one.
    const taken = await this.takenFrom(e, name, env, depth);
    if (taken?.whole) return any([taken.whole], taken.env);
    if (taken) {
      const member = await this.propertyValue(taken.object, taken.name, taken.env, depth + 1);
      if (!member.ambiguous) {
        // A member that is left out, or `undefined`, takes the pattern's default.
        if (member.value && !isUndefinedValue(ts, unwrap(ts, member.value))) return any([member.value], taken.env);
        return taken.fallback ? any([taken.fallback]) : false;
      }
      if (ts.isIdentifier(e)) return member.write ? { write: member.write } : true;
    }
    // Each request that spreads a member would judge every value written to it: asked with nothing bound and no
    // question open, the answer is one.
    const kept = env.size === 0 && typeof read === "string" && this.memberWrites.depth === 0 ? `${name} ${depth} ${awaited} ${read}` : null;
    if (kept !== null && this.spreadAnswers.has(kept)) return this.spreadAnswers.get(kept);
    const sources = await this.memberWrites.sourcesOf(e);
    let may = !this.privateLacks(e, name);
    if (sources !== null) {
      if (read !== null) judged.add(read);
      const fresh = sources.filter((source) => !judged.has(source));
      for (const source of fresh) judged.add(source);
      may = await any(fresh, env.has(asked) ? env : new Map(env).set(asked, judged));
    }
    if (kept !== null) this.spreadAnswers.set(kept, may);
    return may;
  }

  // Whether `e` is the `this.m` that `this.m = { ...this.m, … };` spreads: it keeps what the member held, which the
  // member's other values give.
  keepsItsMember(e) {
    const ts = this.ts;
    const thisMember = (node) => ts.isPropertyAccessExpression(node) && node.expression.kind === ts.SyntaxKind.ThisKeyword;
    const spread = thisMember(e) && wrappedValue(ts, e).parent;
    if (!spread || !ts.isSpreadAssignment(spread)) return false;
    const made = wrappedValue(ts, spread.parent);
    const a = made.parent;
    const stated = ts.isBinaryExpression(a) && a.right === made && a.operatorToken.kind === ts.SyntaxKind.EqualsToken && ts.isExpressionStatement(a.parent);
    return stated && thisMember(a.left) && a.left.name.text === e.name.text;
  }

  // Whether `x.#f`, or a member of its literal such as `x.#f.init`, gives no member `name` to what it is spread into.
  // Only the text of the class that declares the field can reach it: one object literal there is all it is given, and
  // otherwise it is spread or has a member read, as is what leads to the member.
  privateLacks(e, name) {
    const ts = this.ts;
    const keys = [];
    let access = e;
    for (; ts.isPropertyAccessExpression(access) && !ts.isPrivateIdentifier(access.name); access = unwrap(ts, access.expression)) keys.unshift(access.name.text);
    if (!ts.isPropertyAccessExpression(access) || !ts.isPrivateIdentifier(access.name)) return false;
    const field = (member) => ts.isPropertyDeclaration(member) && member.name.text === access.name.text;
    let cls = access.parent;
    while (cls && !(ts.isClassLike(cls) && cls.members.some(field))) cls = cls.parent;
    const declared = cls?.members.find(field);
    if (!declared || declared.modifiers?.some((modifier) => modifier.kind === ts.SyntaxKind.Decorator)) return false;
    // Whether the use of `node`, which `depth` of the keys lead to, leaves what it holds and what is under that.
    const leaves = (node, depth) => {
      const { node: held, parent: p } = parentThroughTransparent(ts, node);
      // A copy of an object that leads to the member shares it.
      if (ts.isSpreadAssignment(p)) return depth === keys.length;
      if (!(ts.isPropertyAccessExpression(p) || ts.isElementAccessExpression(p)) || p.expression !== held || this.isWriteTarget(p)) return false;
      const key = depth < keys.length ? this.calleeName(p)?.text : undefined;
      if (depth < keys.length && key === undefined) return false;
      if (depth < keys.length && key === keys[depth]) return leaves(p, depth + 1);
      // A call of the member, in parentheses or as a tag too, gives it the object as `this`.
      const { node: callee, parent: use } = parentThroughTransparent(ts, p);
      return !(ts.isCallExpression(use) && use.expression === callee) && !(ts.isTaggedTemplateExpression(use) && use.tag === callee);
    };
    const values = declared.initializer ? [declared.initializer] : [];
    let only = true;
    walkNodes(ts, cls, (node) => {
      if (!ts.isPropertyAccessExpression(node) || node.name.text !== access.name.text || leaves(node, 0)) return;
      const { node: held, parent: p } = parentThroughTransparent(ts, node);
      const assigned = ts.isBinaryExpression(p) && p.left === held && p.operatorToken.kind === ts.SyntaxKind.EqualsToken && node.expression.kind === ts.SyntaxKind.ThisKeyword;
      if (assigned && ts.isExpressionStatement(p.parent) && ts.isConstructorDeclaration(p.parent.parent.parent)) values.push(p.right);
      else only = false;
    });
    // A getter runs on a read and could write the object; a spread or a computed key would have to be followed.
    const plain = (member) => (ts.isPropertyAssignment(member) || ts.isShorthandPropertyAssignment(member) || ts.isMethodDeclaration(member)) && !ts.isComputedPropertyName(member.name);
    let literal = only && values.length === 1 && unwrap(ts, values[0]);
    for (const key of keys) {
      if (!literal || !ts.isObjectLiteralExpression(literal) || !literal.properties.every(plain)) return false;
      const given = literal.properties.findLast((member) => member.name.text === key);
      literal = given && ts.isPropertyAssignment(given) && unwrap(ts, given.initializer);
    }
    return Boolean(literal && ts.isObjectLiteralExpression(literal) && literal.properties.every((member) => plain(member) && member.name.text !== name));
  }

  // The member `a.m` or `a["m"]` reads, else null.
  memberRead(e) {
    const ts = this.ts;
    const access = ts.isPropertyAccessExpression(e) || (ts.isElementAccessExpression(e) && ts.isStringLiteralLike(unwrap(ts, e.argumentExpression)));
    return access ? this.calleeName(e).text : null;
  }

  // Whether a write under a key that cannot be read (`o[k] = v`) may replace the member `e` reads on an object the
  // program writes out.
  async keyReplaces(e) {
    for (const holder of await this.memberWrites.holdersOf(e.expression)) {
      for (const write of await this.memberWrites.unreadableOn(holder)) {
        if (this.memberWrites.copiedBy(write.at) || this.memberWrites.removes(write.at)) continue;
        if ((await this.writeNames(write.at, this.memberRead(e))) !== false) return true;
      }
    }
    return false;
  }

  // What `e` reads of what a parameter bound in `env` is given: { object, env, name, fallback } of the member it is,
  // for `p.name` and for a name an object pattern takes from `p`, with the pattern's default; { whole, env } for the
  // pattern's rest, which has `property` as what is given does, unless the pattern takes that. null for anything else.
  async takenFrom(e, property, env, depth) {
    const ts = this.ts;
    let from = null;
    let name = null;
    let fallback = null;
    let rest = false;
    if (ts.isPropertyAccessExpression(e)) [from, name] = [unwrap(ts, e.expression), e.name.text];
    else if (ts.isIdentifier(e)) {
      const d = (await this.declsOf(e))[0];
      if (!d || !ts.isBindingElement(d) || !ts.isObjectBindingPattern(d.parent) || (await this.assignmentsOf(d)).length > 0) return null;
      const holder = d.parent.parent;
      if (ts.isParameter(holder)) from = holder;
      else if (ts.isVariableDeclaration(holder) && holder.initializer) from = unwrap(ts, holder.initializer);
      rest = Boolean(d.dotDotDotToken);
      if (!rest) [name, fallback] = [nameText(ts, d.propertyName || d.name), d.initializer || null];
      else if (d.parent.elements.some((x) => x !== d && [null, property].includes(nameText(ts, x.propertyName || x.name)))) return null;
    }
    if (!from || (!rest && name === null)) return null;
    const param = ts.isParameter(from) ? from : ts.isIdentifier(from) ? (await this.declsOf(from))[0] : null;
    const bound = param && env.get(param);
    if (!bound?.expr || (await this.assignmentsOf(param)).length > 0) return null;
    if (rest) return { whole: bound.expr, env: bound.env };
    const given = await this.objectLiteralOf(bound.expr, bound.env, depth + 1);
    return given && { ...given, name, fallback };
  }

  async walkClientReferences(src) {
    if (src.isTest) return;
    // Every client call has been read by now, so the references left to check
    // are known before the first is resolved, and are resolved together.
    const references = [];
    const escapes = await this.moduleEscapesOf(src);
    const packaged = await this.packageNamesOf(src);
    walkNodes(this.ts, src.sf, (node) => {
      if (escapes) escapes.visit(node);
      if (packaged && (this.ts.isVariableDeclaration(node) || this.ts.isBindingElement(node)) && this.ts.isIdentifier(node.name)) {
        const from = node.initializer && unwrap(this.ts, node.initializer);
        if (this.packageSpecOf(node) || (from && this.ts.isIdentifier(from) && packaged.has(from.text))) packaged.add(node.name.text);
      }
      // `const { post } = require("axios")`: no name holds the instance, so no reference to one says it.
      if (packaged && this.ts.isVariableDeclaration(node) && node.initializer && this.ts.isObjectBindingPattern(node.name)) {
        const taken = unwrap(this.ts, node.initializer);
        const imported =
          this.ts.isPropertyAccessExpression(taken) && taken.name.text === "default" ? this.importedNamespace(unwrap(this.ts, taken.expression)) : null;
        const from = imported ?? this.requiredDefault(taken);
        const spec = this.packageClients.find((each) => each.package === from && each.export === "default");
        if (spec && this.takesRequestMember(node.name)) this.addUnresolved(src, node, spec.label, "client_reference_not_called");
      }
      const name = this.referenceName(node);
      if (name === null || this.handledRefs.has(name) || !this.isValueReference(node)) return;
      if (packaged && name === node && !this.isMemberAccess(node) && packaged.has(name.text)) {
        references.push(node);
        return;
      }
      const isDefault = name.text === "default" && this.isMemberAccess(name) && this.hasDefaultClient();
      if (!isDefault && !this.clientNames.has(name.text)) return;
      if (!isDefault && this.isMemberAccess(name) && !this.mayBeProperty(name.text)) return;
      // A file that writes or reads its own `exports.default` loads nothing; a call of it is read as a call.
      const read = isDefault ? this.accessPath(name.parent) : null;
      if (read && this.ownExportPath(read)?.length === 1) return;
      references.push(node);
    });
    await this.checker.prefetchSymbols(references);
    for (const node of references) await this.clientReferenceAt(node, src);
    if (escapes) await this.reportModuleEscapes(src, escapes);
  }

  // The names this file holds a package instance by, starting with what it imports; null without a package client.
  async packageNamesOf(src) {
    if (this.packageClients.length === 0) return null;
    const ts = this.ts;
    const names = new Set();
    for (const statement of src.sf.statements) {
      if (!ts.isImportDeclaration(statement) || !statement.importClause) continue;
      const { name, namedBindings } = statement.importClause;
      const named = namedBindings && ts.isNamedImports(namedBindings) ? namedBindings.elements.map((el) => el.name) : [];
      const bindings = [name, namedBindings && ts.isNamespaceImport(namedBindings) ? namedBindings.name : null, ...named];
      for (const binding of bindings) if (binding && (await this.packageClientOf(binding))) names.add(binding.text);
    }
    return names;
  }

  // A module whose default is a client is read as `m.default`, `m["default"]` or `{ default: f } = m` only where `m` is
  // proven to be it, so a module that is used any other way (passed on, stored, called, held by a `let`) is reported
  // where it escapes: a namespace, a `require()` or `import()` result, an `export * as ns` member, or a `.then`
  // parameter. Candidates are picked by their syntax before the checker is asked about any of them.
  // Called from the walk of walkClientReferences, so the file is read once: the collector sees every node, and
  // reportModuleEscapes then resolves what it found. Null where the file can hold none.
  async moduleEscapesOf(src) {
    if (!this.hasDefaultClient()) return null;
    const ts = this.ts;
    const { names } = this.moduleNames();
    const holders = [];
    for (const statement of src.sf.statements) {
      if (!ts.isImportDeclaration(statement) || !statement.importClause) continue;
      const { name, namedBindings } = statement.importClause;
      const specifier = statement.moduleSpecifier.text;
      const add = (id, decl, kind) => holders.push({ name: id, decl, proven: true, module: () => this.importedModule(src.sf, specifier, kind, () => this.moduleOf(id, 0)) });
      if (name && (await this.importsDefaultHolder(src.sf, specifier))) add(name, statement.importClause, "default");
      if (namedBindings && ts.isNamespaceImport(namedBindings)) add(namedBindings.name, namedBindings, "*");
      else if (namedBindings) for (const el of namedBindings.elements) if (names.has((el.propertyName || el.name).text)) add(el.name, el, (el.propertyName || el.name).text);
    }
    const values = [];
    const copies = [];
    // Where each imported holder is named, found in the same walk.
    const occurrences = new Map(holders.map((h) => [h.name.text, []]));
    const K = ts.SyntaxKind;
    const tracked = occurrences.size > 0;
    const visit = (node) => {
      switch (node.kind) {
        case K.Identifier:
          if (tracked && occurrences.has(node.text)) occurrences.get(node.text).push(node);
          break;
        case K.VariableDeclaration:
          if (ts.isIdentifier(node.name) && node.initializer) {
            const holder = { name: node.name, decl: node, module: () => this.moduleOf(node.initializer, 0) };
            if (this.isModuleValueShape(node.initializer, false)) holders.push(holder);
            else if (this.isModuleValueShape(node.initializer, true)) copies.push(holder);
          }
          break;
        case K.Parameter:
          if (ts.isIdentifier(node.name) && this.thenCallOf(node)) holders.push({ name: node.name, decl: node, module: () => this.moduleOfThenParameter(node, 0) });
          break;
        case K.CallExpression:
        case K.PropertyAccessExpression:
          if (this.isModuleValueShape(node, false)) values.push(node);
          break;
      }
    };
    return { holders, values, copies, occurrences, visit };
  }

  async reportModuleEscapes(src, { holders, values, copies, occurrences }) {
    const ts = this.ts;
    // A copy of another name (`const d2 = d`) is a holder only when that name is one, as far as the syntax shows.
    const known = new Set(holders.map((h) => h.name.text));
    for (let grew = true; grew; ) {
      grew = false;
      for (const copy of copies) {
        const from = unwrap(ts, copy.decl.initializer);
        if (ts.isIdentifier(from) && known.has(from.text) && !holders.includes(copy)) {
          known.add(copy.name.text);
          holders.push(copy);
          grew = true;
        }
      }
    }
    for (const holder of holders) await this.reportHolderUses(src, holder, holder.proven ? occurrences.get(holder.name.text) : null);
    for (const value of values) await this.reportValueEscape(src, value);
  }

  // Whether the module `specifier` names, from `sf`, is known to default-export a holder while moduleNames is built:
  // a relative path by its file name, any other specifier by what resolveBareReexports resolved.
  isDefaultHolderFile(sf, specifier) {
    const { defaultBases, defaultFiles } = this.moduleNameIndex;
    return isRelative(specifier) ? defaultBases.has(moduleBase(specifier)) : defaultFiles.has(this.resolvedReexports.get(specifierKey(sf, specifier)));
  }

  // The file a bare specifier resolves to from the importing file's directory, once per directory and specifier: a
  // `paths` alias, a `baseUrl` path or a package link can resolve differently from each directory.
  resolveBare(sf, specifier) {
    const key = specifierKey(sf, specifier);
    let found = this.bareResolutions.get(key);
    if (found === undefined) {
      found = this.compiler.resolveFileName(specifier, sf.fileName).then((file) => (file ? this.canonical(file) : null));
      this.bareResolutions.set(key, found);
    }
    return found;
  }

  // The bare specifiers of `export { default } from "@alias"` are resolved, together, before anything reads
  // moduleNames, which is synchronous. A declared package is skipped unless a file of the program has its name.
  async resolveBareReexports() {
    const ts = this.ts;
    const bases = new Set(this.readSources.map((src) => moduleBase(src.sf.fileName)));
    const pending = [];
    const resolves = (src, specifier) => {
      // A specifier written without quotes does not parse to a string.
      if (typeof specifier !== "string" || isRelative(specifier) || (this.isPackageImport(specifier) && !bases.has(moduleBase(specifier)))) return;
      pending.push(this.resolveBare(src.sf, specifier).then((file) => this.resolvedReexports.set(specifierKey(src.sf, specifier), file)));
    };
    const exportsLocalName = (st) =>
      (ts.isExportAssignment(st) && !st.isExportEquals && ts.isIdentifier(unwrap(ts, st.expression))) ||
      (ts.isExportDeclaration(st) && !st.moduleSpecifier && st.exportClause && ts.isNamedExports(st.exportClause)) ||
      (ts.isVariableStatement(st) && (st.modifiers || []).some((m) => m.kind === ts.SyntaxKind.ExportKeyword) && st.declarationList.declarations.some((d) => d.initializer && ts.isIdentifier(unwrap(ts, d.initializer))));
    this.eachSource(this.readSources, (src) => {
      const defaultImports = [];
      for (const statement of src.sf.statements) {
        if (ts.isImportDeclaration(statement) && statement.importClause?.name) defaultImports.push(statement.moduleSpecifier.text);
        if (!ts.isExportDeclaration(statement) || !statement.moduleSpecifier || !statement.exportClause || !ts.isNamedExports(statement.exportClause)) continue;
        if (statement.exportClause.elements.some((el) => (el.propertyName || el.name).text === "default")) resolves(src, statement.moduleSpecifier.text);
      }
      // A default import is read by moduleNames only in a file that exports something from a name of its own.
      if (defaultImports.length > 0 && src.sf.statements.some(exportsLocalName)) for (const specifier of defaultImports) resolves(src, specifier);
    });
    await Promise.all(pending);
    this.reexportsResolved = true;
  }

  // Whether `specifier`, imported by `sf`, names a file whose default is a module holder. A relative path is matched
  // by file name alone; any other specifier that is no declared package, or shares its name with such a file, is
  // resolved with the program's own module resolution. An ordinary package import costs nothing.
  async importsDefaultHolder(sf, specifier) {
    const { defaultBases, defaultFiles } = this.moduleNames();
    if (defaultFiles.size === 0) return false;
    if (isRelative(specifier)) return defaultBases.has(moduleBase(specifier));
    if (this.isPackageImport(specifier) && !defaultBases.has(moduleBase(specifier))) return false;
    const file = await this.resolveBare(sf, specifier);
    return file !== null && defaultFiles.has(file);
  }

  // Whether an identifier may be something other than a read of the binding its name means: a declaration, a key, a
  // member name, an export specifier. These need the checker; any other occurrence is a read.
  mayDeclare(id) {
    const parent = id.parent;
    return Boolean(parent) && (parent.name === id || parent.propertyName === id || parent.label === id || (this.ts.isQualifiedName(parent) && parent.right === id));
  }

  // The module `load` gives for `specifier`, only when its default is a client or may be one, once per module and
  // kind of load. The same specifier from one directory names one file.
  importedModule(sf, specifier, kind, load) {
    const key = `${specifierKey(sf, specifier)}\0${kind}`;
    let found = this.importedModuleCache.get(key);
    if (found === undefined) {
      found = (async () => {
        const moduleSym = await load();
        if (!moduleSym) return null;
        // An unproven load gives what `require` does, so the `default` of a file that assigns `module.exports` is read
        // also where the checker lists none.
        const whole = kind === "unproven" && this.fileFacts((await moduleSym.declarationNodes())[0]).wholeExports.length > 0;
        return (await (whole ? this.clientExport(moduleSym, "default") : this.defaultHeld(moduleSym))) ? moduleSym : null;
      })();
      this.importedModuleCache.set(key, found);
    }
    return found;
  }

  // An `import()` or `require()` call, an `export * as ns` member read, or, as an initializer, an identifier,
  // each possibly under `await` or a cast.
  isModuleValueShape(expr, orIdentifier) {
    const ts = this.ts;
    let e = unwrap(ts, expr);
    while (ts.isAwaitExpression(e)) e = unwrap(ts, e.expression);
    if (ts.isCallExpression(e)) {
      const callee = e.expression;
      return callee.kind === ts.SyntaxKind.ImportKeyword || (ts.isIdentifier(callee) && callee.text === "require");
    }
    if (ts.isPropertyAccessExpression(e)) return this.moduleNames().names.has(e.name.text);
    return orIdentifier && ts.isIdentifier(e);
  }

  // What the files export as a module, read from their top-level statements alone: `names` are the member names that
  // may hold one (`export * as n from`, `export const m = await import("./x")`, `export const n = ns`,
  // `export { ns as n }`, an import of such a name exported again), and `defaultBases` the file names whose default is
  // one (`export default m`). A name is a candidate for the checker only if it is here.
  moduleNames() {
    if (this.moduleNameIndex === undefined) {
      if (!this.reexportsResolved) throw new Error("moduleNames was read before resolveBareReexports");
      const ts = this.ts;
      const names = new Set();
      const defaultBases = new Set();
      const defaultFiles = new Set();
      this.moduleNameIndex = { names, defaultBases, defaultFiles };
      const isExport = (n) => (n.modifiers || []).some((m) => m.kind === ts.SyntaxKind.ExportKeyword);
      let size = -1;
      while (size !== names.size + defaultBases.size + defaultFiles.size) {
        size = names.size + defaultBases.size + defaultFiles.size;
        this.eachSource(this.sources, (src) => {
          const locals = new Set();
          const base = moduleBase(src.sf.fileName);
          const addDefault = () => {
            defaultBases.add(base);
            defaultFiles.add(this.canonical(src.sf.fileName));
          };
          for (const statement of src.sf.statements) {
            if (ts.isImportDeclaration(statement) && statement.importClause) {
              const { name, namedBindings } = statement.importClause;
              if (name && this.isDefaultHolderFile(src.sf, statement.moduleSpecifier.text)) locals.add(name.text);
              if (namedBindings && ts.isNamespaceImport(namedBindings)) locals.add(namedBindings.name.text);
              else if (namedBindings) for (const el of namedBindings.elements) if (names.has((el.propertyName || el.name).text)) locals.add(el.name.text);
            } else if (ts.isExportDeclaration(statement) && statement.exportClause && ts.isNamespaceExport(statement.exportClause)) {
              names.add(statement.exportClause.name.text);
            } else if (ts.isExportDeclaration(statement) && statement.moduleSpecifier && statement.exportClause && ts.isNamedExports(statement.exportClause)) {
              for (const el of statement.exportClause.elements) {
                const imported = (el.propertyName || el.name).text;
                if (!(imported === "default" ? this.isDefaultHolderFile(src.sf, statement.moduleSpecifier.text) : names.has(imported))) continue;
                if (el.name.text === "default") addDefault();
                else names.add(el.name.text);
              }
            }
          }
          for (const statement of src.sf.statements) {
            if (ts.isVariableStatement(statement)) {
              for (const d of statement.declarationList.declarations) {
                const init = d.initializer && unwrap(ts, d.initializer);
                if (!ts.isIdentifier(d.name) || !init || !(this.isModuleValueShape(init, false) || (ts.isIdentifier(init) && locals.has(init.text)))) continue;
                locals.add(d.name.text);
                if (isExport(statement)) names.add(d.name.text);
              }
            } else if (ts.isExportAssignment(statement)) {
              const e = unwrap(ts, statement.expression);
              if (!statement.isExportEquals && ts.isIdentifier(e) && locals.has(e.text)) addDefault();
            } else if (ts.isExportDeclaration(statement) && !statement.moduleSpecifier && statement.exportClause && ts.isNamedExports(statement.exportClause)) {
              for (const el of statement.exportClause.elements) {
                if (!locals.has((el.propertyName || el.name).text)) continue;
                if (el.name.text === "default") addDefault();
                else names.add(el.name.text);
              }
            }
          }
        });
      }
    }
    return this.moduleNameIndex;
  }

  async reportHolderUses(src, { name, decl, module, proven }, occurrences) {
    const ts = this.ts;
    const moduleSym = await module();
    if (!moduleSym || (!proven && !(await this.defaultHeld(moduleSym)))) return;
    // A `let` or `var` that is assigned again may hold another value by the time it is read, so even its member reads
    // are not followed.
    const fixed = !(await this.isRewritten(name, decl));
    const uses = [];
    const consider = (node) => void (node !== name && !(fixed && this.isNamespaceRead(node)) && uses.push(node));
    if (occurrences) occurrences.forEach(consider);
    else walkNodes(ts, src.sf, (node) => void (ts.isIdentifier(node) && node.text === name.text && consider(node)));
    // An import binding is the only thing its name can mean unless the file declares the name again.
    const shadowed = !occurrences || occurrences.some((o) => o !== name && this.mayDeclare(o));
    const own = shadowed ? await this.rawDeclOf(name) : null;
    for (const use of uses) {
      if (!shadowed || (await this.rawDeclOf(use)) === own) await this.addUnproven(src, use, name.text, use);
    }
  }

  // A module value that is neither read by member nor kept in a holder of its own: an argument, a return value,
  // a `.then` callback that is no inline function.
  async reportValueEscape(src, node) {
    const ts = this.ts;
    const moduleSym = await this.moduleOf(node, 0);
    if (!moduleSym || !(await this.defaultHeld(moduleSym))) return;
    let c = { node, parent: node.parent };
    while (c.parent && (ts.isAwaitExpression(c.parent) || isTransparent(ts, c.parent))) {
      c = { node: c.parent, parent: c.parent.parent };
    }
    const { node: at, parent } = c;
    const label = ts.isPropertyAccessExpression(node) ? node.name.text : "import";
    if (ts.isPropertyAccessExpression(parent) && parent.expression === at) {
      const call = parent.name.text === "then" && parent.parent;
      const callback = call && ts.isCallExpression(call) ? call.arguments[0] : null;
      if (callback && !ts.isArrowFunction(unwrap(ts, callback)) && !ts.isFunctionExpression(unwrap(ts, callback))) this.addUnresolved(src, callback, label, "client_not_resolved");
      return;
    }
    if (ts.isElementAccessExpression(parent) && parent.expression === at) return;
    if (ts.isExpressionStatement(parent) || ts.isVariableDeclaration(parent)) return;
    this.addUnresolved(src, node, label, "client_not_resolved");
  }

  // The symbol an identifier names; for a shorthand `({ x } = v)` the variable `x`, not the property.
  async symbolAt(id) {
    const parent = id.parent;
    return parent && this.ts.isShorthandPropertyAssignment(parent) && parent.name === id
      ? this.checker.getShorthandAssignmentValueSymbol(parent)
      : this.checker.getSymbolAtLocation(id);
  }

  async checkerDecl(id) {
    const sym = await this.symbolAt(id);
    return sym ? (await sym.declarationNodes())[0] : null;
  }

  async rawDeclOf(id) {
    const decl = await this.checkerDecl(id);
    const shared = await this.sharedGlobal(id, decl);
    return shared ? shared.own || shared.first : decl;
  }

  // `m.name`, `m["name"]`, `const { a } = m` and `const n = m` read members of the module, or copy it into a holder of
  // its own, which is checked on its own.
  isNamespaceRead(id) {
    const ts = this.ts;
    const parent = id.parent;
    if (ts.isPropertyAccessExpression(parent)) return parent.expression === id;
    if (ts.isElementAccessExpression(parent)) return parent.expression === id && ts.isStringLiteralLike(unwrap(ts, parent.argumentExpression));
    if (ts.isVariableDeclaration(parent)) {
      return parent.initializer === id && (ts.isObjectBindingPattern(parent.name) || (ts.isIdentifier(parent.name) && this.isConstDeclaration(parent)));
    }
    if (ts.isQualifiedName(parent)) return parent.left === id;
    return ts.isTypeNode(parent) || ts.isTypeQueryNode(parent) || ts.isImportClause(parent) || ts.isNamespaceImport(parent) || ts.isExportSpecifier(parent);
  }

  async clientReferenceAt(node, src) {
    const name = this.referenceName(node);
    // `api.interceptors.request.use(…)` registers a hook with axios, whatever the clients are called.
    if (this.isMemberAccess(node) && this.calleeName(unwrap(this.ts, node.parent.expression))?.text === "interceptors") return;
    // `a.#f` names its member through the access; a callee name resolves on its own.
    const target = this.ts.isPrivateIdentifier(node) ? node.parent : node;
    // A package instance passed whole is as often set up (`axiosRetry(axios)`) as requested with, so only a request
    // member read without a call is reported.
    const instance = this.isMemberAccess(node) ? null : await this.packageClientOf(target);
    if (instance) {
      if (!this.insideDeclarations(node, this.clientByDecl) && (await this.instanceMemberUse(target)) === "request") {
        this.addUnresolved(src, target, instance.label, "client_reference_not_called");
      }
      return;
    }
    const spec = await this.clientOf(this.isMemberAccess(node) ? node.parent : target);
    if (!spec || this.insideDeclarations(node, this.clientByDecl) || this.isModuleExportsBinding(node) || this.isExportOfReference(node)) return;
    if (this.isExportPlaceholder(node) || (await this.isOwnExportOf(node, spec))) return;
    // `const f = api.get` names a request member, not the instance, so `f`
    // is not followed: the reference itself is what is reported.
    // `const { get } = m.default` takes the members from the access, not from the name `default` in it, so it is no
    // alias that is followed.
    const access = this.isMemberAccess(node) ? parentThroughTransparent(this.ts, node.parent) : null;
    const pattern = access && this.ts.isVariableDeclaration(access.parent) ? access.parent.name : null;
    const taken = Boolean(pattern) && this.ts.isObjectBindingPattern(pattern) && this.takesRequestMember(pattern);
    let use = null;
    if (spec !== UNRESOLVED && spec.kind === "instance") use = taken ? "request" : await this.instanceMemberUse(target);
    // An unproven name has members to request with only where some client is an instance.
    const unproven = spec === UNRESOLVED && taken && this.configured.some(([, each]) => each.kind === "instance");
    if (use === "setup" || (use === null && !unproven && this.isAliasInitializer(node))) return;
    if (spec === UNRESOLVED) {
      if (name.text === "default" && this.isOnlyTested(node.parent)) return;
      if (!(await this.isPrivateElsewhere(name))) await this.addUnproven(src, target, name.text, target);
    } else if (!this.subclassedSpecs.has(spec) && !(await this.provenMethodClient(name, spec))) {
      await this.addUnproven(src, target, name.text, target);
    } else this.addUnresolved(src, target, spec.label, "client_reference_not_called");
  }

  // `exports.json = client` is reported at `client`, as `module.exports = { json: client }` is.
  isExportOfReference(node) {
    const ts = this.ts;
    if (!this.isMemberAccess(node)) return false;
    const value = this.assignedTo(node.parent);
    const read = value && this.accessPath(node.parent);
    if (!read || this.ownExportPath(read)?.length !== 1) return false;
    const e = assignedValue(ts, value);
    return ts.isIdentifier(e) || ts.isPropertyAccessExpression(e);
  }

  // The `exports.f = void 0` that tsc and Babel write gives the client to nothing.
  isExportPlaceholder(node) {
    const ts = this.ts;
    if (!this.isMemberAccess(node)) return false;
    const value = this.assignedTo(node.parent);
    const read = value && this.accessPath(node.parent);
    return Boolean(read) && this.ownExportPath(read)?.length === 1 && ts.isVoidExpression(assignedValue(ts, value));
  }

  // Whether the reference is all that the client's own module gives `exports.f`, written once, in a file that only
  // ever writes its exports: `f` of the module is then the client, and its takes are followed as those of
  // `export { client as f }` are, so nothing is lost here.
  async isOwnExportOf(node, spec) {
    const ts = this.ts;
    const sf = node.getSourceFile();
    if (spec === UNRESOLVED || !this.configured.some(([decl, other]) => other === spec && decl.getSourceFile() === sf)) return false;
    const { node: given, parent } = parentThroughTransparent(ts, this.isMemberAccess(node) ? node.parent : node);
    if (!ts.isBinaryExpression(parent) || parent.right !== given || parent.operatorToken.kind !== ts.SyntaxKind.EqualsToken) return false;
    const read = this.accessPath(unwrap(ts, parent.left));
    const path = read && this.ownExportPath(read);
    if (path?.length !== 1 || this.fileFacts(sf).ownWrites.filter((write) => write.member === path[0]).length !== 1) return false;
    if (!this.onlyWritesExports(sf)) return false;
    const module = await this.asModule(await this.checker.getSymbolAtLocation(sf));
    return Boolean(module) && (await this.clientExport(module, path[0])) === spec;
  }

  // Whether no code can reach the file's exports but by loading it: each `exports` and `module` of it is written, in a
  // statement that keeps nothing of the value, is asked its `typeof`, or takes the mark `__esModule`, a whole export
  // object is a literal written there, and `this` is not read outside a function.
  onlyWritesExports(sf) {
    const ts = this.ts;
    let only = true;
    walkNodes(ts, sf, (node) => {
      if (node.kind === ts.SyntaxKind.ThisKeyword) {
        only &&= Boolean(ts.findAncestor(node.parent, (p) => ts.isClassLike(p) || (ts.isFunctionLike(p) && !ts.isArrowFunction(p))));
      } else if (ts.isIdentifier(node) && (node.text === "exports" || node.text === "module") && this.isCommonJsName(node)) {
        only &&= this.onlyWritesExportsAt(node);
      }
    });
    return only;
  }

  onlyWritesExportsAt(id) {
    const ts = this.ts;
    const assigns = (node) => ts.isBinaryExpression(node) && node.operatorToken.kind === ts.SyntaxKind.EqualsToken;
    if (ts.isTypeOfExpression(id.parent)) return true;
    let at = id;
    if (id.text === "module") {
      if (!isModuleExports(ts, id.parent)) return false;
      at = id.parent;
      if (ts.isTypeOfExpression(at.parent)) return true;
    }
    const call = at.parent;
    if (ts.isCallExpression(call) && call.arguments[0] === at && call.expression.getText() === "Object.defineProperty") {
      // It returns the object it marks.
      return Boolean(call.arguments[1]) && ts.isStringLiteral(call.arguments[1]) && call.arguments[1].text === "__esModule" && this.isDiscarded(call);
    }
    const member = (ts.isPropertyAccessExpression(at.parent) || ts.isElementAccessExpression(at.parent)) && at.parent.expression === at;
    if (member) at = at.parent;
    let written = at.parent;
    if (!assigns(written) || written.left !== at) return false;
    // `exports = module.exports = v` gives the value to the other of the two names.
    const named = (target) => isModuleExports(ts, target) || (ts.isIdentifier(target) && target.text === "exports");
    // An object made elsewhere may have another name, which a member written on it would reach.
    let value = written.right;
    while (assigns(value) && named(value.left)) value = value.right;
    if (!member && !ts.isObjectLiteralExpression(value)) return false;
    // So does each own export of a chain of placeholders, `exports.a = exports.b = void 0`.
    let given = value;
    while (assigns(given)) given = given.right;
    const chains = (target) => {
      if (named(target)) return true;
      const read = ts.isVoidExpression(given) && this.accessPath(target);
      return Boolean(read) && this.ownExportPath(read)?.length === 1;
    };
    while (assigns(written.parent) && written.parent.right === written && chains(written.parent.left)) written = written.parent;
    return this.isDiscarded(written);
  }

  // Whether the value `expr` reads is only discarded or tested, so nothing can come to call it.
  isOnlyTested(expr) {
    const ts = this.ts;
    const K = ts.SyntaxKind;
    const { node, parent } = parentThroughTransparent(ts, expr);
    if (ts.isExpressionStatement(parent) || ts.isTypeOfExpression(parent)) return true;
    if (ts.isIfStatement(parent) || ts.isWhileStatement(parent)) return parent.expression === node;
    if (ts.isConditionalExpression(parent)) return parent.condition === node;
    if (ts.isPrefixUnaryExpression(parent)) return parent.operator === K.ExclamationToken;
    if (ts.isBinaryExpression(parent) && [K.AmpersandAmpersandToken, K.BarBarToken, K.QuestionQuestionToken].includes(parent.operatorToken.kind)) {
      // The left of `&&` is only tested; any other operand is what the whole expression may give.
      return (parent.operatorToken.kind === K.AmpersandAmpersandToken && parent.left === node) || this.isOnlyTested(parent);
    }
    return ts.isBinaryExpression(parent) && [K.EqualsEqualsToken, K.EqualsEqualsEqualsToken, K.ExclamationEqualsToken, K.ExclamationEqualsEqualsToken].includes(parent.operatorToken.kind);
  }

  // `module.exports = { apiJson }` exports the client as `export { apiJson }` does: the importers' references are checked.
  isModuleExportsBinding(node) {
    const ts = this.ts;
    const parent = node.parent;
    const property = parent && (ts.isShorthandPropertyAssignment(parent) ? parent : ts.isPropertyAssignment(parent) && parent.initializer === node ? parent : null);
    return Boolean(property) && ts.isObjectLiteralExpression(property.parent) && this.isOnlyModuleExports(property.parent);
  }

  // The name node when `node` is an identifier or the string key of `a["f"]`.
  referenceName(node) {
    const ts = this.ts;
    if (ts.isIdentifier(node)) return node;
    const parent = node.parent;
    if (ts.isPrivateIdentifier(node) && parent && ts.isPropertyAccessExpression(parent) && parent.name === node) return node;
    if (ts.isStringLiteral(node) && parent && ts.isElementAccessExpression(parent) && parent.argumentExpression === node) {
      return node;
    }
    return null;
  }

  isValueReference(node) {
    const ts = this.ts;
    const parent = node.parent;
    if (!parent) return false;
    if (parent.name === node && !ts.isPropertyAccessExpression(parent) && !ts.isShorthandPropertyAssignment(parent)) return false;
    if (ts.isPropertyAssignment(parent) && parent.name === node) return false;
    // `{ apiJson: get }` in a destructuring names the property being read.
    if (ts.isBindingElement(parent) && parent.propertyName === node) return false;
    for (let p = parent; p; p = p.parent) {
      if (ts.isTypeNode(p) || ts.isImportDeclaration(p) || ts.isExportDeclaration(p) || ts.isImportEqualsDeclaration(p)) return false;
      if (ts.isStatement(p) || ts.isSourceFile(p)) break;
    }
    return true;
  }

  // `const f = apiJson` and `export default apiJson`: the alias's own
  // references are checked instead.
  isAliasInitializer(node) {
    const ts = this.ts;
    const parent = node.parent;
    const member = (ts.isPropertyAccessExpression(parent) && parent.name === node) || (ts.isElementAccessExpression(parent) && parent.argumentExpression === node);
    const target = member ? parent : node;
    const c = parentThroughTransparent(ts, target);
    if (!c) return false;
    if (ts.isExportAssignment(c.parent)) return true;
    return this.isConstDeclaration(c.parent) && c.parent.initializer === c.node;
  }

  async walkBuilderCalls(src) {
    if (this.builderByDecl.size === 0) return;
    const ts = this.ts;
    const calls = this.callsIn(src);
    const names = calls.map((call) => this.calleeName(call.expression));
    await this.checker.prefetchSymbols(names.filter((name) => name && this.builderNames.has(name.text)));
    for (const node of calls) {
      // A client call read it, or it is part of a builder call read before it.
      if (this.consumed.has(node)) continue;
      const builder = await this.builderOf(node.expression);
      if (!builder || this.insideDeclarations(node, this.builderByDecl) || this.insideDeclarations(node, this.clientByDecl)) continue;
      const ctx = this.newContext({ propFlow: true, record: false, src });
      ctx.read = new Set();
      const variants = await this.finishVariants(await this.evalExpr(node, new Map(), ctx, 0), ctx, src, node);
      // Of the calls it read, only those inside it are part of it: one a const holds, in this file or another, keeps
      // its own row, whichever of the two is walked first.
      for (const e of ctx.read) {
        if (!ts.isCallExpression(e) || (e.getSourceFile() === src.sf && e.pos >= node.pos && e.end <= node.end)) this.consumed.add(e);
      }
      // A builder only names a path; GET is the default, as for a client call without init.
      this.emitCall(src, node, node, variants, {
        kind: "builder",
        client: null,
        builder: builder.name,
        method: { method: "GET", source: "default" },
        unresolvedClient: builder.name,
      });
    }
  }

  // The top-level functions that pass their URL parameter on to a known
  // client unchanged (wrappers, which init proposes as `call` clients), and
  // the functions that pass a parameter on in a way no config expresses
  // (refused, each with the call that shows it), read in non-test sources.
  // Each round treats the wrappers of the round before as known clients, so
  // a chain `apiJson → apiRequest → fetch` is found from the inside out; the
  // rounds stop when a round finds the wrappers it started from.
  async proposeWrappers() {
    const baseDecls = new Map(this.clientByDecl);
    const baseNames = new Set(this.rootNames.get(this.clientNames));
    const settledNames = this.clientNames;
    const baseMade = new Map(this.madeClients);
    this.baseClientFns = new Set([...baseDecls.keys()].map((d) => (this.ts.isExportAssignment(d) ? this.clientFunction(d) : this.functionOfDecl(d))).filter(Boolean));
    // A global client written as the fallback of `??` or `||`, a property of its name defaulted by one, or a
    // value assigned or defaulted to a name (`let impl = fetch`, `{ fetch: f = fetch }`) or given to a property
    // (`{ fetch: f } = { fetch }`) may be called under another name; without any of these, no call needs the
    // callee evaluator.
    this.fallbackGlobals = new Set();
    for (const name of this.globalClients.keys()) {
      const escaped = name.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
      const fallback = new RegExp(`(?:\\?\\?|\\|\\||(?<![=!<>])=)\\s*${escaped}(?![\\w$])|\\.${escaped}\\s*(?:\\?\\?|\\|\\|)|[{,:]\\s*${escaped}\\s*[,}]`);
      if (this.sources.some((src) => !src.isTest && fallback.test(src.sf.getText()))) this.fallbackGlobals.add(name);
    }
    let known = new Map();
    let round = null;
    let settled = false;
    // A refusal holds for the rounds after it, so a cycle that makes and
    // unmakes a wrapper settles.
    let refusedSoFar = new Map();
    try {
      for (let depth = 0; depth <= this.req.limits.max_eval_depth && !settled; depth += 1) {
        this.clientByDecl = new Map(baseDecls);
        this.madeClients = new Map(baseMade);
        for (const w of known.values()) {
          for (const d of w.decls) {
            this.clientByDecl.set(d, w.spec);
            // `export default (url) => …` declares no function of its own.
            if (this.ts.isExportAssignment(d)) this.madeClients.set(d, { fn: w.fn, args: new Map() });
          }
        }
        this.clientNames = await this.aliasNames(new Set([...baseNames, ...[...known.values()].map((w) => w.calledAs)]));
        this.initUseCache = new Map();
        this.originCaches = null;
        round = await this.wrapperRound(refusedSoFar);
        refusedSoFar = round.refused;
        settled = round.wrappers.size === known.size && [...round.wrappers].every(([fn, w]) => known.has(fn) && known.get(fn).key === w.key);
        known = round.wrappers;
      }
    } finally {
      this.clientByDecl = baseDecls;
      this.madeClients = baseMade;
      this.clientNames = settledNames;
    }
    const patched = (await this.sendsThroughFetch(round.fetches)) ? round : null;
    const changed = patched ? [...round.changed.refused.values()].map((r) => ({ ...r, replaced: true })) : [];
    const refused = [...round.refused.values(), ...changed];
    const unproven_patches = patched ? [...round.unproven.refused.values()].map(({ file, line }) => ({ file, line })).sort((a, b) => (a.file < b.file ? -1 : a.file > b.file ? 1 : a.line - b.line)) : [];
    if (!settled) {
      const first = [...round.wrappers.values()][0];
      if (first) refused.push({
        file: first.file,
        line: first.line,
        name: first.label,
        why: `is part of a chain of wrappers deeper than ${this.req.limits.max_eval_depth}`,
      });
      return { wrappers: [], refused, unproven_patches, proven: new Map() };
    }
    // A wrapper some check below refuses, and the wrappers in a chain with it, are not proven.
    const unproven = new Set();
    for (const w of round.wrappers.values()) {
      const calls = (round.callsTo.get(w.fn) || []).filter((call) => !round.wrappers.has(round.forwardOf.get(call)));
      for (const { index, path } of w.spec.wrapper.provisions) {
        for (const call of calls) {
          const given = await this.providedArg(call, index, path, null, null, w.label);
          if (!given.refuse) continue;
          const src = this.sourceOf(call);
          refused.push({ file: this.pathOf(call), line: this.location(call, src).line, name: w.label, why: given.refuse, hand: true });
          unproven.add(w.fn);
          break;
        }
      }
    }
    const checked = new Map();
    // The innermost wrapper of a class, the one whose own forward reaches the injected fetch, names the refusal.
    const byDepth = [...round.wrappers.values()].sort((a, b) => a.spec.wrapper.fns.length - b.spec.wrapper.fns.length);
    for (const w of byDepth) {
      for (const construction of w.constructions) {
        const key = `${construction.cls.pos}:${this.pathOf(construction.cls)}:${construction.index}:${construction.path.join(".")}`;
        if (!checked.has(key)) {
          const found = await this.constructionRefusal(construction);
          checked.set(key, found);
          if (found) refused.push({ ...found, name: w.label });
        }
        if (checked.get(key)) unproven.add(w.fn);
      }
    }
    for (const w of round.wrappers.values()) {
      if (!w.provisionCheck) continue;
      for (const d of w.provisionCheck.params) {
        const escape = await this.initEscape(w.fn, d, w.provisionCheck.args);
        if (!escape) continue;
        const { src, call } = w.provisionCheck.fwd;
        refused.push({ file: src.path, line: this.location(call, src).line, name: w.label, why: `${escape}, which may hand it another client`, hand: true });
        unproven.add(w.fn);
        break;
      }
    }
    for (const w of round.wrappers.values()) {
      if (!w.initCheck) continue;
      const escape = await this.initEscape(w.fn, w.initCheck.k, w.initCheck.inits, null, null, true);
      if (escape) {
        const { src, call } = w.initCheck.fwd;
        refused.push({ file: src.path, line: this.location(call, src).line, name: w.label, why: `${escape}, so the method of its calls is not known` });
        unproven.add(w.fn);
      }
    }
    const endpointCalls = (w) => (round.callsTo.get(w.fn) || []).filter((call) => !round.wrappers.has(round.forwardOf.get(call)));
    for (const w of round.wrappers.values()) {
      // A wrapper that sets its own method ignores a further argument, which its config would read as the init.
      const extra = w.spec.wrapper.fixed ? endpointCalls(w).find((call) => call.arguments.length > w.spec.initArg) : undefined;
      if (!extra) continue;
      const src = this.sourceOf(extra);
      refused.push({
        file: this.pathOf(extra),
        line: this.location(extra, src).line,
        name: w.label,
        why: `sets the method (${w.spec.defaultMethod}) and takes only its URL, but this call passes more`,
      });
      unproven.add(w.fn);
    }
    // The inner wrappers of a chain are proven by what the outer ones pass them, and the outer ones by the inner.
    for (let grew = true; grew; ) {
      grew = false;
      for (const w of round.wrappers.values()) {
        if (!w.spec.wrapper.fns.some((fn) => unproven.has(fn))) continue;
        for (const fn of w.spec.wrapper.fns) {
          if (unproven.has(fn)) continue;
          unproven.add(fn);
          grew = true;
        }
      }
    }
    const proven = [...round.wrappers.values()].filter((w) => !unproven.has(w.fn));
    const wrappers = proven.map((w) => ({
      kind: w.spec.kind,
      export: w.cls || w.name,
      member: w.cls ? w.name : null,
      url_arg: w.spec.urlArg,
      init_arg: w.spec.initArg,
      default_method: w.spec.defaultMethod,
      base_path: w.spec.basePath,
      via: w.spec.wrapper.via,
      file: w.file,
      line: w.line,
      endpoint_calls: endpointCalls(w).length,
    }));
    return { wrappers, refused, unproven_patches, proven: new Map(proven.map((w) => [w.fn, w.spec])) };
  }

  // Whether one of the calls `fetches` of `fetch` may request this app: a replacement matters to no other client.
  async sendsThroughFetch(fetches) {
    for (const [call, spec] of fetches) {
      const url = await this.requestUrl(call, spec, null);
      if (url === null) continue;
      const ctx = this.newContext({ propFlow: false, record: false });
      const variants = await this.evalExpr(url.expr, url.env, ctx, 0);
      if (!variants.every((v) => isAbsoluteUrl(compress(v.parts)))) return true;
    }
    return false;
  }

  async wrapperRound(refused) {
    const round = { forwards: new Map(), refused: new Map(refused), callsTo: new Map(), forwardOf: new Map(), wrappers: new Map() };
    // The functions that hold a request for a replacement's caller, and those of them that pass it on unchanged.
    Object.assign(round, { asking: new Set(), passing: new Set() });
    Object.assign(round, { fetches: [], changed: { refused: new Map() }, unproven: { refused: new Map() } });
    for (const src of this.sourcesByPath) {
      if (src.isTest) continue;
      await this.guarded(src, async () => {
        const calls = this.callsIn(src);
        await this.checker.prefetchSymbols(this.clientCallQueries(calls));
        for (const call of calls) {
          let known = await this.knownClientCall(call);
          // A replacement of `fetch` makes no wrapper: it stands in the way only of what sends through `fetch`, and
          // only where it changes what its caller gave.
          if (known && known.spec !== UNRESOLVED && (await this.isReplacementRequest(call, known)) && !(await this.replacementIsCalled(call))) {
            const fn = this.enclosingFunction(call) || src.sf;
            const path = (await this.replacedPath(call, known))?.path;
            const host = this.replacementAround(call) || fn;
            if (path === KEPT) {
              round.asking.add(host);
              const sent = await this.methodSent(call, known);
              if (sent < FORCED) round.passing.add(host);
              if (sent === UNPROVEN) this.refuseWrapper(round.unproven, fn, src, call, "may change what is sent");
              else if (sent !== KEPT) this.refuseWrapper(round.changed, fn, src, call, SENDS[sent]);
              continue;
            }
            if (await this.isCallersRequest(call, known)) {
              round.asking.add(host);
              const around = this.replacementAround(call);
              if (path === FORCED && around && (await this.certainly(path, call, around)) === FORCED) {
                this.refuseWrapper(round.changed, fn, src, call, "sends the requests of a replaced global `fetch` to another URL than its caller gave");
              } else this.refuseWrapper(round.unproven, fn, src, call, "may change what is sent");
              continue;
            }
          }
          if (known?.reached && (known.applied || (await this.fetchIn(known.reached)) !== IS_FETCH)) known = null;
          if (!known && this.fallbackGlobals.size > 0) known = await this.injectedClientCall(call, src, round);
          if (!known || known.spec === UNRESOLVED) continue;
          if (this.isFetchSpec(known.spec)) round.fetches.push([call, known.spec]);
          if (known.spec.wrapper) {
            const list = round.callsTo.get(known.spec.wrapper.fn) || [];
            list.push(call);
            round.callsTo.set(known.spec.wrapper.fn, list);
          }
          await this.classifyForward(call, src, known, round);
        }
      });
    }
    await this.settleReplacements(round);
    for (const [fn, list] of round.forwards) {
      if (round.refused.has(fn)) continue;
      const result = await this.wrapperOf(fn, list, round);
      if (result !== null) round.wrappers.set(fn, result);
    }
    return round;
  }

  // A certain change beside a request that passes the caller's on unchanged, as a log of its URL is, is only named. So
  // is a replacement none of whose requests for its caller was found, as of `next(input, init)` in one a function makes.
  async settleReplacements(round) {
    if (this.replacedInput === null) this.replacedInput = await this.replacementInput();
    const among = async (fn, hosts) => {
      if (hosts.has(fn)) return true;
      for (const call of callsInside(this.ts, fn)) if (hosts.has(await this.calledFunction(call))) return true;
      return false;
    };
    // A snapshot: the loop moves entries out of the map.
    for (const [host, entry] of Array.from(round.changed.refused)) {
      await this.guardedAt(host, async () => {
        const fn = this.replacements.has(host) ? host : this.replacementAround(host);
        if (!fn || !(await among(fn, round.passing))) return;
        round.changed.refused.delete(host);
        if (!round.unproven.refused.has(host)) round.unproven.refused.set(host, { ...entry, why: "may change what is sent" });
      });
    }
    for (const fn of this.replacements) {
      const src = this.sourceOf(fn);
      if (!src || src.isTest) continue;
      await this.guarded(src, async () => {
        // One called by its own name is a client of those calls.
        if ((await among(fn, round.asking)) || (await this.replacementIsCalled(fn.body))) return;
        this.refuseWrapper(round.unproven, fn, src, fn, "may change what is sent");
      });
    }
  }

  // Records a known client call as a forward of the function whose
  // parameter is its URL, or refuses the function a call shows passes a
  // parameter on in a form no config expresses. A URL that starts with a
  // literal is a request site, whatever parameters it holds.
  async classifyForward(call, src, known, round) {
    const ts = this.ts;
    const { spec } = known;
    const url = await this.requestUrl(call, spec, known.verb);
    if (url === null) return;
    // The analysis reads this call at each call of the private method around it.
    if (!known.injected && (await this.forwardedReadsOf(call, spec, known.verb)) !== null) return;
    const ctx = this.newContext({ propFlow: false, record: false });
    const variants = (await this.evalExpr(url.expr, url.env, ctx, 0)).map((v) => compress(v.parts));
    const raw = codeSpan(truncate(url.expr.getText(), 80));
    const shape = this.forwardShape(variants);
    if (known.injected && shape === null) {
      // The route analysis reads no call of an injected client, so its other requests would go unseen.
      const fn = this.enclosingFunction(call);
      const name = codeSpan(truncate(call.expression.getText(), 40));
      const field = this.leadingThisField(url.expr);
      const lead = field && fn ? this.leadingFieldParam(fn, variants.length === 1 ? variants[0] : null) : null;
      const entry = lead ? await this.leadingFieldEntry(fn, lead, field, call, known) : null;
      const why = field
        ? `builds its URL from ${codeSpan(field)}, which init cannot read${entry ? "; a `method` client with `base_path` can name it" : ""}`
        : `makes a request through ${name}, a ${spec.label} it may be given, which no client config reads`;
      this.refuseWrapper(round, fn || src.sf, src, call, why, Boolean(entry), entry);
      return;
    }
    if (shape !== null) {
      const fn = shape.param.parent;
      if (!this.mayWrap(fn)) return;
      const top = this.topLevelFunction(fn) || this.classMethodOf(fn);
      if (!top) {
        const named = this.handNamed(fn);
        const what = named || `${this.unnamedKind(fn)}, which a client config cannot name`;
        this.refuseWrapper(round, fn, src, call, `passes its URL parameter to ${spec.label}, but is ${what}`, Boolean(named));
      } else if (url.options) {
        this.refuseWrapper(round, fn, src, call, `passes its URL parameter to ${spec.label} inside an options object, which a call client does not express`);
      } else if (spec.wrapper && spec.wrapper.fn === fn) {
        this.refuseWrapper(round, fn, src, call, "calls itself with its URL parameter, so the calls that reach a client cannot be told");
      } else if (spec.wrapper && spec.wrapper.fns.includes(fn)) {
        this.refuseWrapper(round, fn, src, call, `passes its URL parameter on in a cycle through ${spec.label}`);
      } else if (known.injected && known.provisions.some((given) => given.param.parent !== fn)) {
        const name = codeSpan(truncate(call.expression.getText(), 40));
        this.refuseWrapper(round, fn, src, call, `calls ${name}, which another function's parameter may replace`);
      } else {
        const list = round.forwards.get(fn) || [];
        // `url = "/api" + url; fetch(url)` passes on what the assignments give.
        const assigned = await this.assignedPrefix(url.expr, shape.param);
        const prefix = assigned ? assigned + shape.prefix : shape.prefix;
        list.push({ call, src, inner: known, prefix, assigned: Boolean(assigned), param: shape.param, top });
        round.forwards.set(fn, list);
        round.forwardOf.set(call, fn);
      }
      return;
    }
    const leading = variants.filter((parts) => parts.length > 0 && parts[0].hole !== undefined);
    if (leading.length === 0) return;
    const params = new Set();
    for (const parts of leading) for (const part of parts) if (part.hole !== undefined && part.param) params.add(part.param);
    if (params.size === 0) for (const p of await this.mentionedParams(url.expr, null)) params.add(p);
    for (const param of params) {
      const fn = param.parent;
      if (!fn || !ts.isFunctionLike(fn) || !this.mayWrap(fn)) continue;
      const lead = leading.map((parts) => parts[0]).find((part) => part.param === param);
      let why = `passes ${raw} to ${spec.label}, a URL that starts with a value init cannot read`;
      if (lead && (lead.propPath.length > 0 || !ts.isIdentifier(param.name))) {
        why = `takes its URL inside an object (${raw}), which a call client does not express`;
      } else if (lead) why = `builds the URL it passes to ${spec.label} from its parameter \`${param.name.text}\` (${raw})`;
      this.refuseWrapper(round, fn, src, call, why);
    }
  }

  // The parameter a URL is, alone or after a literal path prefix (`/api${p}`),
  // or null. A prefix that ends in "/" (`/users/${id}`) makes the parameter a
  // path segment, and one with a scheme another service: neither is a wrapper.
  forwardShape(variants) {
    const ts = this.ts;
    if (variants.length !== 1) return null;
    const parts = variants[0];
    let prefix = "";
    let hole = parts[0];
    if (parts.length === 2 && parts[0].text !== undefined) {
      prefix = parts[0].text;
      hole = parts[1];
    } else if (parts.length !== 1) return null;
    if (!hole || hole.hole === undefined || !hole.param || hole.propPath.length > 0) return null;
    if (!ts.isIdentifier(hole.param.name) || hole.param.dotDotDotToken) return null;
    if (prefix !== "" && (!startsWithPath([{ text: prefix }]) || isAbsoluteUrl([{ text: prefix }]) || prefix.endsWith("/") || /[?#]/.test(prefix))) {
      return null;
    }
    return { param: hole.param, prefix };
  }

  // A function whose parameters may make it a wrapper: not a component or a
  // hook (prop flow reads their parameters at their sites) and not a
  // configured client (its own requests are skipped where it is declared).
  mayWrap(fn) {
    const ts = this.ts;
    if (!ts.bodyOf(fn) || fn.getSourceFile().isDeclarationFile || this.baseClientFns.has(fn)) return false;
    return this.propFlowTarget(fn) === null;
  }

  // { decl, nameNode } of a top-level function a config can name: a function declaration, a module-level `const W =`
  // arrow or function expression, or the file's default export, whose `nameNode` is null where it is written without a
  // name. Null for any other function.
  topLevelFunction(fn) {
    const ts = this.ts;
    if (ts.isFunctionDeclaration(fn)) return ts.isSourceFile(fn.parent) ? { decl: fn, nameNode: fn.name || null } : null;
    if (!(ts.isArrowFunction(fn) || ts.isFunctionExpression(fn))) return null;
    const c = parentThroughTransparent(ts, fn);
    const decl = c && c.parent;
    if (decl && ts.isExportAssignment(decl) && !decl.isExportEquals) return { decl, nameNode: null };
    // `exports.api = …`, `module.exports["api"] = …`
    const exported = this.commonJsExport(fn);
    if (exported) return !exported.why && ts.isSourceFile(exported.assignment.parent.parent) ? { decl: exported.assignment.left, nameNode: this.calleeName(exported.assignment.left) } : null;
    if (!decl || !ts.isVariableDeclaration(decl) || decl.initializer !== c.node || !this.isConstDeclaration(decl) || !ts.isIdentifier(decl.name)) {
      return null;
    }
    const statement = decl.parent.parent;
    return statement && ts.isVariableStatement(statement) && ts.isSourceFile(statement.parent) ? { decl, nameNode: decl.name } : null;
  }

  // { assignment, why } of a function assigned to a member of the file's own exports in a statement of its own, `why`
  // saying what keeps a client config from reading it there, null where one does. null for any other function.
  commonJsExport(fn) {
    const ts = this.ts;
    const c = parentThroughTransparent(ts, fn);
    const assignment = c?.parent;
    if (!assignment || !ts.isBinaryExpression(assignment) || assignment.right !== c.node || !ts.isExpressionStatement(assignment.parent)) return null;
    const read = this.accessPath(assignment.left);
    const own = read && this.ownExportPath(read);
    const sf = fn.getSourceFile();
    const { isModule, ownWrites, wholeExports } = this.fileFacts(sf);
    if (!own || own.length > 1) return null;
    const [name] = own;
    let why = null;
    if (isModule) why = "an `exports` member written in a file that has `import` or `export`";
    else if (own.length === 0) why = "the whole `module.exports`";
    else if (name === null) why = "a CommonJS export under a computed key";
    else if (name === "default") why = "the `default` export of a CommonJS file";
    else if (ownWrites.filter((write) => sameMember(write.member, name)).length !== 1) why = "a CommonJS export written more than once";
    else if (!this.runsAtLoad(assignment.left)) why = "a CommonJS export that loading its file may not write";
    // The checker lists none beside a whole `module.exports`, and one written before it or on the `exports` it leaves
    // behind is no export.
    else if (wholeExports.length > 0) why = "an export of a CommonJS file that also assigns `module.exports` whole";
    return { assignment, why };
  }

  // { decl, nameNode, cls } of a method with a body in a named class at a module's top level, named by an
  // identifier or `#name`.
  classMethodOf(fn) {
    const ts = this.ts;
    const cls = fn.parent;
    if (!ts.isMethodDeclaration(fn) || !fn.body || !cls || !ts.isClassDeclaration(cls) || !cls.name || !ts.isSourceFile(cls.parent)) return null;
    return ts.isIdentifier(fn.name) || ts.isPrivateIdentifier(fn.name) ? { decl: fn, nameNode: fn.name, cls } : null;
  }

  // The parameter `arg` is, when a hand-written entry for the function `fn` around it could name the function:
  // a method of a top-level class or a top-level function whose own parameter the argument is.
  async handParam(fn, arg) {
    const ts = this.ts;
    const e = arg && unwrap(ts, arg);
    if (!fn || !e || !ts.isIdentifier(e) || !(this.classMethodOf(fn) || this.topLevelFunction(fn))) return null;
    const d = (await this.declsOf(e))[0];
    return d && ts.isParameter(d) && d.parent === fn && ts.isIdentifier(d.name) && !d.dotDotDotToken ? d : null;
  }

  // The URL parameter of a method whose URL is a `this` field and then one of its parameters
  // (`${this.base}${path}`), which a hand-written `method` client names with the field's `base_path`; else null.
  leadingFieldParam(fn, parts) {
    const ts = this.ts;
    if (!this.classMethodOf(fn) || !parts || parts.length !== 2) return null;
    const [lead, last] = parts;
    if (lead.hole === undefined || lead.param || last.hole === undefined) return null;
    const param = last.param;
    const plain = param && param.parent === fn && last.propPath.length === 0 && ts.isIdentifier(param.name) && !param.dotDotDotToken;
    return plain ? param : null;
  }

  // { export, member, url_arg, init_arg, default_method, field }: the keys of that entry short of its `base_path`,
  // when the method's init is read as a `call` client reads it (see forwardMethod); else null.
  async leadingFieldEntry(fn, param, field, call, inner) {
    const method = this.classMethodOf(fn);
    const urlArg = fn.parameters.indexOf(param);
    const m = await this.forwardMethod(call, inner, fn, param);
    if (m.refuse || (m.fixed && fn.parameters.length > urlArg + 1)) return null;
    const k = m.initParam;
    if (k && ((k.initializer && !(await this.methodlessLiteral(k.initializer))) || (await this.initEscape(fn, k, new Set([call.arguments[inner.spec.initArg]]), param.name.text, null, true)))) return null;
    return {
      export: method.cls.name.text,
      member: memberNameText(this.ts, method.nameNode),
      url_arg: urlArg,
      init_arg: m.fixed ? urlArg + 1 : fn.parameters.indexOf(m.initParam),
      default_method: m.fixed || m.method,
      field,
    };
  }

  // `this.base` when a URL starts with a field of `this`: alone, as the first piece of a template or of a `+` chain.
  leadingThisField(expr) {
    const ts = this.ts;
    const e = unwrap(ts, expr);
    if (ts.isTemplateExpression(e)) return e.head.text === "" ? this.leadingThisField(e.templateSpans[0].expression) : null;
    if (ts.isBinaryExpression(e) && e.operatorToken.kind === ts.SyntaxKind.PlusToken) return this.leadingThisField(e.left);
    const member = (ts.isPropertyAccessExpression(e) || ts.isElementAccessExpression(e)) && e.expression.kind === ts.SyntaxKind.ThisKeyword;
    return member && this.thisMemberName(e.expression) ? truncate(e.getText(), 40) : null;
  }

  // What a function no wrapper is made of is, where a hand-written entry finds it by name even so: a member of the
  // file's `module.exports = { … }`, or an export written inside a function or a block. null otherwise.
  handNamed(fn) {
    const ts = this.ts;
    const c = parentThroughTransparent(ts, fn);
    const property = ts.isMethodDeclaration(fn) ? fn : c && ts.isPropertyAssignment(c.parent) ? c.parent : null;
    if (property && property.parent === this.fileFacts(fn.getSourceFile()).wholeExports.at(-1)) return "a member of `module.exports`";
    const exported = this.commonJsExport(fn);
    if (exported && !exported.why) return "a CommonJS export written inside a function or a block";
    return this.isFactoryExport(fn) ? "an export that a UMD factory writes" : null;
  }

  // Whether `fn` is written to a member of the `exports` parameter of a factory passed to a function called in place,
  // where a hand-written entry reads it: one plain write in a JavaScript file that assigns no whole `module.exports`.
  isFactoryExport(fn) {
    const ts = this.ts;
    const c = parentThroughTransparent(ts, fn);
    const assignment = c?.parent;
    const writes = (node) => ts.isBinaryExpression(node) && node.operatorToken.kind === ts.SyntaxKind.EqualsToken;
    if (!assignment || !writes(assignment) || assignment.right !== c.node) return false;
    const member = (node) => {
      const at = this.accessPath(node);
      return at?.root.text === "exports" && at.path.length === 1 ? at.path[0] : null;
    };
    const read = this.accessPath(assignment.left);
    const name = member(assignment.left);
    const sf = fn.getSourceFile();
    const { isModule, wholeExports } = this.fileFacts(sf);
    if (name === null || name === "default" || isModule || wholeExports.length > 0 || !/\.[cm]?jsx?$/.test(sf.fileName)) return false;
    const factory = this.bindingScope(read.root.parent, "exports");
    if (!factory || !factory.parameters?.some((p) => ts.isIdentifier(p.name) && p.name.text === "exports")) return false;
    const passed = parentThroughTransparent(ts, factory);
    const call = passed?.parent;
    if (!call || !ts.isCallExpression(call) || !call.arguments.includes(passed.node)) return false;
    if (!ts.isFunctionExpression(unwrap(ts, call.expression))) return false;
    let written = 0;
    const count = (node) => {
      // `exports.f = void 0` is the placeholder tsc and Babel write, no value of its own.
      if (writes(node) && member(node.left) === name && !isUndefinedValue(ts, assignedValue(ts, node.right))) written += 1;
      ts.forEachChild(node, count);
    };
    count(factory);
    return written === 1;
  }

  unnamedKind(fn) {
    const ts = this.ts;
    if (ts.isMethodDeclaration(fn) || ts.isGetAccessor(fn) || ts.isSetAccessor(fn) || ts.isConstructorDeclaration(fn)) return "a method";
    const c = parentThroughTransparent(ts, fn);
    const holder = c && c.parent;
    if (holder && (ts.isPropertyAssignment(holder) || ts.isPropertyDeclaration(holder))) return "a method";
    if (ts.isSourceFile(fn.parent) || (holder && ts.isExportAssignment(holder))) return "a function without a name";
    const statement = holder && ts.isVariableDeclaration(holder) ? holder.parent.parent : null;
    if (statement && ts.isVariableStatement(statement) && ts.isSourceFile(statement.parent)) return "bound by let or var, which may be reassigned";
    return this.commonJsExport(fn)?.why || "a nested function or a returned closure";
  }

  // `hand`: the refusal is a client init cannot prove, which a hand-written config entry can still name.
  // `template`: the keys of that entry, when only its `base_path` is left for a person to fill in.
  refuseWrapper(round, fn, src, call, why, hand = false, template = null) {
    if (round.refused.has(fn)) return;
    const method = !this.ts.isSourceFile(fn) && this.classMethodOf(fn);
    round.refused.set(fn, {
      file: src.path,
      line: this.location(call, src).line,
      name: wellFormed(method ? `${method.cls.name.text}.${memberNameText(this.ts, method.nameNode)}` : (!this.ts.isSourceFile(fn) && callerName(this.ts, fn)) || (this.ts.isSourceFile(fn) ? "module code" : "an unnamed function")),
      why: wellFormed(why),
      hand,
      ...(template ? { template } : {}),
    });
  }

  // The wrapper a function's forwards make it, or null when one of them, or
  // an assignment to the parameters they pass on, refuses it.
  async wrapperOf(fn, forwards, round) {
    const ts = this.ts;
    const refuse = (fwd, why, hand = false) => {
      this.refuseWrapper(round, fn, fwd.src, fwd.call, why, hand);
      return null;
    };
    const described = [];
    for (const fwd of forwards) {
      const d = await this.forwardDescription(fwd, fn);
      if (d.refuse) return refuse(fwd, d.refuse, d.hand);
      described.push({ d, fwd });
    }
    const first = described[0];
    const other = described.find((x) => x.d.key !== first.d.key);
    if (other) {
      const line = this.location(first.fwd.call, first.fwd.src).line;
      return refuse(other.fwd, `passes its URL parameter on in two ways (this call and line ${line})`);
    }
    if (this.usesArguments(fn)) return refuse(first.fwd, "uses `arguments`, through which it may change what it passes on");
    const names = new Set([first.fwd.param.name.text]);
    if (first.d.initParam) for (const name of this.initBindings(first.d.initParam)) names.add(name.text);
    for (const { index } of first.d.provisions) names.add(fn.parameters[index].name.text);
    // The assignments that only prefix the URL are read into each forward's base path.
    if (described.every(({ fwd }) => fwd.assigned)) names.delete(first.fwd.param.name.text);
    const assigned = this.assignmentTo(fn, names);
    if (assigned) return refuse(first.fwd, `assigns to its parameter \`${assigned}\` before passing it on`);
    const provisionParams = [...new Set(first.d.provisions.map(({ index }) => fn.parameters[index]))];
    const provisionArgs = new Set(described.flatMap(({ d }) => d.provisionArgs));
    for (const d of provisionParams) {
      const escape = await this.initEscape(fn, d, provisionArgs, first.fwd.param.name.text);
      if (escape) return refuse(first.fwd, `${escape}, which may hand it another client`, true);
    }
    if (first.d.initParam) {
      const k = first.d.initParam;
      if (k.initializer && !(await this.methodlessLiteral(k.initializer))) {
        return refuse(first.fwd, `its init parameter's default ${codeSpan(truncate(k.initializer.getText(), 60))} may set the method`);
      }
      const inits = new Set(described.map(({ fwd }) => fwd.call.arguments[fwd.inner.spec.initArg]));
      // A call that also passes the URL parameter may be a forward to a wrapper of a later round (or the
      // function itself); proposeWrappers checks every wrapper again once the rounds settle.
      const escape = await this.initEscape(fn, k, inits, first.fwd.param.name.text, null, true);
      if (escape) return refuse(first.fwd, `${escape}, so the method of its calls is not known`);
    }
    const { top } = first.fwd;
    const sym = top.nameNode && (await this.checker.getSymbolAtLocation(top.nameNode));
    const decls = sym ? await sym.declarationNodes() : [top.decl];
    const own = this.sourceOf(fn);
    const name = top.nameNode ? memberNameText(ts, top.nameNode) : "default";
    const cls = top.cls ? top.cls.name.text : null;
    const label = cls ? `${cls}.${name}` : name;
    const { urlArg, initArg, defaultMethod, fixed, basePath, via, constructions } = first.d;
    return {
      fn,
      decls: decls.length ? decls : [top.decl],
      name,
      // The names that import a default export written without one are found from the module's default.
      calledAs: top.nameNode ? name : this.defaultKey(fn.getSourceFile().fileName),
      label,
      cls,
      constructions,
      key: first.d.key,
      file: this.pathOf(fn),
      line: this.location(top.nameNode || top.decl, own).line,
      spec: {
        kind: cls ? "method" : "call",
        module: null,
        package: null,
        export: cls || name,
        member: cls ? name : null,
        label,
        defaultMethod,
        urlArg,
        initArg,
        optionsArg: null,
        urlProperty: null,
        basePath,
        sameOriginOnly: false,
        wrapper: { fn, fixed, via, fns: first.d.fns, provisions: first.d.provisions, constructions },
      },
      provisionCheck: provisionParams.length > 0 && {
        params: provisionParams,
        args: provisionArgs,
        fwd: first.fwd,
      },
      initCheck: first.d.initParam && {
        k: first.d.initParam,
        inits: new Set(described.map(({ fwd }) => fwd.call.arguments[fwd.inner.spec.initArg])),
        fwd: first.fwd,
      },
    };
  }

  // What one forward makes its function: the URL and init argument indexes,
  // the default method (fixed when the forward sets it, so the wrapper's calls
  // pass no init), the base path and the clients it goes through; or why it
  // is refused.
  async forwardDescription(fwd, fn) {
    const { inner, prefix, param } = fwd;
    const urlArg = fn.parameters.indexOf(param);
    const via = [inner.spec.label, ...(inner.spec.wrapper ? inner.spec.wrapper.via : [])];
    const fns = [fn, ...(inner.spec.wrapper ? inner.spec.wrapper.fns : [])];
    const basePath = (inner.spec.basePath || "") + prefix;
    const m = await this.forwardMethod(fwd.call, inner, fn, param);
    if (m.refuse) return m;
    const change = await this.forwardedChange(fwd.call, inner, m);
    if (change) return { refuse: `${this.whyChanged(change, inner.spec)}, so the method of its calls is not known` };
    // Where the inner client may be replaced: a parameter path of this function that must be nullish.
    const provisions = (inner.provisions || []).map((given) => ({ index: fn.parameters.indexOf(given.param), path: given.path }));
    // The arguments through which a provision parameter of `fn` is passed on, its only allowed uses but reads.
    const provisionArgs = (inner.provisions || []).flatMap((given) => given.args);
    const constructions = [...(inner.constructions || []), ...(inner.spec.wrapper ? inner.spec.wrapper.constructions : [])];
    for (const { index, path } of inner.spec.wrapper ? inner.spec.wrapper.provisions : []) {
      const given = await this.providedArg(fwd.call, index, path, fn, param, inner.spec.label);
      if (given.refuse) return given;
      if (given.provision) {
        provisions.push(given.provision);
        provisionArgs.push(given.arg);
      }
    }
    let initArg;
    let defaultMethod;
    if (m.fixed) {
      if (fn.parameters.length > urlArg + 1) {
        return {
          refuse: `sets the method (${m.fixed}) and takes more than its URL, so a client config would read its next argument as the init object`,
        };
      }
      initArg = urlArg + 1;
      defaultMethod = m.fixed;
    } else {
      initArg = fn.parameters.indexOf(m.initParam);
      defaultMethod = m.method;
    }
    const fixed = Boolean(m.fixed);
    return {
      urlArg,
      initArg,
      defaultMethod,
      fixed,
      basePath,
      via,
      initParam: m.initParam || null,
      fns,
      provisions,
      provisionArgs,
      constructions,
      key: JSON.stringify([urlArg, initArg, defaultMethod, fixed, basePath, via, provisions, constructions.map((c) => [c.index, c.path])]),
    };
  }

  // What the inner client does to the method a forward gives it: to any init a caller of the function may give, or to
  // the one the forward itself passes.
  async forwardedChange(call, { spec, verb }, m) {
    if (m.initParam) {
      const lacks = async () => false;
      return (
        (await this.methodChange(spec, { given: false, has: false, stated: spec.defaultMethod, lacks })) ||
        (await this.methodChange(spec, { given: true, has: true, spelled: null, stated: "", lacks }))
      );
    }
    if (spec.kind === "instance" && verb !== INSTANCE_REQUEST) return null;
    const init = this.initArgument(call, spec, verb);
    const source = (await this.lacksMember(init, new Map(), "method")) ? "default" : "init";
    return this.methodChange(spec, await this.callerOf(init, new Map(), { method: m.fixed, source }));
  }

  // The method a forward gives: { fixed } when the inner call sets it, {
  // initParam, method } when the wrapper's parameter `initParam` is the inner
  // init (as is, or spread, alone or as `?? {}` / `|| {}`, into an object
  // without a `method`), else { refuse }.
  async forwardMethod(call, inner, fn, p) {
    const ts = this.ts;
    const { spec, verb } = inner;
    if (verb === UNREAD_MEMBER) return { refuse: `calls ${spec.label} by a member that cannot be read, so the method of its calls is not known` };
    if (spec.kind === "instance") return { fixed: INSTANCE_VERBS.get(verb) };
    if (spec.kind === "options") return await this.forwardOptionsMethod(call, spec, fn, p);
    if ((spec.wrapper && spec.wrapper.fixed) || spec.initArg === null) return { fixed: spec.defaultMethod };
    const args = call.arguments;
    if (args.slice(0, spec.initArg + 1).some((a) => ts.isSpreadElement(a))) {
      return { refuse: `spreads its arguments into ${spec.label}, so the method of its calls is not known` };
    }
    const init = args[spec.initArg];
    const bare = init && unwrap(ts, init);
    if (!bare || isUndefinedValue(ts, bare)) return { fixed: spec.defaultMethod };
    const k = await this.initParam(bare, fn, p);
    if (k) return { initParam: k, method: spec.defaultMethod };
    // `init ?? {}`: the init when the caller passes one, else an object that sets no method.
    const op = ts.isBinaryExpression(bare) ? bare.operatorToken.kind : null;
    if (op === ts.SyntaxKind.QuestionQuestionToken || op === ts.SyntaxKind.BarBarToken) {
      const left = await this.initParam(bare.left, fn, p);
      if (left && (await this.methodlessLiteral(bare.right))) return { initParam: left, method: spec.defaultMethod };
    }
    const found = await this.objectLiteralOf(bare, new Map(), 0);
    if (found) return this.methodOfForwardInit(found, spec, fn, p);
    return { refuse: `passes ${codeSpan(truncate(init.getText(), 60))} as the init of ${spec.label}, so the method of its calls is not known` };
  }

  async forwardOptionsMethod(call, spec, fn, p) {
    const ts = this.ts;
    const arg = call.arguments[spec.optionsArg];
    if (call.arguments.slice(0, spec.optionsArg + 1).some((a) => ts.isSpreadElement(a))) {
      return { refuse: `spreads its arguments into ${spec.label}, so the method of its calls is not known` };
    }
    const found = arg && (await this.objectLiteralOf(arg, new Map(), 0));
    if (!found) return { refuse: `passes ${codeSpan(truncate(arg ? arg.getText() : "nothing", 60))} as the options of ${spec.label}, so the method of its calls is not known` };
    if (spec.methodProperty !== null) return this.methodOfForwardInit(found, spec, fn, p, spec.methodProperty);
    const set = await this.propertyValue(found.object, "method", found.env, 0, spec.defaultMethod);
    if (set.write) return { refuse: `${this.whyWritten(set.write, fn.getSourceFile())} in the options of ${spec.label}, so the method of its calls is not known` };
    if (set.value === null && !set.ambiguous) return { fixed: spec.defaultMethod };
    return { refuse: `passes method in the options of ${spec.label}, which an options client reads only with method_property, so the method of its calls is not known` };
  }

  async methodOfForwardInit({ object, env }, spec, fn, p, property = "method") {
    const ts = this.ts;
    const unknown = (why) => ({ refuse: `${why}, so the method of its calls is not known` });
    const spreads = [];
    for (const prop of object.properties) {
      if (!ts.isSpreadAssignment(prop)) continue;
      const param = await this.initParam(this.leftOfOrEmpty(unwrap(ts, prop.expression)) || prop.expression, fn, p);
      if (param) spreads.push({ prop, param });
    }
    if (spreads.length > 1) return unknown(`spreads two of its parameters into the init of ${spec.label}`);
    if (spreads.length === 1) {
      if (property !== "method") return unknown(`spreads one of its parameters into the options of ${spec.label}, which reads its method from ${codeSpan(property)}`);
      for (const prop of object.properties) {
        if (prop === spreads[0].prop) continue;
        if (ts.isSpreadAssignment(prop)) {
          if (await this.spreadMayDefine(prop.expression, "method", env, 0)) return unknown(`another spread in the init of ${spec.label} may set the method`);
          continue;
        }
        const key = await this.propertyName(prop, env);
        if (key === UNKNOWN_KEY || key === "method") return unknown(`the init it passes on to ${spec.label} sets the method beside its own init`);
      }
      return { initParam: spreads[0].param, method: spec.defaultMethod };
    }
    const prop = await this.propertyValue(object, property, env, 0, spec.defaultMethod);
    if (prop.write) return unknown(`${this.whyWritten(prop.write, fn.getSourceFile())} in the init of ${spec.label}`);
    if (prop.ambiguous) return unknown(`a ${prop.cause} in the init of ${spec.label} may set the method`);
    if (prop.value === null) return { fixed: spec.defaultMethod };
    const ctx = this.newContext({ propFlow: false, record: false });
    const texts = new Set();
    for (const v of await this.evalExpr(prop.value, env, ctx, 0)) {
      const parts = compress(v.parts);
      texts.add(parts.length === 1 && parts[0].text !== undefined ? parts[0].text.toUpperCase() : null);
    }
    const [method] = texts;
    if (texts.size !== 1 || method === null || !HTTP_METHODS.has(method)) {
      return unknown(`the method ${codeSpan(truncate(prop.value.getText(), 60))} in the init of ${spec.label} is not one constant`);
    }
    return { fixed: method };
  }

  // The left of `x ?? {}` or `x || {}`, which spreads into an object as `x` does; null for any other node.
  leftOfOrEmpty(node) {
    const ts = this.ts;
    if (!ts.isBinaryExpression(node)) return null;
    const op = node.operatorToken.kind;
    if (op !== ts.SyntaxKind.QuestionQuestionToken && op !== ts.SyntaxKind.BarBarToken) return null;
    const right = unwrap(ts, node.right);
    return ts.isObjectLiteralExpression(right) && right.properties.length === 0 ? node.left : null;
  }

  // The parameter of `fn` other than its URL parameter `p` that `expr` names, or whose rest it is: the init without
  // members other than `method`, as in `const { skipAuth, ...rest } = init || {}`.
  async initParam(expr, fn, p) {
    const ts = this.ts;
    const e = unwrap(ts, expr);
    if (!ts.isIdentifier(e)) return null;
    const d = (await this.declsOf(e))[0];
    const rest = d && this.restOf(d);
    if (rest) {
      if (rest.takes) return null;
      if (ts.isParameter(rest.holder)) return rest.holder.parent === fn && rest.holder !== p ? rest.holder : null;
      const given = rest.holder.initializer && unwrap(ts, rest.holder.initializer);
      return given ? this.initParam(this.leftOfOrEmpty(given) || given, fn, p) : null;
    }
    const ok = d && ts.isParameter(d) && d.parent === fn && d !== p && ts.isIdentifier(d.name) && !d.dotDotDotToken;
    return ok ? d : null;
  }

  // A call of a local name that the program proves is a global client,
  // unless a parameter path is given (`const { fetch: fetchImpl } =
  // resolveDeps(deps)` with `resolveDeps` returning `{ fetch: deps?.fetch ??
  // fetch }`): a known call with its `provisions`, the parameter paths that
  // must be nullish for it to reach the global client. Null for any other
  // callee; one whose evaluation reaches the global client but cannot prove
  // it refuses the function around the call.
  async injectedClientCall(call, src, round) {
    const ts = this.ts;
    const callee = unwrap(ts, call.expression);
    const via = this.functionMethodOf(callee);
    const target = via ? via.target : callee;
    if (!this.injectableCallee(target, src)) return null;
    const ctx = { touched: [], field: null };
    const found = await this.calleeClient(target, new Map(), ctx, 0);
    const fn = this.enclosingFunction(call);
    const name = codeSpan(truncate(target.getText(), 40));
    const urlArg = via ? (via.method === "call" ? call.arguments[1] : null) : call.arguments[0];
    // A field init cannot prove is the fetch a hand entry would have to take on trust, and its entry would hide
    // the requests its class makes itself.
    const hand = !ctx.field && Boolean(await this.handParam(fn, urlArg));
    if (found && found.spec.kind === "global") {
      if (via && !(via.method === "call" && this.callsWithGlobalThis(call))) {
        const text = codeSpan(truncate(callee.getText(), 40));
        this.refuseWrapper(round, fn || src.sf, src, call, `calls ${text}, which init reads only as \`f(url, init)\` or \`f.call(globalThis, url, init)\``, hand);
        return null;
      }
      const spec = via ? this.shiftedSpec(found.spec) : found.spec;
      return { spec, verb: null, nameNode: null, injected: true, provisions: found.provisions, constructions: found.constructions || [] };
    }
    const injectedAs = (node, name) => {
      const op = ts.isBinaryExpression(node) ? node.operatorToken.kind : null;
      const left = op === ts.SyntaxKind.QuestionQuestionToken || op === ts.SyntaxKind.BarBarToken ? unwrap(ts, node.left) : null;
      return Boolean(left) && ts.isPropertyAccessExpression(left) && left.name.text === name;
    };
    const global = [...this.fallbackGlobals].find((name) => ctx.touched.some((node) => this.namesValue(node, name) || injectedAs(node, name)));
    if (global) {
      const fix = ctx.field && ctx.field.why === "is neither readonly nor #private" ? `; make ${codeSpan(ctx.field.name)} readonly or #private, then run init again` : "";
      const why = ctx.field ? `but ${codeSpan(ctx.field.name)} ${ctx.field.why}${fix}` : "in a way init cannot prove";
      this.refuseWrapper(round, fn || src.sf, src, call, `calls ${name}, which may be ${global}, ${why}`, hand);
    }
    return null;
  }

  // `X.call`, `X.apply` or `X.bind`: { target: X, method }; null for any other callee.
  functionMethodOf(callee) {
    const ts = this.ts;
    if (!ts.isPropertyAccessExpression(callee) || !["call", "apply", "bind"].includes(callee.name.text)) return null;
    return { target: unwrap(ts, callee.expression), method: callee.name.text };
  }

  // A callee the evaluator may prove is a global client: a parenthesised `??` or `||`, a name the file binds in
  // a followed way, or `this.F`.
  injectableCallee(target, src) {
    const ts = this.ts;
    const op = ts.isBinaryExpression(target) ? target.operatorToken.kind : null;
    if (op === ts.SyntaxKind.QuestionQuestionToken || op === ts.SyntaxKind.BarBarToken) return true;
    if (ts.isIdentifier(target)) return !this.globalClients.has(target.text) && !this.clientNames.has(target.text) && this.injectableNames(src).has(target.text);
    return this.isThisField(target);
  }

  isThisField(e) {
    const ts = this.ts;
    return (ts.isPropertyAccessExpression(e) || ts.isElementAccessExpression(e)) && e.expression.kind === ts.SyntaxKind.ThisKeyword && this.thisMemberName(e.expression) !== null;
  }

  // `f.call(globalThis, url[, init])`: one of the global objects, or nothing, as `this`, and no spread.
  callsWithGlobalThis(call) {
    const ts = this.ts;
    const args = call.arguments;
    if (args.length < 2 || args.length > 3 || args.some((a) => ts.isSpreadElement(a))) return false;
    const self = unwrap(ts, args[0]);
    return self.kind === ts.SyntaxKind.NullKeyword || (ts.isIdentifier(self) && ["globalThis", "window", "self", "undefined"].includes(self.text));
  }

  // The spec of `f.call(thisArg, url, init)` for a global `f`: its arguments are one place later.
  shiftedSpec(spec) {
    let shifted = this.shiftedSpecs.get(spec);
    if (!shifted) {
      shifted = { ...spec, urlArg: spec.urlArg + 1, initArg: spec.initArg === null ? null : spec.initArg + 1 };
      this.shiftedSpecs.set(spec, shifted);
    }
    return shifted;
  }

  // The names a file binds in a way the callee evaluator follows: a const
  // destructured from an object, a const holding a name, `this.F` or a `??`/`||`, or
  // an import (a prefilter: the evaluator decides).
  injectableNames(src) {
    if (src.injectable === undefined) {
      const ts = this.ts;
      const names = new Set();
      walkNodes(ts, src.sf, (n) => {
        // An array pattern's hole (`[, b]`) is a binding element without a name.
        if (ts.isBindingElement(n) && ts.isObjectBindingPattern(n.parent) && ts.isIdentifier(n.name)) names.add(n.name.text);
        else if (ts.isImportSpecifier(n)) names.add(n.name.text);
        else if (ts.isVariableDeclaration(n) && ts.isIdentifier(n.name) && n.initializer) {
          const init = unwrap(ts, n.initializer);
          const op = ts.isBinaryExpression(init) ? init.operatorToken.kind : null;
          if (ts.isIdentifier(init) || this.isThisField(init) || op === ts.SyntaxKind.QuestionQuestionToken || op === ts.SyntaxKind.BarBarToken) names.add(n.name.text);
        }
      });
      src.injectable = names;
    }
    return src.injectable;
  }

  // { spec, provisions } of a callee expression, or null.
  async calleeClient(expr, env, ctx, depth) {
    const ts = this.ts;
    const e = unwrap(ts, expr);
    if (depth > this.req.limits.max_eval_depth) return null;
    ctx.touched.push(e);
    if (this.isThisField(e)) return this.thisFieldClient(e, ctx, depth);
    if (ts.isIdentifier(e)) {
      const global = await this.globalClientOf(e);
      if (global) return { spec: global, provisions: [] };
      const decl = (await this.declsOf(e))[0];
      if (!decl || decl.getSourceFile().isDeclarationFile) return null;
      if (ts.isParameter(decl)) {
        const bound = env.get(decl);
        return bound && bound.expr ? this.calleeClient(bound.expr, bound.env, ctx, depth + 1) : null;
      }
      if (ts.isBindingElement(decl)) return this.calleeOfBinding(decl, env, ctx, depth + 1);
      if (this.isConstDeclaration(decl) && decl.initializer && ts.isIdentifier(decl.name)) {
        return this.calleeClient(decl.initializer, env, ctx, depth + 1);
      }
      // A `let` may be reassigned: its value is not proven, but what it starts as is a candidate.
      if (ts.isVariableDeclaration(decl) && decl.initializer) ctx.touched.push(decl.initializer);
      return null;
    }
    const op = ts.isBinaryExpression(e) ? e.operatorToken.kind : null;
    if (op === ts.SyntaxKind.QuestionQuestionToken || op === ts.SyntaxKind.BarBarToken) {
      const right = await this.calleeClient(e.right, env, ctx, depth + 1);
      if (!right) return null;
      const flow = { args: [], resolvers: [], defaults: [] };
      const left = await this.paramPath(e.left, env, depth + 1, flow);
      if (left === "nullish") return right;
      if (!left || !left.param) return null;
      // A default where the path is not given (`deps = { fetch: proxyFetch }`) is another client.
      for (const init of flow.defaults) {
        ctx.touched.push(init);
        if (!(await this.lacksPath(init, left.path))) return null;
      }
      // A resolver that changes the object it is given may set the path itself.
      for (const { fn, param } of flow.resolvers) {
        if (await this.initEscape(fn, param, new Set())) return null;
      }
      return { spec: right.spec, provisions: [...right.provisions, { ...left, args: flow.args }], constructions: right.constructions };
    }
    return null;
  }

  // The client `this.F` is, for a field of the class that its constructor sets once from a parameter path or a
  // constant (see provenField). The parameter paths of the constructor itself come back as `constructions`, which
  // every `new` of the class must leave unset; a failing field sets `ctx.field`, so a call that may reach a global
  // client names why it is not proven.
  async thisFieldClient(e, ctx, depth) {
    const ts = this.ts;
    const name = this.thisMemberName(e.expression).text;
    const container = this.thisContainer(e);
    const cls = container && ts.isClassDeclaration(container.parent) ? container.parent : null;
    if (!cls) return null;
    const decl = this.fieldNamed(cls, name);
    const unproven = (why) => {
      ctx.field = { name, why };
      ctx.touched.push(...this.fieldWrites(cls, name));
      return null;
    };
    if (!decl) {
      const field = cls.members.find((m) => ts.isPropertyDeclaration(m) && memberNameText(ts, m.name) === name);
      return field ? unproven("is a static field") : null;
    }
    const proof = this.isThisReadInMethod(e, cls) ? await this.provenField(decl) : { why: "is read other than in an instance method or accessor of its class" };
    if (proof.why) return unproven(proof.why);
    if (!proof.expr) {
      if (decl.initializer) ctx.touched.push(decl.initializer);
      return null;
    }
    const found = await this.calleeClient(proof.expr, new Map(), ctx, depth + 1);
    if (!found) return null;
    const stray = this.fieldUsedAsValue(cls, name);
    if (stray) return unproven(`is used other than as a called function (line ${this.location(stray, this.sourceOf(stray)).line})`);
    const own = found.provisions.filter((given) => proof.ctor && given.param.parent === proof.ctor);
    const assignment = proof.expr.parent;
    const write = ts.isBinaryExpression(assignment) && ts.isExpressionStatement(assignment.parent) ? assignment.parent : null;
    return {
      spec: found.spec,
      provisions: found.provisions.filter((given) => !own.includes(given)),
      constructions: [
        ...(found.constructions || []),
        ...own.map((given) => ({ cls, ctor: proof.ctor, param: given.param, index: proof.ctor.parameters.indexOf(given.param), path: given.path, write })),
      ],
    };
  }

  // The values a field is given: its initializer, a parameter property's default, and every `this.F = v` statement.
  fieldWrites(cls, name) {
    const ts = this.ts;
    const out = [];
    for (const m of cls.members) {
      if (ts.isPropertyDeclaration(m) && memberNameText(ts, m.name) === name && m.initializer) out.push(m.initializer);
      if (ts.isConstructorDeclaration(m)) {
        for (const p of m.parameters) if (isParameterProperty(ts, p) && ts.isIdentifier(p.name) && p.name.text === name && p.initializer) out.push(p.initializer);
      }
    }
    for (const access of this.thisUse(cls).accesses) {
      if (access.name !== name || !this.isWriteTarget(access.node)) continue;
      let statement = access.node;
      while (statement.parent && !ts.isStatement(statement)) statement = statement.parent;
      out.push(statement);
    }
    return out;
  }

  // The first `this.F` of the class that is not called, nor the object of `.call`, `.apply` or `.bind`, nor the
  // value of a const, nor written.
  fieldUsedAsValue(cls, name) {
    const ts = this.ts;
    for (const { node, name: used } of this.thisUse(cls).accesses) {
      if (used !== name || this.isWriteTarget(node)) continue;
      const c = parentThroughTransparent(ts, node);
      const parent = c && c.parent;
      const called = parent && ts.isCallExpression(parent) && parent.expression === c.node;
      const method = parent && ts.isPropertyAccessExpression(parent) && parent.expression === c.node && ["call", "apply", "bind"].includes(parent.name.text);
      const alias = parent && ts.isVariableDeclaration(parent) && parent.initializer === c.node;
      if (!called && !method && !alias) return node;
    }
    return null;
  }

  // `const { fetch: f } = resolve(deps)` (each return of `resolve` an object
  // literal) or `const { fetch: f } = { fetch: ... }`.
  async calleeOfBinding(element, env, ctx, depth) {
    const ts = this.ts;
    const path = [];
    let node = element;
    while (ts.isBindingElement(node)) {
      if (node.initializer) ctx.touched.push(node.initializer);
      if (!ts.isObjectBindingPattern(node.parent) || node.dotDotDotToken || node.initializer) return null;
      const key = node.propertyName || node.name;
      if (!(ts.isIdentifier(key) || ts.isStringLiteral(key))) return null;
      path.unshift(key.text);
      node = node.parent.parent;
    }
    if (node.initializer) ctx.touched.push(node.initializer);
    if (!this.isConstDeclaration(node) || !node.initializer) return null;
    const init = unwrap(ts, node.initializer);
    ctx.touched.push(init);
    if (!ts.isCallExpression(init)) {
      const value = await this.navigate(init, env, path, depth);
      return value?.expr ? this.calleeClient(value.expr, value.env, ctx, depth + 1) : null;
    }
    const nameNode = this.calleeName(init.expression);
    const decl = nameNode && (await this.declsOf(nameNode)).find((d) => {
      const f = this.functionOfDecl(d);
      return f && ts.bodyOf(f);
    });
    const fn = this.functionOfDecl(decl);
    if (!fn || fn.getSourceFile().isDeclarationFile || init.arguments.some((a) => ts.isSpreadElement(a))) return null;
    ctx.touched.push(fn);
    const inner = this.bindParams(fn, init.arguments, env);
    const returns = this.returnsOf(fn);
    if (returns.length === 0) return null;
    let out = null;
    for (const r of returns) {
      if (!ts.isObjectLiteralExpression(unwrap(ts, r))) return null;
      const value = await this.navigate(r, inner, path, depth);
      const found = value?.expr && (await this.calleeClient(value.expr, value.env, ctx, depth + 1));
      if (!found || (out && out.spec !== found.spec)) return null;
      out = out ? { spec: out.spec, provisions: [...out.provisions, ...found.provisions], constructions: [...(out.constructions || []), ...(found.constructions || [])] } : found;
    }
    return out;
  }

  // What a value is in terms of the outer function's parameters: { param,
  // path } for a parameter path not bound here (`deps.fetch`), "nullish"
  // when it is undefined (an argument left out, a property an object literal
  // lacks), "object" for an object literal, else null.
  //
  // `flow` collects the arguments a parameter path was passed through, the
  // resolver parameters it was bound to and the defaults that apply when it
  // is not given.
  async paramPath(expr, env, depth, flow = { args: [], resolvers: [], defaults: [] }) {
    const ts = this.ts;
    const e = unwrap(ts, expr);
    if (depth > this.req.limits.max_eval_depth) return null;
    if (ts.isIdentifier(e)) {
      if (e.text === "undefined") return "nullish";
      const decl = (await this.declsOf(e))[0];
      if (!decl || !ts.isParameter(decl)) return null;
      const bound = env.get(decl);
      if (bound === undefined) {
        if (!ts.isIdentifier(decl.name) || decl.dotDotDotToken) return null;
        if (decl.initializer) flow.defaults.push(decl.initializer);
        return { param: decl, path: [] };
      }
      if (!bound.expr) return decl.dotDotDotToken ? null : "nullish";
      if (bound.expr === decl.initializer) return this.paramPath(bound.expr, bound.env, depth + 1, flow);
      const found = await this.paramPath(bound.expr, bound.env, depth + 1, flow);
      if (found && found.param) {
        flow.args.push(bound.expr);
        flow.resolvers.push({ fn: decl.parent, param: decl });
        if (decl.initializer) flow.defaults.push(decl.initializer);
      }
      return found;
    }
    if (ts.isObjectLiteralExpression(e)) return { object: e, env };
    if (ts.isPropertyAccessExpression(e)) {
      const base = await this.paramPath(e.expression, env, depth + 1, flow);
      if (base === "nullish") return "nullish";
      if (base && base.object) {
        const prop = await this.propertyValue(base.object, e.name.text, base.env);
        if (prop.ambiguous) return null;
        return prop.value === null ? "nullish" : this.paramPath(prop.value, base.env, depth + 1, flow);
      }
      return base && base.param ? { param: base.param, path: [...base.path, e.name.text] } : null;
    }
    return null;
  }

  // What a call passes for a parameter path that must be nullish: {} when
  // the argument is left out, undefined, or an object literal without the
  // path's property; { provision } when it is a parameter of `fn` (other than
  // its URL parameter), whose callers then answer for it; else { refuse }.
  async providedArg(call, index, path, fn, urlParam, label) {
    const ts = this.ts;
    const args = call.arguments;
    const shown = (a) => codeSpan(truncate(a.getText(), 60));
    if (args.slice(0, index + 1).some((a) => ts.isSpreadElement(a))) {
      return { refuse: `spreads its arguments into ${label}, which may hand it another client`, hand: true };
    }
    const arg = args[index];
    if (!arg) return {};
    const e = unwrap(ts, arg);
    if (ts.isIdentifier(e) && e.text === "undefined") return {};
    if (fn && ts.isIdentifier(e)) {
      const d = (await this.declsOf(e))[0];
      if (d && ts.isParameter(d) && d.parent === fn && d !== urlParam && ts.isIdentifier(d.name) && !d.dotDotDotToken) {
        if (d.initializer && !(await this.lacksPath(d.initializer, path))) {
          return { refuse: `gives \`${d.name.text}\` the default ${shown(d.initializer)}, which may hand ${label} another client than ${this.injectedLabel(path)}`, hand: true };
        }
        return { provision: { index: fn.parameters.indexOf(d), path }, arg };
      }
    }
    let spread = "";
    if (ts.isObjectLiteralExpression(e) && path.length > 0) {
      const prop = await this.propertyValue(e, path[0]);
      if (prop.value === null && !prop.ambiguous) return {};
      // A spread's type does not close it: an object with more properties than its type names may be given.
      if (prop.value === null && prop.cause === "spread") {
        const at = prop.spread;
        spread = `, whose spread ${shown(at)} (line ${this.location(at, this.sourceOf(at)).line}) may pass \`${path[0]}\``;
      }
    }
    return { refuse: `passes ${shown(arg)} to ${label}${spread}, which may hand it another client than ${this.injectedLabel(path)}`, hand: true };
  }

  // Why the constructor parameter path a class's field is set from may be given a client, or null: { file, line,
  // why } of the constructor statement that hands the parameter on before the field is set, of a non-test `new` of
  // the class that gives the path, or of a use of the class as a value, which may build instances anywhere.
  async constructionRefusal({ cls, ctor, param, index, path, write }) {
    const ts = this.ts;
    const kinds = ts.SyntaxKind;
    const label = cls.name.text;
    if (write) {
      const escape = await this.initEscape(ctor, param, new Set(), null, write);
      if (escape) {
        const src = this.sourceOf(write);
        return { file: this.pathOf(write), line: this.location(write, src).line, why: `${escape}, which may hand it another client`, hand: true };
      }
    }
    const statics = new Set(cls.members.filter((m) => m.name && hasModifier(ts, m, kinds.StaticKeyword)).map((m) => memberNameText(ts, m.name)));
    statics.delete("prototype");
    const uses = [...(await this.valueUses(cls))];
    // `new this(...)` and `this.create(...)` in a static member build or reach the class too.
    walkNodes(ts, cls, (n) => {
      if (n.kind !== kinds.ThisKeyword) return true;
      const container = this.thisContainer(n);
      if (container && container.parent === cls && (ts.isClassStaticBlockDeclaration(container) || hasModifier(ts, container, kinds.StaticKeyword))) uses.push(n);
      return true;
    });
    for (const node of uses) {
      const c = parentThroughTransparent(ts, node);
      const parent = c && c.parent;
      const src = this.sourceOf(node);
      const at = (why) => ({ file: this.pathOf(node), line: this.location(node, src).line, why, hand: true });
      if (parent && ts.isNewExpression(parent) && parent.expression === c.node) {
        if (!parent.arguments) continue;
        const given = await this.providedArg(parent, index, path, null, null, label);
        if (given.refuse) return at(given.refuse);
        continue;
      }
      if (parent && ts.isExportAssignment(parent)) continue;
      if (parent && ts.isBinaryExpression(parent) && parent.operatorToken.kind === kinds.InstanceOfKeyword && parent.right === c.node) continue;
      if (parent && (ts.isPropertyAccessExpression(parent) || ts.isElementAccessExpression(parent)) && parent.expression === c.node) {
        const key = this.memberNameNode(parent);
        if (key && statics.has(key.text)) continue;
      }
      return at(`uses \`${label}\` as a value, so the fetch its instances are given is not known`);
    }
    return null;
  }

  // The non-test nodes that use the class or function `cls` declares as a value, found by its name and the names that
  // may be aliases of it. An identifier that reads a variable another scope declares is not asked about, unless an
  // import or a `require()` declares that variable: a minified file has one letter in thousands of scopes.
  async valueUses(cls) {
    let uses = this.valueUseCache.get(cls);
    if (uses) return uses;
    const ts = this.ts;
    const names = await this.aliasNames(new Set([cls.name.text]), { copies: false });
    const declared = this.nameKey(cls.name);
    const aliases = new Set();
    for (const { from, wrapper, copy, ends } of this.renameEdges) {
      if (!wrapper && !copy && names.has(from) && typeof ends[1] !== "string") aliases.add(this.nameKey(ends[1]));
    }
    const mayRead = (id) => {
      if (this.isMemberAccess(id)) return true;
      const key = this.nameKey(id);
      return typeof key === "string" || key === declared || aliases.has(key);
    };
    const ids = [];
    this.eachSource(this.readByPath, (src) => {
      if (!src.isTest) for (const id of identifiersNamed(ts, src.sf, names)) if (mayRead(id)) ids.push(id);
    });
    await this.checker.prefetchSymbols(ids);
    uses = [];
    for (const id of ids) {
      if (!this.isValueReference(id) || !(await this.declsOf(id)).includes(cls)) continue;
      uses.push(ts.isPropertyAccessExpression(id.parent) && id.parent.name === id ? id.parent : id);
    }
    this.valueUseCache.set(cls, uses);
    return uses;
  }

  // The uses of `cls` as a value that could hand it to a class that extends a base the analysis cannot name: all
  // but `new K`, `export default K` and `x instanceof K`, and the `extends K` clauses, which are subclasses found directly.
  // Empty when no non-test class extends such a base.
  async opaqueSubclassUses(cls) {
    const ts = this.ts;
    if ((await this.classIndex()).unnamed.size === 0) return [];
    const risky = [];
    for (const node of await this.valueUses(cls)) {
      const c = parentThroughTransparent(ts, node);
      const parent = c && c.parent;
      if (parent && ts.isNewExpression(parent) && parent.expression === c.node) continue;
      if (parent && (ts.isExportAssignment(parent) || ts.isExpressionWithTypeArguments(parent))) continue;
      if (parent && ts.isBinaryExpression(parent) && parent.operatorToken.kind === ts.SyntaxKind.InstanceOfKeyword && parent.right === c.node) continue;
      risky.push(node);
    }
    return risky;
  }

  // An object literal (the default of a parameter path) without the path's
  // first property, so the path stays unset when the default applies.
  async lacksPath(init, path) {
    const e = unwrap(this.ts, init);
    if (!this.ts.isObjectLiteralExpression(e) || path.length === 0) return false;
    const prop = await this.propertyValue(e, path[0]);
    return prop.value === null && !prop.ambiguous;
  }

  injectedLabel(path) {
    return path.length ? `the one it falls back to when \`${path.join(".")}\` is not given` : "the one it falls back to";
  }

  // Whether `node` holds an identifier named `name` as a value (not a
  // property name or a destructured key).
  namesValue(node, name) {
    const ts = this.ts;
    let hit = false;
    walkNodes(ts, node, (n) => {
      if (hit) return false;
      if (ts.isIdentifier(n) && n.text === name) {
        const p = n.parent;
        const key = p && ((ts.isPropertyAccessExpression(p) && p.name === n) || (ts.isPropertyAssignment(p) && p.name === n) || (ts.isBindingElement(p) && p.propertyName === n));
        if (!key) hit = true;
      }
      return !hit;
    });
    return hit;
  }

  enclosingFunction(node) {
    for (let p = node.parent; p; p = p.parent) if (this.ts.isFunctionLike(p) && this.ts.bodyOf(p)) return p;
    return null;
  }

  // An object literal that sets no method, not even through a spread. A write of the parameter or argument it is
  // given as is for the checks of that name.
  async methodlessLiteral(expr) {
    const e = unwrap(this.ts, expr);
    if (!this.ts.isObjectLiteralExpression(e)) return false;
    const prop = await this.literalProperty(e, "method");
    return prop.value === null && !prop.ambiguous;
  }

  // The identifiers an init parameter binds what it is given under: its own, or the rest of its pattern.
  initBindings(k) {
    if (this.ts.isIdentifier(k.name)) return [k.name];
    return k.name.elements.filter((element) => element.dotDotDotToken).map((element) => element.name);
  }

  // Why the init parameter `k` may reach the inner client with another
  // method than its caller gave, or null. `k`, and every const copied or
  // spread from it, may only be the init of a forward (`inits`), be spread
  // into one or into such a const, or have a member read; any other use (an
  // argument of another call, a member assigned) may change the method.
  // With `apart`, `k` may also be destructured, its rest being such a const:
  // only for an init, since a member taken out of options may hold a client.
  async initEscape(fn, k, inits, urlName = null, stop = null, apart = false) {
    const ts = this.ts;
    const refs = [];
    // With `stop`, a statement of the body: only what runs before it, the other parameters' defaults included.
    const body = ts.bodyOf(fn);
    const roots = stop === null ? [body] : [...fn.parameters.filter((p) => p !== k), ...body.statements.slice(0, body.statements.indexOf(stop))];
    for (const root of roots) {
      walkNodes(ts, root, (n) => {
        if (ts.isIdentifier(n)) refs.push(n);
        return true;
      });
    }
    const decls = new Map();
    for (const id of refs) {
      const parent = id.parent;
      if (parent && parent.name === id && (ts.isVariableDeclaration(parent) || ts.isParameter(parent) || ts.isBindingElement(parent))) continue;
      if (parent && ts.isPropertyAccessExpression(parent) && parent.name === id) continue;
      decls.set(id, (await this.declsOf(id))[0]);
    }
    const tainted = new Set([k, ...(ts.isObjectBindingPattern(k.name) ? this.initBindings(k).map((name) => name.parent) : [])]);
    for (let grew = true; grew; ) {
      grew = false;
      for (const [id, d] of decls) {
        if (!tainted.has(d)) continue;
        const use = this.initUse(id, inits, urlName, apart);
        if (use.taints && !tainted.has(use.taints)) {
          tainted.add(use.taints);
          grew = true;
        }
      }
    }
    for (const [id, d] of decls) {
      if (!tainted.has(d)) continue;
      const use = this.initUse(id, inits, urlName, apart);
      if (use.why) return use.why;
    }
    return null;
  }

  // How one reference to the init parameter, or a copy of it, is used: {}
  // when it stays what the caller passed, { taints } for a const that copies
  // it, { why } for a use that may change the method.
  initUse(id, inits, urlName = null, apart = false) {
    const ts = this.ts;
    const name = id.text;
    const c = parentThroughTransparent(ts, id);
    if (!c) return { why: `uses \`${name}\`` };
    const { node, parent } = c;
    if (inits.has(node)) return {};
    const constOf = (n) => {
      const up = parentThroughTransparent(ts, n);
      return up && this.isConstDeclaration(up.parent) && up.parent.initializer === up.node && ts.isIdentifier(up.parent.name) ? up.parent : null;
    };
    if (ts.isBinaryExpression(parent) && parent.left === node) {
      const op = parent.operatorToken.kind;
      const up = parentThroughTransparent(ts, parent);
      if ((op === ts.SyntaxKind.QuestionQuestionToken || op === ts.SyntaxKind.BarBarToken) && up && inits.has(up.node)) return {};
    }
    const spread = ts.isBinaryExpression(parent) && this.leftOfOrEmpty(parent) === node ? parentThroughTransparent(ts, parent) : c;
    if (spread && ts.isSpreadAssignment(spread.parent)) {
      const object = spread.parent.parent;
      const up = parentThroughTransparent(ts, object);
      if (up && inits.has(up.node)) return {};
      const copy = constOf(object);
      return copy ? { taints: copy } : { why: `spreads \`${name}\` into an object it does not pass on as is` };
    }
    const copy = constOf(id);
    if (copy) return { taints: copy };
    // `const { skipAuth, ...rest } = init || {}` reads `init` and copies the rest of it.
    const from = spread && spread.parent;
    if (apart && from && this.isConstDeclaration(from) && from.initializer === spread.node && ts.isObjectBindingPattern(from.name)) {
      const rest = from.name.elements.find((element) => element.dotDotDotToken);
      return rest ? { taints: rest } : {};
    }
    if ((ts.isPropertyAccessExpression(parent) || ts.isElementAccessExpression(parent)) && parent.expression === node) {
      let top = parent;
      for (let up = parentThroughTransparent(ts, top); up && (ts.isPropertyAccessExpression(up.parent) || ts.isElementAccessExpression(up.parent)) && up.parent.expression === up.node; up = parentThroughTransparent(ts, top)) {
        top = up.parent;
      }
      return this.isWriteTarget(top) ? { why: `assigns to a member of \`${name}\`` } : {};
    }
    if (ts.isCallExpression(parent) && parent.arguments.includes(node)) {
      const passesUrl = urlName !== null && parent.arguments.some((a) => ts.isIdentifier(unwrap(ts, a)) && unwrap(ts, a).text === urlName);
      if (passesUrl) return {};
      return { why: `passes \`${name}\` to ${codeSpan(truncate(parent.expression.getText(), 40))}` };
    }
    return { why: `uses \`${name}\` in ${codeSpan(truncate(parent.getText(), 60))}` };
  }

  // Whether `fn` uses its `arguments`, its arrow functions' included, for more than their count.
  usesArguments(fn) {
    const ts = this.ts;
    let used = false;
    walkNodes(ts, ts.bodyOf(fn), (n) => {
      if (used || (ts.isFunctionLike(n) && !ts.isArrowFunction(n))) return false;
      if (!ts.isIdentifier(n) || n.text !== "arguments") return true;
      const p = n.parent;
      const names = (ts.isPropertyAccessExpression(p) || ts.isPropertyAssignment(p)) && p.name === n;
      used = !names && !(ts.isPropertyAccessExpression(p) && p.name.text === "length");
      return true;
    });
    return used;
  }

  // The first of `names` that `fn`'s body assigns to, or a member of which
  // it assigns (`init.method = "POST"`); null when it assigns to none. With
  // `member`, a write of another member of a name does not count.
  assignmentTo(fn, names, member = null) {
    const ts = this.ts;
    const kinds = ts.SyntaxKind;
    let hit = null;
    walkNodes(ts, ts.bodyOf(fn), (n) => {
      if (hit !== null) return false;
      let target = null;
      if (ts.isBinaryExpression(n) && n.operatorToken.kind >= kinds.FirstAssignment && n.operatorToken.kind <= kinds.LastAssignment) target = n.left;
      else if ((ts.isPrefixUnaryExpression(n) || ts.isPostfixUnaryExpression(n)) && (n.operator === kinds.PlusPlusToken || n.operator === kinds.MinusMinusToken)) target = n.operand;
      if (target !== null) {
        walkNodes(ts, target, (t) => {
          const isMemberName = t.parent && ts.isPropertyAccessExpression(t.parent) && t.parent.name === t;
          if (hit === null && ts.isIdentifier(t) && !isMemberName && names.has(t.text)) {
            const access = t.parent && (ts.isPropertyAccessExpression(t.parent) || ts.isElementAccessExpression(t.parent)) && t.parent.expression === t ? t.parent : null;
            const key = access && this.writtenMember(access);
            if (member === null || key === null || key === member) hit = t.text;
          }
          return hit === null;
        });
      }
      return true;
    });
    return hit;
  }

  async walkWebSockets() {
    const marker = this.req.marker;
    const markerConsts = await this.markerConstNames(marker);
    const candidates = [];
    await this.perFile((src) =>
      walkNodesAsync(this.ts, src.sf, (node) => {
        if (!this.isStringLike(node)) return true;
        if (this.isOutermostString(node) && !this.consumed.has(node) && this.inValuePosition(node)) {
          const text = node.getText(src.sf);
          if (text.includes(marker) || this.mentionsAny(node, markerConsts)) return this.webSocketCandidate(node, src, candidates);
        }
        return false; // nested string parts belong to this expression
      }),
    );
    const usedElsewhere = new Set();
    for (const c of candidates) for (const d of c.used) usedElsewhere.add(d);
    for (const c of candidates) {
      const holder = parentThroughTransparent(this.ts, c.node);
      if (holder && this.isConstDeclaration(holder.parent) && usedElsewhere.has(holder.parent)) continue;
      const caller = this.enclosingCaller(c.node, c.src.sf);
      this.calls.push({
        ...this.location(c.node, c.src),
        callee: null,
        callee_line: null,
        callee_column: null,
        is_test: c.src.isTest,
        kind: "websocket",
        client: null,
        builder: null,
        function: caller.name,
        def_line: caller.defLine,
        name_line: caller.nameAt[0],
        name_column: caller.nameAt[1],
        method: "WS",
        method_source: "default",
        urls: c.variants.map((v) => variantJson(v)),
        raw: this.rawText(c.node),
      });
    }
  }

  // Evaluates a string that names the marker and keeps it when it can be a
  // URL. False, for the walk: the string's own parts are not candidates.
  async webSocketCandidate(node, src, candidates) {
    const marker = this.req.marker;
    const ctx = this.newContext({ propFlow: false, record: false, src });
    const variants = await this.finishVariants(await this.evalExpr(node, new Map(), ctx, 0), ctx, src, node);
    // URLs hold no whitespace, so "could not reach /ws/x" is a message, not a URL.
    const cut = variants
      .filter((v) => !v.parts.some((p) => p.text !== undefined && WHITESPACE_RE.test(p.text)))
      .map((v) => cutAtMarker(v, marker))
      .filter((v) => v !== null);
    if (cut.length) candidates.push({ src, node, variants: cut, used: ctx.usedDecls });
    return false;
  }

  async markerConstNames(marker) {
    const ts = this.ts;
    const names = new Set();
    for (const src of this.sources) {
      await this.guarded(src, () =>
        walkNodes(ts, src.sf, (node) => {
          if (ts.isVariableDeclaration(node) && ts.isIdentifier(node.name) && node.initializer && this.isConstDeclaration(node)) {
            if (node.initializer.getText(src.sf).includes(marker)) names.add(node.name.text);
          }
        }),
      );
    }
    return names;
  }

  mentionsAny(node, names) {
    if (names.size === 0) return false;
    let hit = false;
    walkNodes(this.ts, node, (n) => {
      if (hit) return false;
      if (this.ts.isIdentifier(n) && names.has(n.text)) hit = true;
      return !hit;
    });
    return hit;
  }

  isPlus(node) {
    return this.ts.isBinaryExpression(node) && node.operatorToken.kind === this.ts.SyntaxKind.PlusToken;
  }

  // A string literal or template, or a `+` chain with one among its operands.
  // Iterative: a chain of thousands of `+` must not overflow the stack.
  isStringLike(node) {
    const ts = this.ts;
    const stack = [node];
    while (stack.length > 0) {
      const n = stack.pop();
      if (ts.isStringLiteral(n) || ts.isNoSubstitutionTemplateLiteral(n) || ts.isTemplateExpression(n)) return true;
      if (this.isPlus(n)) stack.push(unwrap(ts, n.right), unwrap(ts, n.left));
    }
    return false;
  }

  isOutermostString(node) {
    const ts = this.ts;
    let p = node.parent;
    while (isTransparent(ts, p)) p = p.parent;
    if (!p) return true;
    if (ts.isTemplateSpan(p)) return false;
    return !(this.isPlus(p) && this.isStringLike(p));
  }

  inValuePosition(node) {
    const ts = this.ts;
    const p = node.parent;
    if (!p) return false;
    if (ts.isLiteralTypeNode(p) || ts.isImportDeclaration(p) || ts.isExportDeclaration(p) || ts.isExternalModuleReference(p)) return false;
    if (ts.isImportTypeNode(p) || ts.isModuleDeclaration(p)) return false;
    if (p.name === node) return false; // property, enum member or method names
    if (ts.isCallExpression(p) && (p.expression.kind === ts.SyntaxKind.ImportKeyword || (ts.isIdentifier(p.expression) && p.expression.text === "require"))) return false;
    return true;
  }

  newContext({ propFlow, record, src = null }) {
    return { propFlow, record, src, truncated: false, usedDecls: new Set(), stack: new Set(), nonLiteralSites: [], adding: 0, nested: 0 };
  }

  async finishVariants(variants, ctx, src, node) {
    let out = variants;
    if (ctx.propFlow) out = await this.applyPropFlows(out, ctx, src, node);
    // Else a request that no site found reaches would be left out without a word.
    if (variants.length > 0 && out.length === 0) {
      this.addLimitation("unresolved_prop_value", src, node, `URL \`${truncate(node.getText(src.sf), 80)}\`: no call found passes arguments that reach this request`);
    }
    if (out.length > this.req.limits.max_url_variants) {
      out = out.slice(0, this.req.limits.max_url_variants);
      ctx.truncated = true;
    }
    if (ctx.truncated) {
      this.addLimitation(
        "url_variants_truncated",
        src,
        node,
        `URL \`${truncate(node.getText(src.sf), 80)}\` has more than ${this.req.limits.max_url_variants} variants; only the first are kept`,
      );
    }
    return out.map((v) => ({ ...v, parts: classifyHoles(compress(v.parts)) }));
  }

  hole(expr, extra = {}) {
    return [makeVariant([{ hole: "param", expr: wellFormed(truncate(expr.getText(), 120)), ...extra }], "literal")];
  }

  product(lists, ctx) {
    const max = this.req.limits.max_url_variants;
    let acc = [makeVariant([], "literal")];
    for (const list of lists) {
      const next = [];
      const met = new Set();
      for (const a of acc) {
        for (const b of list) {
          const joined = ctx.ownUrl ? cutAtQuery(joinVariants(a, b)) : joinVariants(a, b);
          if (ctx.ownUrl && met.size === met.add(kindOf(joined)).size) continue;
          if (next.length >= max) {
            ctx.truncated = true;
            break;
          }
          next.push(joined);
        }
      }
      acc = next;
    }
    return acc;
  }

  union(lists, ctx, origin) {
    const max = this.req.limits.max_url_variants;
    const out = [];
    const met = new Set();
    for (const list of lists) {
      for (const each of list) {
        const v = ctx.ownUrl ? cutAtQuery(each) : each;
        if (ctx.ownUrl && met.size === met.add(kindOf(v)).size) continue;
        if (out.length >= max) {
          ctx.truncated = true;
          return out;
        }
        out.push(origin ? withOrigin(v, origin) : v);
      }
    }
    return out;
  }

  async evalExpr(expr, env, ctx, depth) {
    const ts = this.ts;
    let e = unwrap(ts, expr);
    while (ctx.reshaped && this.reshapedFrom(e)) e = unwrap(ts, this.reshapedFrom(e));
    if (ctx.record) this.consumed.add(e);
    ctx.read?.add(e);
    if (depth > this.req.limits.max_eval_depth) return this.hole(e);
    if (ts.isStringLiteral(e) || ts.isNoSubstitutionTemplateLiteral(e)) return [makeVariant([{ text: e.text }], "literal")];
    if (ts.isNumericLiteral(e)) return [makeVariant([{ text: e.text }], "literal")];
    if (ts.isTemplateExpression(e)) return await this.evalTemplate(e, env, ctx, depth);
    if (ts.isBinaryExpression(e)) return await this.evalBinary(e, env, ctx, depth);
    if (ts.isConditionalExpression(e)) {
      const prefixed = ctx.once && (await this.prefixedWhereMissing(e, env, ctx, depth));
      if (prefixed) return prefixed;
      const branch = async (value, holds) => {
        const out = await this.evalExpr(value, env, ctx, depth + 1);
        return ctx.propFlow ? out.map((v) => ({ ...v, tests: [...(v.tests || []), { condition: e.condition, holds }] })) : out;
      };
      return this.union([await branch(e.whenTrue, true), await branch(e.whenFalse, false)], ctx, "conditional");
    }
    if (ts.isIdentifier(e)) return await this.evalIdentifier(e, env, ctx, depth);
    if (ts.isPropertyAccessExpression(e) || ts.isElementAccessExpression(e)) return await this.evalMember(e, env, ctx, depth);
    if (ts.isCallExpression(e)) return await this.evalCall(e, env, ctx, depth);
    return this.hole(e);
  }

  // The URL that `e` is made of, as in `url.trim()` or `encodeURI(url)`; else null.
  reshapedFrom(e) {
    const ts = this.ts;
    if ((ts.isNewExpression(e) || ts.isCallExpression(e)) && ts.isIdentifier(e.expression) && URL_WRAPPERS.has(e.expression.text)) return e.arguments?.[0] || null;
    if (ts.isCallExpression(e) && ts.isPropertyAccessExpression(e.expression) && URL_RESHAPERS.has(e.expression.name.text)) return e.expression.expression;
    return ts.isPropertyAccessExpression(e) && e.name.text === "href" ? e.expression : null;
  }

  async evalTemplate(e, env, ctx, depth) {
    const lists = [[makeVariant([{ text: e.head.text }], "literal")]];
    for (const span of e.templateSpans) {
      if (ctx.ownUrl && allQueried(this.product(lists, ctx))) break;
      lists.push(await this.evalExpr(span.expression, env, ctx, depth + 1));
      lists.push([makeVariant([{ text: span.literal.text }], "literal")]);
    }
    return this.product(lists, ctx);
  }

  // `a + b` concatenates; `a ?? b` and `a || b` give one variant per side.
  async evalBinary(e, env, ctx, depth) {
    const ts = this.ts;
    const op = e.operatorToken.kind;
    if (op === ts.SyntaxKind.PlusToken) {
      const left = await this.evalExpr(e.left, env, ctx, depth + 1);
      if (ctx.ownUrl && allQueried(left)) return left;
      return this.product([left, await this.evalExpr(e.right, env, ctx, depth + 1)], ctx);
    }
    if (op === ts.SyntaxKind.QuestionQuestionToken || op === ts.SyntaxKind.BarBarToken) {
      return this.union([await this.evalExpr(e.left, env, ctx, depth + 1), await this.evalExpr(e.right, env, ctx, depth + 1)], ctx, "conditional");
    }
    return this.hole(e);
  }

  // Evaluates a declaration's value once per chain; a cycle becomes a hole.
  async evalDeclValue(decl, valueExpr, env, ctx, depth, origin, holeNode) {
    if (ctx.stack.has(decl)) return this.hole(holeNode);
    ctx.stack.add(decl);
    ctx.usedDecls.add(decl);
    try {
      const out = await this.evalExpr(valueExpr, env, ctx, depth + 1);
      return origin ? out.map((v) => withOrigin(v, origin)) : out;
    } finally {
      ctx.stack.delete(decl);
    }
  }

  async evalIdentifier(id, env, ctx, depth) {
    const ts = this.ts;
    if (id.text === "undefined") return this.hole(id);
    const decl = (await this.declsOf(id))[0];
    if (!decl) return this.hole(id);
    if (ts.isParameter(decl)) return await this.evalParam(decl, [], id, env, ctx, depth);
    if (ts.isBindingElement(decl)) return await this.evalBindingElement(decl, id, env, ctx, depth);
    if (this.isConstDeclaration(decl) && decl.initializer && ts.isIdentifier(decl.name)) {
      return await this.evalDeclValue(decl, decl.initializer, env, ctx, depth, "const", id);
    }
    if (ts.isEnumMember(decl) && decl.initializer) return await this.evalDeclValue(decl, decl.initializer, new Map(), ctx, depth, "const", id);
    if (ctx.ownUrl && ts.isVariableDeclaration(decl) && ts.isIdentifier(decl.name) && ts.isVariableStatement(decl.parent.parent)) {
      return await this.evalHeldUrl(decl, id, env, ctx, depth);
    }
    return this.hole(id);
  }

  // A `let` or `var` a client may build its URL in, for whether it still requests its own URL (ctx.ownUrl, its URL
  // parameters): the values assigned to it, without what is added after them. All writes count, in any order and under
  // any test. A hole unless a value holds such a parameter or all of them add no path, and where an addition may
  // add one.
  async evalHeldUrl(decl, id, env, ctx, depth) {
    ctx.held ||= new Map();
    let held = ctx.held.get(env);
    if (!held) ctx.held.set(env, (held = new Map()));
    const known = held.get(decl);
    if (known) return known;
    if (ctx.stack.has(decl)) return this.hole(id);
    ctx.stack.add(decl);
    try {
      const { assigned, added, unread } = await this.heldWrites(decl);
      const truncated = ctx.truncated;
      ctx.truncated = false;
      const read = [];
      for (const expr of assigned) read.push(await this.evalExpr(expr, env, ctx, depth + 1));
      const values = this.union(read, ctx);
      const addsNoMore = (v) => compress(v.parts).length === 0 || addsNoPath(compress(v.parts)[0]);
      let lost = unread;
      // Whatever is added after a `?` is part of the query.
      if (!values.every((v) => compress(v.parts).some((part) => part.text?.includes("?")))) {
        for (const pieces of added) {
          const lists = [];
          for (const piece of pieces) {
            if (allQueried(this.product(lists, ctx))) break;
            lists.push(typeof piece === "string" ? [makeVariant([{ text: piece }], "literal")] : await this.evalExpr(piece, env, ctx, depth + 1));
          }
          lost ||= !this.product(lists, ctx).every(addsNoMore);
        }
      }
      // A value that max_url_variants left out may be another path.
      lost ||= ctx.truncated;
      ctx.truncated ||= truncated;
      const holdsUrl = (v) => v.parts.some((part) => part.param && ctx.ownUrl.has(part.param));
      const follows = !lost && values.length > 0 && (values.some(holdsUrl) || values.every(addsNoMore));
      const out = follows ? values : this.hole(id);
      held.set(decl, out);
      return out;
    } finally {
      ctx.stack.delete(decl);
    }
  }

  // The writes of the variable `decl`: `assigned`, what it is given anew; `added`, the pieces put after what it held;
  // `unread`, one is neither.
  async heldWrites(decl) {
    const ts = this.ts;
    const K = ts.SyntaxKind;
    const out = { assigned: [], added: [], unread: false };
    if (decl.initializer) out.assigned.push(decl.initializer);
    for (const write of await this.writesOf(decl.name, decl)) {
      const at = write.parent;
      const op = ts.isBinaryExpression(at) && at.left === write ? at.operatorToken.kind : null;
      if (ts.isVariableDeclaration(at) && at.name === write) {
        // `for (var u of urls)` declares it again with each of `urls`.
        out.unread ||= ts.isForOfStatement(at.parent.parent) || ts.isForInStatement(at.parent.parent);
        if (at.initializer) await this.sortAssigned(at.initializer, decl, out);
      } else if (op === K.EqualsToken) await this.sortAssigned(at.right, decl, out);
      else if (op === K.PlusEqualsToken) out.added.push([at.right]);
      else if (op === K.BarBarEqualsToken || op === K.QuestionQuestionEqualsToken || op === K.AmpersandAmpersandEqualsToken) out.assigned.push(at.right);
      else out.unread = true;
    }
    return out;
  }

  // Sorts what assigning `expr` to the variable `decl` does into heldWrites' `out`: `u + a` and `${u}?a` add to it,
  // also in a branch of a choice.
  async sortAssigned(expr, decl, out) {
    const ts = this.ts;
    const K = ts.SyntaxKind;
    const e = unwrap(ts, expr);
    const itself = async (x) => ts.isIdentifier(x) && (await this.declsOf(x))[0] === decl;
    if (await itself(e)) return;
    const op = ts.isBinaryExpression(e) ? e.operatorToken.kind : null;
    if (ts.isConditionalExpression(e) || op === K.BarBarToken || op === K.QuestionQuestionToken) {
      for (const each of ts.isConditionalExpression(e) ? [e.whenTrue, e.whenFalse] : [e.left, e.right]) await this.sortAssigned(each, decl, out);
      return;
    }
    if (op === K.PlusToken) {
      const after = [];
      let first = e;
      while (ts.isBinaryExpression(first) && first.operatorToken.kind === K.PlusToken) {
        after.unshift(first.right);
        first = unwrap(ts, first.left);
      }
      if (await itself(first)) return void out.added.push(after);
    }
    if (ts.isTemplateExpression(e) && e.head.text === "" && (await itself(unwrap(ts, e.templateSpans[0].expression)))) {
      const [own, ...spans] = e.templateSpans;
      return void out.added.push([own.literal.text, ...spans.flatMap((span) => [span.expression, span.literal.text])]);
    }
    out.assigned.push(e);
  }

  // A parameter, optionally followed by property names (`p.a.b` or a
  // destructured `{ a: { b } }`). Bound parameters evaluate the argument;
  // unbound ones become holes that prop flow may fill later.
  async evalParam(param, propPath, holeNode, env, ctx, depth) {
    if (env.has(param)) {
      const bound = env.get(param);
      if (!bound.expr) return this.hole(holeNode);
      const value = propPath.length === 0 ? bound : await this.navigate(bound.expr, bound.env, propPath, depth);
      if (!value?.expr) return this.hole(holeNode, value || {});
      const name = this.boundName(param, propPath);
      // `p.a` is read through `p`, whose new value no test of a string reads.
      if (name === param.name && propPath.length > 0) {
        return (await this.isReassigned(name, () => null, holeNode)) ? this.hole(holeNode) : await this.evalExpr(value.expr, value.env, ctx, depth + 1);
      }
      const reaching = name ? await this.writesReaching(name, holeNode) : [];
      const given = await this.evalExpr(value.expr, value.env, ctx, depth + 1);
      if (reaching.length === 0) return given;
      const after = await this.afterWrites(name, reaching, given, env, ctx, depth);
      return after.write ? this.hole(holeNode, { write: after.write }) : after.variants;
    }
    return this.hole(holeNode, { param, propPath, read: holeNode });
  }

  // The name a read of `propPath` of `param` goes through: the parameter, or the name its pattern binds.
  boundName(param, propPath) {
    const ts = this.ts;
    let name = param.name;
    for (const key of propPath) {
      if (ts.isIdentifier(name)) break;
      name = name.elements.find((el) => !el.dotDotDotToken && (el.propertyName || el.name)?.text === key)?.name;
      if (!name) return null;
    }
    return ts.isIdentifier(name) ? name : null;
  }

  // The identifiers that give the binding `name`, which `decl` declares, another value: assignments of it and `var`
  // declarations of it again, those of every file for a global script's.
  async writesOf(name, decl) {
    const ts = this.ts;
    const own = await this.symbolAt(name);
    const decls = own ? await own.declarationNodes() : [];
    // `var p = v` in the body declares a parameter again.
    const writes = decls.filter((d) => d !== decl && ts.isVariableDeclaration(d) && (d.initializer || !ts.isVariableStatement(d.parent.parent))).map((d) => d.name);
    const sf = name.getSourceFile();
    const declaration = this.declarationOf(decl);
    const global = ts.isVariableDeclaration(declaration) && ts.isSourceFile(declaration.parent.parent.parent) && !(await this.checker.getSymbolAtLocation(sf));
    for (const file of global ? this.sources.filter((src) => !src.isTest).map((src) => src.sf) : [sf]) {
      for (const write of this.writeTargets(file).get(name.text) || []) {
        if (write !== name && !writes.includes(write) && decls.includes(await this.checkerDecl(write))) writes.push(write);
      }
    }
    return writes;
  }

  // Whether a function may give `name`, which a parameter declares, a value of another route than the argument: any
  // assignment that may reach `read` but one that only adds a query to it. `texts` reads the argument's compressed
  // parts, one list a variant, or null for no string; it is asked only of a function that assigns.
  async isReassigned(name, texts, read = null) {
    const reaching = await this.writesReaching(name, read);
    if (reaching.length === 0) return false;
    const argument = await texts();
    const variants = argument && argument.map((parts) => makeVariant(parts, "literal"));
    const ctx = this.newContext({ propFlow: false, record: false });
    const after = await this.afterWrites(name, reaching, variants, new Map(), ctx, 0);
    return Boolean(after.write) || after.moved;
  }

  // The assignments of `name` that may run before `read` reads it, in the order they stand, each as { write,
  // certain, repeats, tests }: `certain`, not for one a function inside stands between it and the read; `repeats`,
  // in a loop or a callback; `tests`, the [condition, whether it holds] it stands under, a null condition for one
  // nothing decides.
  async writesReaching(name, read) {
    const ts = this.ts;
    const fn = this.enclosingFunction(name);
    // The outermost function or loop between the read and the parameter's function.
    let inner = null;
    let looped = false;
    for (let p = read?.parent; p && p !== fn; p = p.parent) {
      if (ts.isFunctionLike(p) || ts.isPropertyDeclaration(p)) inner = p;
      if (ts.isIterationStatement(p, false)) looped = true;
    }
    const holds = (node, at) => at && node.pos >= at.pos && node.end <= at.end;
    const out = [];
    for (const write of await this.writesOf(name, name.parent)) {
      const tests = this.testsAbove(write, fn);
      let repeats = false;
      let leaves = false;
      for (let node = write; node.parent && node !== fn; node = node.parent) {
        const up = node.parent;
        if (ts.isIterationStatement(up, false) || (ts.isFunctionLike(up) && up !== fn)) repeats = true;
        // A branch that returns takes what it assigns with it.
        if ((ts.isBlock(up) || ts.isCaseClause(up)) && up.parent !== fn && !ts.isIterationStatement(up.parent, false) && this.leaves(up) && read && !holds(read, up)) {
          leaves = true;
        }
      }
      // An assignment stores after its right side is read.
      const at = write.parent;
      const stored = (ts.isBinaryExpression(at) && at.left === write) || ts.isVariableDeclaration(at) ? at.end : write.end;
      let later = Boolean(read) && !inner && !looped && read.end <= stored;
      for (let p = write.parent; later && p && p !== fn; p = p.parent) if (ts.isFunctionLike(p)) later = false;
      if (!leaves && !later) out.push({ write, tests, repeats, certain: !repeats && (!inner || write.end <= inner.pos) });
    }
    return out.sort((a, b) => a.write.pos - b.write.pos);
  }

  // conditionsAbove as the URL readers take it: [condition, whether it holds] pairs.
  testsAbove(node, fn) {
    return this.conditionsAbove(node, fn).map((test) => [test.condition, test.holds]);
  }

  // Whether the arguments bound in `env` keep `node` from running in `fn`.
  async isRuledOut(node, fn, env) {
    if (!this.returnTests.has(node)) this.returnTests.set(node, this.testsAbove(node, fn));
    for (const [condition, expected] of this.returnTests.get(node)) {
      const holds = condition ? (await this.conditionHolds(condition, null, null, env)).holds : null;
      if (holds !== null && holds !== expected) return true;
    }
    return false;
  }

  // What `name` holds after the assignments `reaching` of it, being given `variants` (null: no string): { variants,
  // moved }, `moved` where one may have added to more than the query; or { write }, the first assignment that may give
  // a value the old one is no part of.
  async afterWrites(name, reaching, variants, env, ctx, depth) {
    let state = variants;
    let moved = false;
    for (const { write, tests, repeats, certain } of reaching) {
      const replaced = { write: this.assignment(name, write) };
      let runs = certain;
      let skipped = false;
      for (const [condition, expected] of tests) {
        const holds = condition ? (await this.conditionHolds(condition, name.text, state, env)).holds : null;
        if (holds === null) runs = false;
        else if (holds !== expected) skipped = true;
      }
      if (skipped) continue;
      const ways = await this.builtAround(write, name.text, state, env);
      if (ways === null) return replaced;
      const changes = ways.filter((way) => way.before.length > 0 || way.after.length > 0);
      if (changes.length === 0) continue;
      if (state === null || ctx.stack.has(write) || (ctx.adding > 0 && ++ctx.nested > MAX_NESTED_WRITES)) return replaced;
      ctx.stack.add(write);
      ctx.adding += 1;
      try {
        const lists = [];
        let queryMarked = false;
        const values = [];
        for (const way of ways) {
          const before = await this.itemsValue(way.before, env, ctx, depth);
          const after = await this.itemsValue(way.after, env, ctx, depth);
          const query = way.before.length === 0 && after.every((v) => /^($|[?#&])/.test(leadingText(v)));
          queryMarked ||= after.some((v) => leadingText(v).startsWith("?"));
          values.push({ way, before, after, query });
        }
        // What was added could not be read to the end.
        if (ctx.nested > MAX_NESTED_WRITES) return replaced;
        for (const { way, before, query, ...value } of values) {
          let after = value.after;
          if (!query) {
            // A prefix that may not run, or runs again and again, is no reading of the value.
            if (way.before.length > 0 && (repeats || !runs)) return replaced;
            if (repeats) after = this.hole(write);
            moved = true;
          }
          for (const old of state) {
            const asked = compress(old.parts).some((part) => part.text?.includes("?"));
            // `&` is added where the URL holds a `?` already, and `?` where it does not.
            const fitting = queryMarked ? after.filter((v) => !leadingText(v).startsWith(asked ? "?" : "&")) : after;
            // A second `?` written whatever the URL holds is still sent.
            const added = asked && fitting.length === 0 ? after : fitting;
            lists.push(this.product([before, [old], added], ctx));
          }
        }
        state = distinct(this.union(runs ? lists : [state, ...lists], ctx, runs ? null : "conditional"));
      } finally {
        ctx.stack.delete(write);
        ctx.adding -= 1;
        if (ctx.adding === 0) ctx.nested = 0;
      }
    }
    return { variants: state, moved };
  }

  // The write of parameter `name` by the assignment `write` stands in, as a diagnostic places it.
  assignment(name, write) {
    const ts = this.ts;
    let at = write.parent;
    while (at.parent && !ts.isBinaryExpression(at) && !ts.isVariableDeclaration(at) && !ts.isStatement(at)) at = at.parent;
    return { at, object: null, name: name.text, file: at.getSourceFile().fileName, assigned: true };
  }

  // The ways the assignment `write` of `name` may build the new value around the old one, each { before, after } of
  // { text } and { expr }; null where the new value may not hold the old one. A fallback (`p = p || v`, `if (!p)
  // p = v`) leaves a value that is not empty.
  async builtAround(write, name, state, env) {
    const ts = this.ts;
    const kept = [{ before: [], after: [] }];
    if (this.fillOf(write).fill) return state?.some((v) => compress(v.parts).length === 0) ? null : kept;
    const at = write.parent;
    if (ts.isVariableDeclaration(at) && at.name === write) return at.initializer ? await this.around(at.initializer, name, state, env) : kept;
    if (!ts.isBinaryExpression(at) || at.left !== write) return null;
    if (at.operatorToken.kind === ts.SyntaxKind.PlusEqualsToken) return [{ before: [], after: [{ expr: at.right }] }];
    return at.operatorToken.kind === ts.SyntaxKind.EqualsToken ? await this.around(at.right, name, state, env) : null;
  }

  async around(expr, name, state, env) {
    const ts = this.ts;
    const e = unwrap(ts, expr);
    if (ts.isIdentifier(e)) return e.text === name ? [{ before: [], after: [] }] : null;
    if (ts.isConditionalExpression(e)) {
      const test = await this.conditionHolds(e.condition, name, state, env);
      if (test.holds !== null) return await this.around(test.holds ? e.whenTrue : e.whenFalse, name, state, env);
      const branches = [await this.around(e.whenTrue, name, state, env), await this.around(e.whenFalse, name, state, env)];
      // A prefix under a test nothing decides is no reading of the value.
      if (branches.includes(null) || branches.flat().some((way) => way.before.length > 0)) return null;
      return branches.flat();
    }
    let items;
    if (ts.isTemplateExpression(e)) {
      items = [{ text: e.head.text }, ...e.templateSpans.flatMap((span) => [{ expr: span.expression }, { text: span.literal.text }])];
    } else if (ts.isBinaryExpression(e) && e.operatorToken.kind === ts.SyntaxKind.PlusToken) {
      items = [{ expr: e.left }, { expr: e.right }];
    } else return null;
    let found = null;
    for (let i = 0; i < items.length; i += 1) {
      const ways = items[i].expr ? await this.around(items[i].expr, name, state, env) : null;
      if (ways === null) continue;
      if (found) return null;
      const before = items.slice(0, i).filter((item) => item.text !== "");
      const after = items.slice(i + 1).filter((item) => item.text !== "");
      found = ways.map((way) => ({ before: [...before, ...way.before], after: [...way.after, ...after] }));
    }
    return found;
  }

  async itemsValue(items, env, ctx, depth) {
    const lists = [];
    for (const item of items) lists.push(item.expr ? await this.evalExpr(item.expr, env, ctx, depth + 1) : [makeVariant([{ text: item.text }], "literal")]);
    return this.product(lists, ctx);
  }

  // Whether `condition` holds where `name` holds `state` (null: no string) and the parameters are bound as in `env`:
  // { holds: null where that does not decide it }.
  async conditionHolds(condition, name, state, env) {
    const ts = this.ts;
    const K = ts.SyntaxKind;
    const e = unwrap(ts, condition);
    const joined = await this.logical(e, async (x) => (await this.conditionHolds(x, name, state, env)).holds);
    if (joined !== undefined) return { holds: joined };
    const isName = (x) => ts.isIdentifier(unwrap(ts, x)) && unwrap(ts, x).text === name;
    const asked = (method, literal) => {
      const answers = new Set((state || []).map((v) => textHas(compress(v.parts), method, literal)));
      const [answer] = answers;
      return { holds: answers.size === 1 ? answer : null };
    };
    const op = ts.isBinaryExpression(e) ? e.operatorToken.kind : null;
    const callee = ts.isCallExpression(e) ? unwrap(ts, e.expression) : null;
    if (callee && ts.isPropertyAccessExpression(callee) && isName(callee.expression) && ["startsWith", "endsWith", "includes"].includes(callee.name.text)) {
      const literal = e.arguments.length === 1 ? unwrap(ts, e.arguments[0]) : null;
      return literal && ts.isStringLiteralLike(literal) ? asked(callee.name.text, literal.text) : { holds: null };
    }
    const equal = op === K.EqualsEqualsEqualsToken || op === K.EqualsEqualsToken;
    if (equal || op === K.ExclamationEqualsEqualsToken || op === K.ExclamationEqualsToken) {
      const [left, right] = [unwrap(ts, e.left), unwrap(ts, e.right)];
      // `p[0] === "/"` and `p.charAt(0) === "/"`.
      const first = (x) => {
        if (ts.isElementAccessExpression(x)) return isName(x.expression) && unwrap(ts, x.argumentExpression).getText() === "0";
        const call = ts.isCallExpression(x) ? unwrap(ts, x.expression) : null;
        return Boolean(call) && ts.isPropertyAccessExpression(call) && call.name.text === "charAt" && isName(call.expression) && x.arguments[0]?.getText() === "0";
      };
      const [read, literal] = first(left) ? [left, right] : [right, left];
      if (first(read) && ts.isStringLiteralLike(literal) && literal.text.length === 1) {
        const { holds } = asked("startsWith", literal.text);
        return { holds: holds === null ? null : holds === equal };
      }
      const nothing = (x) => x.kind === K.NullKeyword || (ts.isIdentifier(x) && x.text === "undefined") || ts.isVoidExpression(x);
      const [value, other] = nothing(right) ? [left, right] : [right, left];
      if (!nothing(other)) return { holds: null };
      const presence = await this.presence(value, env, 0);
      const strict = op === K.EqualsEqualsEqualsToken || op === K.ExclamationEqualsEqualsToken;
      let is = null;
      if (presence === "truthy") is = false;
      else if (presence === "undefined") is = !strict || other.kind !== K.NullKeyword;
      return { holds: is === null ? null : is === equal };
    }
    if (isName(e)) return { holds: state?.every((v) => compress(v.parts).some((part) => part.text)) ? true : null };
    const presence = await this.presence(e, env, 0);
    return { holds: presence === null ? null : presence === "truthy" };
  }

  // "undefined", "falsy" or "truthy" for what an argument makes of `expr`, a parameter or a member of one, or a value
  // written out; null where that is not decided.
  async presence(expr, env, depth) {
    const ts = this.ts;
    const K = ts.SyntaxKind;
    const e = unwrap(ts, expr);
    if (depth > this.req.limits.max_eval_depth) return null;
    if (ts.isStringLiteralLike(e)) return e.text ? "truthy" : "falsy";
    if (ts.isNumericLiteral(e)) return Number(e.text) ? "truthy" : "falsy";
    if (e.kind === K.FalseKeyword || e.kind === K.NullKeyword) return "falsy";
    if (e.kind === K.TrueKeyword || ts.isObjectLiteralExpression(e) || ts.isArrayLiteralExpression(e) || ts.isNewExpression(e) || ts.isArrowFunction(e) || ts.isFunctionExpression(e)) return "truthy";
    if (ts.isIdentifier(e)) {
      if (e.text === "undefined") return "undefined";
      const decl = (await this.declsOf(e))[0];
      if (!decl) return null;
      if (ts.isBindingElement(decl) && ts.isObjectBindingPattern(decl.parent) && ts.isParameter(decl.parent.parent)) {
        const bound = env.get(decl.parent.parent);
        const key = nameText(ts, decl.propertyName || decl.name);
        if (!bound?.expr || decl.dotDotDotToken || key === null || (await this.writesOf(decl.name, decl)).length > 0) return null;
        return await this.memberPresence(bound.expr, bound.env, key, decl.initializer, env, depth + 1);
      }
      if (!ts.isParameter(decl) || !ts.isIdentifier(decl.name) || !env.has(decl) || (await this.writesOf(decl.name, decl)).length > 0) return null;
      const bound = env.get(decl);
      const passed = bound.missing || bound.unset ? "undefined" : bound.expr ? await this.presence(bound.expr, bound.env, depth + 1) : null;
      // An argument that is `undefined` takes the parameter's default.
      return passed === "undefined" && decl.initializer ? await this.presence(decl.initializer, env, depth + 1) : passed;
    }
    if (!ts.isPropertyAccessExpression(e)) return null;
    if (e.questionDotToken && (await this.presence(e.expression, env, depth + 1)) === "undefined") return "undefined";
    return await this.memberPresence(e.expression, env, e.name.text, null, env, depth + 1);
  }

  // presence of the member `key` of `object`, or of `fallback`, read in `inner`, where the object has none or an
  // `undefined` one.
  async memberPresence(object, env, key, fallback, inner, depth) {
    const ts = this.ts;
    let e = unwrap(ts, object);
    let scope = env;
    for (let hops = 0; ts.isIdentifier(e) && hops < MAX_COPY_HOPS; hops += 1) {
      const decl = (await this.declsOf(e))[0];
      if (!decl || !ts.isParameter(decl) || !ts.isIdentifier(decl.name) || (await this.writesOf(decl.name, decl)).length > 0) return null;
      const bound = scope.get(decl);
      if (!bound?.expr) return null;
      [e, scope] = [unwrap(ts, bound.expr), bound.env];
    }
    if (!ts.isObjectLiteralExpression(e)) return null;
    let found = null;
    for (const prop of e.properties) {
      const name = ts.isSpreadAssignment(prop) ? null : nameText(ts, prop.name);
      if (name === null) return null;
      if (name === key) found = prop;
    }
    const value = !found ? null : ts.isPropertyAssignment(found) ? found.initializer : ts.isShorthandPropertyAssignment(found) ? found.name : undefined;
    if (value === undefined) return null;
    const passed = value ? await this.presence(value, scope, depth + 1) : "undefined";
    return passed === "undefined" && fallback ? await this.presence(fallback, inner, depth + 1) : passed;
  }

  // The value at `propPath` of an object, as { expr, env }; { write } where something writes a member on the way, and
  // null where it cannot be read otherwise.
  async navigate(expr, env, propPath, depth) {
    let cur = { expr, env };
    for (const name of propPath) {
      const found = await this.objectLiteralOf(cur.expr, cur.env, depth + 1);
      const prop = found && await this.propertyValue(found.object, name, found.env);
      if (prop?.write) return { write: prop.write };
      if (!prop || prop.value === null || prop.ambiguous) return null;
      cur = { expr: prop.value, env: found.env };
    }
    return cur;
  }

  async evalBindingElement(element, id, env, ctx, depth) {
    const ts = this.ts;
    const propPath = [];
    let node = element;
    while (ts.isBindingElement(node)) {
      if (!ts.isObjectBindingPattern(node.parent) || node.dotDotDotToken) return this.hole(id);
      const key = node.propertyName || node.name;
      if (!(ts.isIdentifier(key) || ts.isStringLiteral(key))) return this.hole(id);
      propPath.unshift(key.text);
      node = node.parent.parent;
    }
    if (ts.isParameter(node)) return await this.evalParam(node, propPath, id, env, ctx, depth);
    if (this.isConstDeclaration(node) && node.initializer) {
      const value = await this.navigate(node.initializer, env, propPath, depth);
      if (value?.expr) return await this.evalDeclValue(element, value.expr, value.env, ctx, depth, "const", id);
      if (value) return this.hole(id, value);
      // `const { url } = options` reads `options.url`, for a context that asks for it.
      // A default (`{ url = "/x" }`) is a URL of its own.
      const defaulted = (() => {
        for (let n = element; ts.isBindingElement(n); n = n.parent.parent) if (n.initializer) return true;
        return false;
      })();
      const source = ctx.destructuredParams && !defaulted ? unwrap(ts, node.initializer) : null;
      const param = source && ts.isIdentifier(source) ? (await this.declsOf(source))[0] : null;
      if (param && ts.isParameter(param) && ts.isIdentifier(param.name) && !this.assignmentTo(param.parent, new Set([param.name.text]))) {
        return await this.evalParam(param, propPath, id, env, ctx, depth);
      }
    }
    return this.hole(id);
  }

  // A property of a const object, an enum member, an imported const through a
  // namespace, or a property of a parameter.
  async evalMember(e, env, ctx, depth) {
    const nameNode = this.memberNameNode(e);
    if (!nameNode) return this.hole(e);
    const followed = await this.followedMember(e, env, depth);
    if (followed) return await this.evalFollowed(e, followed, ctx, depth);
    const several = await this.severalDeclarations(e);
    if (several) {
      const agreed = await this.agreedValue(e, e, several, (each) => this.evalMemberDecl(each, e, env, ctx, depth));
      return agreed || await this.evalParamMember(e, env, ctx, depth);
    }
    const decl = (await this.declsOf(nameNode))[0];
    const written = await this.writtenRead(e, decl);
    if (written) return this.hole(e, written);
    const fromDecl = decl ? await this.evalMemberDecl(decl, e, env, ctx, depth) : null;
    return fromDecl || await this.evalParamMember(e, env, ctx, depth);
  }

  // Member `e` followed through the literals, one `navigate` result for each object it may be read from, where the
  // checker's property cannot say: the object is one of several, of which the checker types one; a name that global
  // scripts give different values; or what `Object.freeze` returns, a mapped type whose members have no symbol. [null]
  // where a variable on the way is given another value, so the member may be of an object it no longer holds. Null
  // where the property stands, as it does for a choice with no literal to tell the objects apart by.
  async followedMember(e, env, depth) {
    const ts = this.ts;
    const way = await this.wayTo(e.expression);
    if (way.replaced) return [null];
    const { base } = this.accessChain(e);
    const typed = ts.isIdentifier(base) ? await this.checkerDecl(base) : null;
    const global = typed ? await this.sharedGlobal(base, typed) : undefined;
    const shared = Boolean(global) && global.own !== typed;
    const nameNode = this.memberNameNode(e);
    if (!shared && !way.several && (!way.frozen || (await this.declsOf(nameNode)).length > 0)) return null;
    // A member of nothing throws, so no request is made of that choice.
    const objects = (await this.objectChoices(e.expression, env)).filter((object) => !object?.expr || !this.givesNothing(object.expr));
    const values = [];
    for (const object of objects) values.push(object?.expr ? await this.navigate(object.expr, object.env, [nameNode.text], depth) : object);
    const literals = objects.filter((object) => object?.expr && ts.isObjectLiteralExpression(object.expr)).length;
    return (shared && global.differ) || literals > 1 || values.some((value) => value?.expr || value?.write) ? values : null;
  }

  // What stands on the way to `expr`'s value that the member the checker types may be wrong about: `several` values,
  // what `Object.freeze` returns (`frozen`), or a variable that is given another value (`replaced`).
  async wayTo(expr, seen = new Set(), way = {}) {
    const ts = this.ts;
    const e = unwrapTypes(ts, expr);
    if (isFreeze(ts, e)) way.frozen = true;
    const inner = unwrap(ts, e);
    const values = valuesOf(ts, inner);
    if (values.length > 1 || values[0] !== inner) {
      if (values.length > 1) way.several = true;
      for (const value of values) await this.wayTo(value, seen, way);
      return way;
    }
    const access = ts.isPropertyAccessExpression(inner) || ts.isElementAccessExpression(inner);
    if (!access && !ts.isIdentifier(inner)) return way;
    const name = access ? this.memberNameNode(inner) : inner;
    const decl = name ? (await this.declsOf(name))[0] : null;
    if (decl && (await this.variableValue(decl))?.replaced) way.replaced = true;
    const held = await this.heldValue(inner);
    if (held && !seen.has(held)) {
      seen.add(held);
      await this.wayTo(held, seen, way);
    }
    if (access) await this.wayTo(inner.expression, seen, way);
    return way;
  }

  // What a variable is given: { value }, its initializer or the one value assigned to it, null for none; { replaced }
  // where it may be given another. Null for any other declaration.
  async variableValue(decl) {
    if (!this.variableValues.has(decl)) this.variableValues.set(decl, await this.readVariable(decl));
    return this.variableValues.get(decl);
  }

  async readVariable(decl) {
    const ts = this.ts;
    const K = ts.SyntaxKind;
    const declaration = this.declarationOf(decl);
    if (!ts.isVariableDeclaration(declaration) || !decl.name || !ts.isIdentifier(decl.name) || declaration.getSourceFile().isDeclarationFile) return null;
    // What a binding element takes from its initializer is read elsewhere.
    const initial = decl === declaration ? decl.initializer : null;
    if (this.isConstDeclaration(declaration)) return { value: initial || null };
    const writes = await this.writesOf(decl.name, decl);
    if (decl !== declaration && writes.length > 0) return { replaced: true };
    const values = initial ? [initial] : [];
    for (const write of writes) {
      const at = write.parent;
      if (ts.isVariableDeclaration(at) && at.name === write && at.initializer) values.push(at.initializer);
      else if (ts.isBinaryExpression(at) && at.left === write && [K.EqualsToken, K.BarBarEqualsToken, K.QuestionQuestionEqualsToken, K.AmpersandAmpersandEqualsToken].includes(at.operatorToken.kind)) values.push(at.right);
      else return { replaced: true };
    }
    const given = values.filter((value) => !this.givesNothing(value));
    // Instances of one class have the same members.
    const kinds = new Set(given.map((value) => {
      const e = unwrap(ts, value);
      return ts.isNewExpression(e) ? `new ${e.expression.getText()}` : e.getText();
    }));
    return kinds.size > 1 ? { replaced: true } : { value: given[0] || null };
  }

  // What the name or member `e` is declared to hold, where that cannot change: a const's value or a variable's only
  // one, a literal's property or a default export; null otherwise.
  async heldValue(e) {
    const ts = this.ts;
    const access = ts.isPropertyAccessExpression(e) || ts.isElementAccessExpression(e);
    const name = access ? this.memberNameNode(e) : ts.isIdentifier(e) ? e : null;
    const decl = name ? (await this.declsOf(name))[0] : null;
    if (!decl) return null;
    if (ts.isExportAssignment(decl)) return decl.expression;
    if (ts.isPropertyAssignment(decl)) return decl.initializer;
    if (ts.isShorthandPropertyAssignment(decl)) return decl.name;
    return (await this.variableValue(decl))?.value || null;
  }

  // The objects `expr` may be, each once and as { expr, env }: the branches of `? :`, `||` and `??`, through the names
  // and members that hold them. Where one cannot be read, null, or { write } as `navigate` gives. `walk`: the held
  // values being read (`path`, outermost first, and `at`, the place of each in it), what was read of an expression
  // (`done`) and `low`, the outermost place the reading came back to.
  async objectChoices(expr, env, walk = { path: [], at: new Map(), done: new Map(), low: Infinity }) {
    const e = unwrap(this.ts, expr);
    // Each expression is read once, or a chain whose links each name the one before twice doubles the work at every
    // link. What came back to a value above it holds only while that one is being read.
    const known = walk.done.get(e);
    if (known?.env === env && (!known.under || walk.at.has(known.under))) {
      if (known.under) walk.low = Math.min(walk.low, walk.at.get(known.under));
      return known.choices;
    }
    const depth = walk.path.length;
    const outer = walk.low;
    walk.low = Infinity;
    const choices = await this.readChoices(e, env, walk);
    const under = walk.low < depth ? walk.path[walk.low] : null;
    walk.done.set(e, { env, choices, under });
    walk.low = under ? Math.min(outer, walk.low) : outer;
    return choices;
  }

  async readChoices(e, env, walk) {
    const ts = this.ts;
    const values = valuesOf(ts, e);
    if (values.length > 1 || values[0] !== e) {
      const out = [];
      for (const value of values) out.push(await this.objectChoices(value, env, walk));
      return distinctChoices(out.flat());
    }
    const leaf = [{ expr: e, env }];
    const access = ts.isPropertyAccessExpression(e) || ts.isElementAccessExpression(e);
    if (!access && !ts.isIdentifier(e)) return leaf;
    const held = await this.heldValue(e);
    // A literal's property is read from the object it is on, which a write of the member is found on.
    if (held && !ts.isPropertyAssignment(held.parent) && !ts.isShorthandPropertyAssignment(held.parent)) {
      const place = walk.at.get(held);
      if (place !== undefined) {
        walk.low = Math.min(walk.low, place);
        return leaf;
      }
      walk.at.set(held, walk.path.push(held) - 1);
      const out = await this.objectChoices(held, env, walk);
      walk.path.pop();
      walk.at.delete(held);
      return out;
    }
    const name = access ? this.memberNameNode(e) : null;
    if (!name) return leaf;
    const out = [];
    for (const object of await this.objectChoices(e.expression, env, walk)) {
      const value = object?.expr ? await this.navigate(object.expr, object.env, [name.text], 0) : object;
      out.push(value?.expr ? await this.objectChoices(value.expr, value.env, walk) : [value]);
    }
    const found = distinctChoices(out.flat());
    // What no literal gives is left as the member it is.
    return found.some((value) => value?.expr || value?.write) ? found : leaf;
  }

  async evalFollowed(e, values, ctx, depth) {
    if (!values.some((value) => value?.expr)) return this.hole(e, values.find((value) => value?.write) || {});
    const origin = values.length > 1 ? null : "const";
    const lists = [];
    for (const value of values) {
      lists.push(value?.expr ? await this.evalDeclValue(value.expr, value.expr, value.env, ctx, depth, origin, e) : this.hole(e, value || {}));
    }
    return this.union(lists, ctx, values.length > 1 ? "conditional" : null);
  }

  // The name of `a.b`, or the literal key of `a["b"]`; null for a computed key.
  memberNameNode(e) {
    const ts = this.ts;
    if (ts.isPropertyAccessExpression(e)) return e.name;
    const arg = unwrap(ts, e.argumentExpression);
    return ts.isStringLiteral(arg) || ts.isNoSubstitutionTemplateLiteral(arg) ? arg : null;
  }

  // The value of a const object member, a const or an enum member; null for
  // any other declaration.
  async evalMemberDecl(decl, e, env, ctx, depth) {
    const ts = this.ts;
    if (ts.isPropertyAssignment(decl) && this.isConstObjectMember(decl)) {
      return await this.evalDeclValue(decl, decl.initializer, env, ctx, depth, "const", e);
    }
    if (ts.isShorthandPropertyAssignment(decl) && this.isConstObjectMember(decl)) {
      return await this.evalDeclValue(decl, decl.name, env, ctx, depth, "const", e);
    }
    if (this.isConstDeclaration(decl) && decl.initializer) return await this.evalDeclValue(decl, decl.initializer, env, ctx, depth, "const", e);
    if (ts.isEnumMember(decl) && decl.initializer) return await this.evalDeclValue(decl, decl.initializer, new Map(), ctx, depth, "const", e);
    const cls = this.fieldClass(decl);
    if (cls && this.isThisReadInMethod(e, cls)) {
      const proof = await this.provenField(decl);
      if (proof.expr) {
        const params = new Map((proof.ctor ? proof.ctor.parameters : []).map((p) => [p, { expr: null, env: new Map() }]));
        return await this.evalDeclValue(decl, proof.expr, params, ctx, depth, "const", e);
      }
    }
    return null;
  }

  // The class of an instance field declaration: a property, or a constructor parameter property.
  fieldClass(decl) {
    const ts = this.ts;
    if (ts.isPropertyDeclaration(decl)) return ts.isClassDeclaration(decl.parent) ? decl.parent : null;
    if (!ts.isParameter(decl) || !ts.isIdentifier(decl.name) || !ts.isConstructorDeclaration(decl.parent)) return null;
    if (!ts.isClassDeclaration(decl.parent.parent) || !isParameterProperty(ts, decl)) return null;
    return decl.parent.parent;
  }

  // `this.F` written directly in a method or accessor of `cls`, not its constructor or an initializer.
  isThisReadInMethod(e, cls) {
    const ts = this.ts;
    if (e.expression.kind !== ts.SyntaxKind.ThisKeyword) return false;
    const container = this.thisContainer(e);
    return !!container && container.parent === cls && !hasModifier(ts, container, ts.SyntaxKind.StaticKeyword) &&
      (ts.isMethodDeclaration(container) || ts.isGetAccessor(container) || ts.isSetAccessor(container));
  }

  // The function, or class property, whose `this` a node uses: arrow functions have none of their own.
  thisContainer(node) {
    const ts = this.ts;
    for (let p = node.parent; p; p = p.parent) {
      if (ts.isArrowFunction(p)) continue;
      if (ts.isFunctionLike(p) || ts.isClassStaticBlockDeclaration(p) || ts.isPropertyDeclaration(p)) return p;
    }
    return null;
  }

  isInstanceThisOf(node, cls) {
    const container = this.thisContainer(node);
    return !!container && container.parent === cls && !hasModifier(this.ts, container, this.ts.SyntaxKind.StaticKeyword);
  }

  // The name in `this.name` or `this["name"]`, for the `this` node; null for any other use.
  thisMemberName(node) {
    const ts = this.ts;
    const access = node.parent;
    const member = ts.isPropertyAccessExpression(access) || ts.isElementAccessExpression(access);
    return member && access.expression === node ? this.memberNameNode(access) : null;
  }

  // How the instance `this` of a class is used: the accesses `this.name`, and the first other use, which could
  // reach a field past every check below (`f(this)`, `this[k]`, `this.constructor`).
  thisUse(cls) {
    let use = this.thisUses.get(cls);
    if (use) return use;
    const ts = this.ts;
    use = { escape: null, accesses: [] };
    walkNodes(ts, cls, (n) => {
      if (n.kind !== ts.SyntaxKind.ThisKeyword || !this.isInstanceThisOf(n, cls)) return true;
      const access = n.parent;
      const name = this.thisMemberName(n);
      if (name && name.text !== "constructor") use.accesses.push({ node: access, name: name.text });
      else use.escape ||= n;
      return true;
    });
    this.thisUses.set(cls, use);
    return use;
  }

  // Over the non-test sources: the classes extending each declaration, and each `K.prototype`.
  async classIndex() {
    if (this.classIndexValue) return this.classIndexValue;
    const ts = this.ts;
    const subclasses = new Map();
    const prototypes = new Map();
    const index = { subclasses, prototypes, unnamed: new Set() }; // unnamed: the classes of an opaque base
    // Found first and read after, so that the names of all of them are asked for at once.
    const found = [];
    const names = [];
    for (const src of this.readByPath) {
      if (src.isTest) continue;
      await this.guarded(src, () => walkNodes(ts, src.sf, (node) => {
        if (node.heritageClauses && ts.isClassLike(node)) {
          found.push({ src, cls: node });
          for (const clause of node.heritageClauses) {
            if (clause.token !== ts.SyntaxKind.ExtendsKeyword) continue;
            for (const type of clause.types) names.push(...identifiersIn(ts, type.expression));
          }
        }
        if (ts.isPropertyAccessExpression(node) || ts.isElementAccessExpression(node)) {
          const key = this.memberNameNode(node);
          if (key && key.text === "prototype") {
            found.push({ src, access: node });
            const object = unwrap(ts, node.expression);
            const named = ts.isPropertyAccessExpression(object) ? object.name : object;
            if (ts.isIdentifier(named)) names.push(named);
          }
        }
        return true;
      }));
    }
    await this.checker.prefetchSymbols(names);
    for (const { src, cls, access } of found) await this.guarded(src, () => (cls ? this.indexSubclasses(cls, subclasses, index) : this.indexPrototype(access, prototypes)));
    this.classIndexValue = index;
    return index;
  }

  async indexSubclasses(cls, subclasses, index) {
    const ts = this.ts;
    const bases = new Set();
    for (const clause of cls.heritageClauses || []) {
      if (clause.token !== ts.SyntaxKind.ExtendsKeyword) continue;
      for (const type of clause.types) {
        await this.baseDecls(type.expression, bases, new Set());
        if (await this.isOpaqueBase(type.expression, new Set())) index.unnamed.add(cls);
      }
    }
    for (const d of bases) subclasses.set(d, [...(subclasses.get(d) || []), cls]);
    return true;
  }

  // Whether an `extends` expression may be a class of the program that is not found through class declarations and
  // const aliases: a parameter, a `let`, a call, an element access. A name from a package or a global is not.
  async isOpaqueBase(expr, seen) {
    const ts = this.ts;
    const e = unwrap(ts, expr);
    if (ts.isClassExpression(e)) return false;
    let root = e;
    while (ts.isPropertyAccessExpression(root)) root = unwrap(ts, root.expression);
    if (!ts.isIdentifier(root)) return true;
    const decls = await this.declsOf(ts.isPropertyAccessExpression(e) ? e.name : e);
    if (decls.length === 0) return !(await this.isOutsideProgram(e, root));
    for (const d of decls) {
      if (ts.isClassDeclaration(d)) continue;
      if (!ts.isVariableDeclaration(d) || !this.isConstDeclaration(d) || !d.initializer) return true;
      if (seen.has(d)) continue;
      seen.add(d);
      if (await this.isOpaqueBase(d.initializer, seen)) return true;
    }
    return false;
  }

  // Whether an `extends` base, named by `e` and rooted at the identifier `root`, cannot be a class of the program:
  // a standard global (GLOBAL_BASES), or an import of a package. Under noLib every global has no symbol, so any
  // other undeclared name may be one a program file assigns to `globalThis`.
  async isOutsideProgram(e, root) {
    const ts = this.ts;
    if (await this.isUndeclared(root)) return ts.isIdentifier(e) && (GLOBAL_BASES.has(e.text) || HTML_ELEMENTS.has(e.text));
    const sym = await this.checker.getSymbolAtLocation(root);
    if (!(sym.flags & ts.SymbolFlags.Alias)) return false;
    for (const d of await sym.declarationNodes()) {
      for (let p = d; p; p = p.parent) {
        if (!ts.isImportDeclaration(p) || !ts.isStringLiteral(p.moduleSpecifier)) continue;
        return this.isPackageImport(p.moduleSpecifier.text);
      }
    }
    return false;
  }

  // Whether an import that resolves to no program file is a package: a `node:` specifier, or a bare name that a
  // package.json declares as a registry dependency and no `paths` pattern of the tsconfig could map into the program.
  // What is installed never counts, so a result is the same with and without `node_modules`.
  isPackageImport(specifier) {
    if (/^[./]/.test(specifier)) return false;
    if (specifier.startsWith("node:")) return true;
    if (!this.req.packages.has(packageName(specifier))) return false;
    return !Object.keys(this.compiler.options.ownPaths || {}).some((pattern) => {
      const star = pattern.indexOf("*");
      return star < 0 ? pattern === specifier : specifier.startsWith(pattern.slice(0, star)) && specifier.endsWith(pattern.slice(star + 1));
    });
  }

  // The declarations an `extends` expression may name: those of every identifier in it, and, for a variable, of
  // those in its initializer (`const Base = K`, `const Mixed = mixin(K)`), so an alias of a class is a base of it.
  async baseDecls(expr, out, seen) {
    const ts = this.ts;
    const ids = identifiersIn(ts, expr);
    await this.checker.prefetchSymbols(ids);
    for (const id of ids) {
      for (const d of await this.declsOf(id)) {
        out.add(d);
        if (ts.isVariableDeclaration(d) && d.initializer && !seen.has(d)) {
          seen.add(d);
          await this.baseDecls(d.initializer, out, seen);
        }
      }
    }
  }

  async indexPrototype(access, prototypes) {
    const ts = this.ts;
    const object = unwrap(ts, access.expression);
    const named = ts.isPropertyAccessExpression(object) ? object.name : ts.isIdentifier(object) ? object : null;
    if (named) for (const d of await this.declsOf(named)) prototypes.set(d, [...(prototypes.get(d) || []), access]);
    return true;
  }

  // `this.F` in a method of the class holds the value a constructor parameter or constant gives it, when nothing
  // can set it twice or read it before it is set. { expr, ctor } for a proven field (`expr` is null for a
  // parameter property, whose value is not known); { why } for a field that fails a rule.
  async provenField(decl) {
    let proof = this.fieldProofs.get(decl);
    if (!proof) {
      proof = await this.proveField(decl);
      this.fieldProofs.set(decl, proof);
    }
    return proof;
  }

  async proveField(decl) {
    const ts = this.ts;
    const kinds = ts.SyntaxKind;
    const cls = this.fieldClass(decl);
    const param = ts.isParameter(decl);
    const name = param ? decl.name.text : memberNameText(ts, decl.name);
    if (!name) return { why: "has a computed name" };
    if (!param && [kinds.StaticKeyword, kinds.DeclareKeyword, kinds.AccessorKeyword].some((k) => hasModifier(ts, decl, k))) {
      return { why: "is not a plain instance field" };
    }
    if (!hasModifier(ts, decl, kinds.ReadonlyKeyword) && !ts.isPrivateIdentifier(decl.name)) return { why: "is neither readonly nor #private" };
    const index = await this.classIndex();
    if ((cls.heritageClauses || []).some((c) => c.token === kinds.ExtendsKeyword)) return { why: "belongs to a class that extends another" };
    const sub = index.subclasses.get(cls);
    if (sub) return { why: `belongs to a class extended by ${sub[0].name ? sub[0].name.text : "a class"}` };
    if ((await this.opaqueSubclassUses(cls)).length) return { why: "belongs to a class that may be extended through a base the analysis cannot name" };
    if (index.prototypes.has(cls)) return { why: "belongs to a class whose prototype is used" };
    const use = this.thisUse(cls);
    if (use.escape) return { why: "belongs to a class that uses `this` other than as `this.name`" };

    if (ts.isPrivateIdentifier(decl.name) && this.writtenThroughOther(cls, name, use)) return { why: "is set through another instance" };

    const ctor = cls.members.find((m) => ts.isConstructorDeclaration(m) && m.body) || null;
    const writes = use.accesses.filter((a) => a.name === name && this.isWriteTarget(a.node));
    if (param) return writes.length === 0 ? { expr: null, ctor } : { why: "is set more than once" };
    if (decl.initializer) {
      if (writes.length > 0) return { why: "is set more than once" };
      for (const m of cls.members.slice(0, cls.members.indexOf(decl))) {
        if (ts.isPropertyDeclaration(m) && !hasModifier(ts, m, kinds.StaticKeyword) && m.initializer && this.thisBeforeWrite(m, cls)) {
          return { why: "may be read before it is set" };
        }
      }
      return this.fieldValue(decl.initializer, cls, ctor);
    }
    if (writes.length !== 1) return { why: writes.length === 0 ? "is never set" : "is set more than once" };
    const assignment = writes[0].node.parent;
    const statement = assignment.parent;
    const top = ts.isBinaryExpression(assignment) && assignment.left === writes[0].node && assignment.operatorToken.kind === kinds.EqualsToken &&
      ts.isExpressionStatement(statement) && ctor && statement.parent === ctor.body;
    if (!top) return { why: "is set outside the constructor's top-level statements" };

    const before = ctor.body.statements.slice(0, ctor.body.statements.indexOf(statement));
    const early =
      ctor.parameters.some((p) => this.thisBeforeWrite(p, cls)) ||
      cls.members.some((m) => ts.isPropertyDeclaration(m) && !hasModifier(ts, m, kinds.StaticKeyword) && m.initializer && this.thisBeforeWrite(m, cls)) ||
      before.some((s) => this.thisBeforeWrite(s, cls) || this.returnsEarly(s));
    if (early) return { why: "may be read before it is set" };
    return this.fieldValue(assignment.right, cls, ctor);
  }

  // Whether the class writes `x.#name` for an `x` other than its own `this`, which `use` does not count.
  writtenThroughOther(cls, name, use) {
    const ts = this.ts;
    const own = new Set(use.accesses.map((a) => a.node));
    let found = false;
    walkNodes(ts, cls, (n) => {
      if (ts.isPropertyAccessExpression(n) && ts.isPrivateIdentifier(n.name) && n.name.text === name && !own.has(n) && this.isWriteTarget(n)) found = true;
      return !found;
    });
    return found;
  }

  fieldValue(expr, cls, ctor) {
    const ts = this.ts;
    let bad = false;
    walkNodes(ts, expr, (n) => {
      if (n.kind !== ts.SyntaxKind.ThisKeyword) return !bad;
      const access = n.parent;
      const callee = access.parent;
      const name = this.thisMemberName(n);
      const called = (ts.isCallExpression(callee) || ts.isNewExpression(callee)) && callee.expression === access;
      if (!name || called || !this.fieldNamed(cls, name.text) || this.isWriteTarget(access) || (ts.isTaggedTemplateExpression(callee) && callee.tag === access)) bad = true;
      return !bad;
    });
    return bad ? { why: "is set from a value that uses `this` other than to read a field" } : { expr, ctor };
  }

  // The instance field named `name`, a property or a parameter property, when no method or accessor shares the name.
  fieldNamed(cls, name) {
    const ts = this.ts;
    const found = [];
    for (const m of cls.members) {
      if (ts.isConstructorDeclaration(m)) {
        for (const p of m.parameters) if (isParameterProperty(ts, p) && ts.isIdentifier(p.name) && p.name.text === name) found.push(p);
      } else if (!hasModifier(ts, m, ts.SyntaxKind.StaticKeyword) && m.name && memberNameText(ts, m.name) === name) found.push(m);
    }
    if (found.length !== 1) return null;
    const [f] = found;
    return ts.isParameter(f) || (ts.isPropertyDeclaration(f) && !hasModifier(ts, f, ts.SyntaxKind.AccessorKeyword)) ? f : null;
  }

  // Whether the access `this.F` is assigned to, in any form: `=`, `+=`, `++`, `delete`, or a destructuring target.
  isWriteTarget(access) {
    const ts = this.ts;
    const kinds = ts.SyntaxKind;
    let cur = access;
    for (;;) {
      const p = cur.parent;
      if (!p) return false;
      if (isTransparent(ts, p)) {
        cur = p;
      } else if (ts.isBinaryExpression(p)) {
        return p.left === cur && p.operatorToken.kind >= kinds.FirstAssignment && p.operatorToken.kind <= kinds.LastAssignment;
      } else if (ts.isPrefixUnaryExpression(p) || ts.isPostfixUnaryExpression(p)) {
        return p.operator === kinds.PlusPlusToken || p.operator === kinds.MinusMinusToken;
      } else if (ts.isDeleteExpression(p)) {
        return true;
      } else if (ts.isForInStatement(p) || ts.isForOfStatement(p)) {
        return p.initializer === cur;
      } else if (ts.isArrayLiteralExpression(p) || ts.isObjectLiteralExpression(p) || ts.isSpreadElement(p) || ts.isSpreadAssignment(p) || (ts.isPropertyAssignment(p) && p.initializer === cur)) {
        cur = p;
      } else {
        return false;
      }
    }
  }

  // Whether `root` uses the instance `this` of the class in a way that runs code or reads a field: anything but
  // `this.G = e` with G a field and no `this` in e.
  thisBeforeWrite(root, cls) {
    const ts = this.ts;
    let hit = false;
    walkNodes(ts, root, (n) => {
      if (hit) return false;
      if (n.kind === ts.SyntaxKind.ThisKeyword && this.isInstanceThisOf(n, cls)) {
        const access = n.parent;
        const name = this.thisMemberName(n);
        const assignment = access.parent;
        const plain = name && ts.isBinaryExpression(assignment) && assignment.left === access && assignment.operatorToken.kind === ts.SyntaxKind.EqualsToken;
        if (!plain || !this.fieldNamed(cls, name.text) || containsThis(ts, assignment.right)) hit = true;
      }
      return !hit;
    });
    return hit;
  }

  // A `return` in a statement, outside nested functions.
  returnsEarly(statement) {
    const ts = this.ts;
    let hit = false;
    walkNodes(ts, statement, (n) => {
      if (ts.isReturnStatement(n)) hit = true;
      return !hit && !ts.isFunctionLike(n);
    });
    return hit;
  }

  // `config.exportPath` where `config` is a parameter.
  async evalParamMember(e, env, ctx, depth) {
    const ts = this.ts;
    const chain = [];
    let base = e;
    while (ts.isPropertyAccessExpression(base)) {
      chain.unshift(base.name.text);
      base = unwrap(ts, base.expression);
    }
    if (ts.isIdentifier(base)) {
      const baseDecl = (await this.declsOf(base))[0];
      if (baseDecl && ts.isParameter(baseDecl) && ts.isIdentifier(baseDecl.name)) return await this.evalParam(baseDecl, chain, e, env, ctx, depth);
    }
    return this.hole(e);
  }

  isConstObjectMember(prop) {
    const ts = this.ts;
    let node = prop;
    for (;;) {
      if (!node.parent || !ts.isObjectLiteralExpression(node.parent)) return false;
      const c = wrappedValue(ts, node.parent);
      const p = c.parent;
      if (!p) return false;
      if (this.isConstDeclaration(p) && p.initializer === c) return true;
      if (ts.isPropertyAssignment(p) && p.initializer === c) {
        node = p;
        continue;
      }
      return false;
    }
  }

  returnsOf(fn) {
    const ts = this.ts;
    const body = ts.bodyOf(fn);
    if (!ts.isBlock(body)) return [body];
    const out = [];
    walkNodes(ts, body, (n) => {
      if (n !== body && ts.isFunctionLike(n)) return false;
      if (ts.isReturnStatement(n) && n.expression) out.push(n.expression);
      return true;
    });
    return out;
  }

  async evalReturns(fn, env, ctx, depth) {
    const written = this.returnsOf(fn);
    if (written.length === 0) return null;
    const reached = [];
    for (const r of written) if (!(await this.isRuledOut(r, fn, env))) reached.push(r);
    const choice = ctx.once && this.returnChoice(fn);
    const prefixed = choice && (await this.prefixedWhereMissing(choice, env, ctx, depth));
    if (prefixed) return prefixed;
    const returns = reached.length > 0 ? reached : written;
    const lists = [];
    for (const r of returns) lists.push(await this.evalExpr(r, env, ctx, depth + 1));
    return this.union(lists, ctx, returns.length > 1 ? "conditional" : null);
  }

  // The environment of a function's body for a call with these arguments: a
  // parameter is bound to its argument (read in `env`), else to its default
  // (read in the body's own environment), else to nothing; a spread or rest
  // binds it and the rest to nothing.
  bindParams(fn, args, env) {
    const ts = this.ts;
    const inner = new Map(env);
    let spread = false;
    fn.parameters.forEach((param, i) => {
      const arg = args[i];
      if (spread || param.dotDotDotToken || (arg && ts.isSpreadElement(arg))) {
        spread = true;
        inner.set(param, { expr: null, env });
      } else if (arg) inner.set(param, { expr: arg, env });
      else if (param.initializer) inner.set(param, { expr: param.initializer, env: inner });
      else inner.set(param, { expr: null, env, missing: true });
    });
    return inner;
  }

  // A call to a function declared in the program: arguments are bound to its
  // parameters and its return expressions are evaluated (builders).
  async evalCall(call, env, ctx, depth) {
    const nameNode = this.calleeName(call.expression);
    if (!nameNode) return this.hole(call);
    const callee = unwrap(this.ts, call.expression);
    const followed = this.ts.isIdentifier(callee) ? null : await this.followedMember(callee, env, depth);
    if (followed) {
      const lists = [];
      for (const value of followed) {
        lists.push(value?.expr ? await this.evalFunctionCall(call, unwrap(this.ts, value.expr), env, ctx, depth) : this.hole(call, value || {}));
      }
      return this.union(lists, ctx, followed.length > 1 ? "conditional" : null);
    }
    const several = this.ts.isIdentifier(callee) ? null : await this.severalDeclarations(callee);
    if (several) return await this.evalSeveralCalls(call, several, env, ctx, depth);
    const decl = (await this.declsOf(nameNode)).find((d) => {
      const f = this.functionOfDecl(d);
      return f && this.ts.bodyOf(f);
    });
    // Which script's function runs depends on what a page loads.
    if (decl && this.ts.isFunctionDeclaration(decl) && decl.name) {
      const shared = await this.sharedDecls(decl.name.text);
      if (shared?.differ && shared.decls.includes(decl)) return this.hole(call);
    }
    const written = this.ts.isIdentifier(callee) ? null : await this.writtenRead(callee, decl);
    if (written && this.functionOfDecl(decl)) return this.hole(call, written);
    // A subclass's method may run in this one's place, so what this one returns is not what the call gives.
    if (!this.ts.isIdentifier(callee) && (await this.redeclaredAt(callee, decl))) return this.hole(call);
    return await this.evalFunctionCall(call, decl, env, ctx, depth);
  }

  // evalCall of a method that each of `decls` may be.
  async evalSeveralCalls(call, decls, env, ctx, depth) {
    const callee = unwrap(this.ts, call.expression);
    const read = async (decl) => ((await this.redeclaredAt(callee, decl)) ? null : this.evalFunctionCall(call, decl, env, ctx, depth));
    return (await this.agreedValue(call, callee, decls, read)) || this.hole(call);
  }

  // evalCall of the function `decl` declares or is.
  async evalFunctionCall(call, decl, env, ctx, depth) {
    const fn = this.functionOfDecl(decl);
    if (!fn || !this.ts.bodyOf(fn) || fn.getSourceFile().isDeclarationFile || ctx.stack.has(fn)) return this.hole(call);
    const builderName = this.builderByDecl.get(decl);
    const inner = this.bindParams(fn, call.arguments, env);
    ctx.stack.add(fn);
    let out;
    try {
      out = await this.evalReturns(fn, inner, ctx, depth);
    } finally {
      ctx.stack.delete(fn);
    }
    if (!out) return this.hole(call);
    if (builderName !== undefined) out = out.map((v) => withVia(withOrigin(v, "builder"), builderName));
    return out;
  }

  async applyPropFlows(variants, ctx, src, node) {
    let out = variants;
    for (let guard = 0; guard < 8; guard++) {
      let changed = false;
      const next = [];
      for (const v of out) {
        const expanded = await this.expandPropFlow(v, src, node, ctx.asked);
        if (expanded === null) next.push(v);
        else {
          changed = true;
          next.push(...expanded);
        }
      }
      out = next;
      if (!changed) break;
    }
    return out;
  }

  // The variants for the parameter holes of one function, all expanded at once so that the values of one call stay
  // together: one per set of values a site passes, plus the holes themselves when some site passes a value the
  // evaluator cannot read. Null when no hole is left to expand.
  async expandPropFlow(v, src, node, asked) {
    const waiting = (p) => p.hole !== undefined && p.param && !p.propFlowDone;
    const first = v.parts.find(waiting);
    if (!first) return null;
    const fn = first.param.parent;
    const mine = (p) => waiting(p) && p.param.parent === fn;
    const slots = new Map(v.parts.filter(mine).map((p) => [slotKey(p.param, p.propPath), p]));
    const flagged = { ...v, parts: v.parts.map((p) => (mine(p) ? { ...p, propFlowDone: true } : p)) };
    const values = await this.propValues(fn, slots, v, src, asked?.at || node, asked);
    if (values === null || (values.rows.length === 0 && !values.nonLiteral && !values.ruledOut)) return [flagged];
    // A value may be built from a parameter in turn, which is expanded once: a component may pass itself its own.
    const expanded = [...slots.values()].map((p) => ({ param: p.param, path: String(p.propPath) }));
    const inside = (part, through) => (hole) => {
      if (hole.hole === undefined || !hole.param) return hole;
      const within = [...(part.within || []), ...expanded];
      const done = hole.propFlowDone || within.some((w) => w.param === hole.param && w.path === String(hole.propPath));
      return { ...hole, within, propFlowDone: done, through: hole.param.parent === fn ? hole.through : through };
    };
    // For each hole, the parts that each value a site passes may give it.
    const given = new Map();
    const partsFor = async (part, value) => {
      const binding = this.boundName(part.param, part.propPath);
      const reaching = binding ? await this.writesReaching(binding, part.read) : [];
      if (reaching.length === 0) return [value];
      // What the function adds to a literal, or replaces it with, is what the URL holds.
      const ctx = this.newContext({ propFlow: false, record: false });
      const after = await this.afterWrites(binding, reaching, [makeVariant(value, "literal")], new Map(), ctx, 0);
      return after.write ? { write: after.write } : after.variants.map((each) => each.parts);
    };
    const out = new Map();
    const add = (variant) => {
      const key = variant.parts.map(valueKey).join("\x01");
      if (!out.has(key) || variant.parts.some((p) => p.write)) out.set(key, withConfidence(withOrigin(variant, "prop_flow"), "possible"));
    };
    for (const { row, through } of values.rows) {
      let built = [[]];
      for (const part of v.parts) {
        let options = [[part]];
        if (mine(part)) {
          const key = slotKey(part.param, part.propPath);
          const value = row.get(key);
          const unread = { ...part, propFlowDone: true };
          if (value === null) options = [[unread]];
          else {
            if (!given.has(part)) given.set(part, new Map());
            if (!given.get(part).has(value)) given.get(part).set(value, await partsFor(part, value));
            const found = given.get(part).get(value);
            options = found.write ? [[{ ...unread, write: found.write }]] : found.map((parts) => parts.map(inside(part, through)));
          }
        }
        built = built.flatMap((head) => options.map((tail) => [...head, ...tail])).slice(0, this.req.limits.max_url_variants + 1);
      }
      for (const parts of built) add({ ...v, parts });
    }
    // Some site passes a value the evaluator cannot read: the hole stays, unproven.
    if (values.nonLiteral) add(flagged);
    const unread = (variant) => variant.parts.some((p) => p.hole !== undefined && p.param && p.param.parent === fn);
    return [...out.values()].sort((a, b) => unread(a) - unread(b));
  }

  // The values passed for the parameters and props of a component or hook that `slots` names, one row per set that a
  // call or JSX site passes, with the parameter's default for a site that omits one. A site gives none where a test
  // on a read in `v`, or above the request `at`, fails for its arguments. Those of any other function only where the
  // parameter is the whole URL of a request that it makes as handed; its value stays unknown beside them unless
  // onlyCalledAs proves them all. Null when the function is not followed.
  async propValues(fn, slots, v, src, at, asked) {
    const ts = this.ts;
    if (!fn || !ts.isFunctionLike(fn)) return null;
    let target = this.propFlowTarget(fn);
    const helper = target === null;
    let decl = null;
    if (helper) {
      decl = v.parts.length === 1 && asked && (await this.requestsAsHanded(fn, asked.at, asked.url)) && (await this.helperDeclaration(fn));
      if (!decl) return null;
      target = { name: decl.name.text, key: decl.name.text };
    }
    const { name, key } = target;
    const wanted = [...slots].map(([slot, { param, propPath }]) => {
      const label = ts.isIdentifier(param.name) ? [param.name.text, ...propPath].join(".") : propPath.join(".");
      return { slot, param, propPath, label, index: fn.parameters.indexOf(param) };
    });
    const reads = [at, ...v.parts.filter((p) => p.param?.parent === fn).map((p) => p.read), ...v.parts.map((p) => p.through)];
    const tests = [...(v.tests || []), ...reads.filter((each) => each && isWithin(each, fn)).flatMap((each) => this.conditionsAbove(each, fn))];
    const rows = new Map();
    let nonLiteral = false;
    let ruledOut = false;
    let kept = false;
    const listed = new Set(); // the calls and elements that give a value, read or not
    const unreadable = (label, where, node, why) => {
      this.addLimitation("unresolved_prop_value", where, node, `${name}: \`${label}\` feeds a URL but ${why}`);
    };
    // What the helper passes the URL to may have a default of its own for it.
    const sentTo = helper ? await this.helperNamed(asked.at) : null;
    const sentAs = sentTo?.parameters[asked.at.arguments.findIndex((each) => unwrap(ts, each) === unwrap(ts, asked.url))];
    for (const site of await this.sitesOf(fn, key)) {
      if (site.src.isTest && !src.isTest) continue;
      // A configured client's call is listed where it is written, under whatever name it has there.
      if (helper && (await this.isClientsUrl(site, wanted[0].index, wanted[0].propPath))) continue;
      const reached = site.tie === "untied" ? true : await this.siteReaches(tests, fn, site);
      if (reached === false) {
        ruledOut = true;
        continue;
      }
      kept = true;
      // For each slot, the values this site may give it: null for one that cannot be read, none where it is omitted.
      const options = [];
      for (const { param, propPath, label, index } of wanted) {
        let found = [];
        if (site.tie === "untied") {
          unreadable(label, site.src, site.node, `this site's \`${site.target}\` could not be traced to ${name}'s declaration`);
          found = [null];
        } else if (reached === null) {
          unreadable(label, site.src, site.node, "whether this site's arguments reach the request depends on a test that cannot be decided");
          found = [null];
        } else {
          let value = await this.siteValue(site, index, propPath);
          const omitted = value === undefined;
          if (omitted) value = await this.siteDefault(fn, site, index, param, propPath);
          if (value !== undefined) {
            const texts = value && (omitted ? (await this.literalTexts(value))?.map((text) => [{ text }]) : await this.siteParts(value));
            found = texts || [null];
            if (!texts && !omitted) unreadable(label, site.src, site.node, "this site passes a value that is not a string literal");
            else if (!texts) {
              const owner = value && this.sourceOf(value.expr);
              if (owner) unreadable(label, owner, value.expr, "its default is not a string literal");
              else unreadable(label, site.src, site.node, "its default cannot be read");
            }
          }
        }
        options.push(found);
      }
      if (options.every((each) => each.length === 0)) continue;
      // The default stands in for `undefined`, and what is read of an argument may leave that out.
      const passed = helper && (wanted[0].param.initializer || sentAs?.initializer) && site.node.arguments[wanted[0].index];
      if (!passed || isNeverUndefined(ts, passed)) listed.add(site.node);
      // Which value of one goes with which of another is not known.
      if (options.filter((each) => each.length > 1).length > 1) {
        for (const [i, each] of options.entries()) {
          if (each.length < 2) continue;
          unreadable(wanted[i].label, site.src, site.node, "this site chooses between values for more than one parameter of the URL");
          options[i] = [null];
        }
      }
      let product = [[]];
      for (const each of options) product = product.flatMap((head) => (each.length ? each : [null]).map((value) => [...head, value]));
      for (const values of product) {
        if (values.every((value) => value === null)) nonLiteral = true;
        else {
          const read = values.map((parts) => (parts ? `=${parts.map(valueKey).join("")}` : "?")).join("\x01");
          rows.set(read, { row: new Map(values.map((parts, i) => [wanted[i].slot, parts])), through: site.node });
        }
      }
    }
    if (helper) {
      // A list that is cut would leave callers out, the unknown value with them.
      if (rows.size >= this.req.limits.max_url_variants) return null;
      // A member of an object handed in may be written before the request, so only a whole parameter is proven.
      nonLiteral ||= wanted[0].propPath.length > 0 || !(await this.onlyCalledAs(decl, fn, listed));
    }
    // Only max_url_variants of them are kept: sorted, the same ones whatever order the sites are read in.
    return { rows: [...rows.keys()].sort().map((read) => rows.get(read)), nonLiteral, ruledOut: ruledOut && !kept };
  }

  // Whether the arguments of `site` reach what stands under `tests` (conditionsAbove in `fn`, or a ternary in the URL):
  // false where a test that can be decided fails for them, null where one that cannot reads what the site writes out.
  async siteReaches(tests, fn, site) {
    let reached = true;
    for (const { condition, holds, clause } of tests) {
      const is = clause ? await this.clauseAt(clause, fn, site) : condition && (await this.decidedAt(condition, fn, site));
      if (is === null) {
        const on = clause ? clause.parent.parent.expression : condition;
        if (on && (await this.readsWritten(on, fn, site))) reached = null;
      } else if (is !== holds) return false;
    }
    return reached;
  }

  // Whether `condition` holds at the site. Only `p`, `!p`, `p === literal`, `p !== literal` and `&&` or `||` of those
  // are decided, `p` as passedLiteral reads it; null for anything else.
  async decidedAt(condition, fn, site) {
    const ts = this.ts;
    const K = ts.SyntaxKind;
    const e = unwrap(ts, condition);
    const op = ts.isBinaryExpression(e) ? e.operatorToken.kind : null;
    if (op === K.AmpersandAmpersandToken || op === K.BarBarToken) return await this.logical(e, (x) => this.decidedAt(x, fn, site));
    if (op === K.EqualsEqualsEqualsToken || op === K.ExclamationEqualsEqualsToken) {
      const [name, other] = literalOf(ts, e.left) ? [e.right, e.left] : [e.left, e.right];
      const literal = literalOf(ts, other);
      const passed = literal && (await this.passedLiteral(name, fn, site));
      return passed && (passed.value === literal.value) === (op === K.EqualsEqualsEqualsToken);
    }
    const negated = ts.isPrefixUnaryExpression(e) && e.operator === K.ExclamationToken;
    const passed = await this.passedLiteral(negated ? e.operand : e, fn, site);
    return passed && Boolean(passed.value) !== negated;
  }

  async clauseAt(clause, fn, site) {
    const { on, labels, holds } = this.clauseTest(clause, null);
    const passed = await this.passedLiteral(on, fn, site);
    const cases = labels.map((label) => literalOf(this.ts, label));
    if (!passed || !cases.every(Boolean)) return null;
    return cases.some((each) => each.value === passed.value) ? holds : !holds;
  }

  // What `expr` is at the site, as { value }, where it is a parameter of `fn` or a name its parameter list takes apart,
  // never assigned, and the site writes it as a literal or leaves it to a literal default. A site inside `fn` passes on
  // what one run of it holds, so it decides nothing.
  async passedLiteral(expr, fn, site) {
    const ts = this.ts;
    const name = unwrap(ts, expr);
    if (!ts.isIdentifier(name) || isWithin(site.node, fn)) return null;
    const decl = (await this.declsOf(name))[0];
    if (!decl) return null;
    const element = ts.isBindingElement(decl) ? decl : null;
    const param = element ? element.parent.parent : decl;
    if (!ts.isParameter(param) || param.parent !== fn || !ts.isIdentifier(decl.name) || decl.dotDotDotToken) return null;
    const key = element && ts.isObjectBindingPattern(element.parent) ? nameText(ts, element.propertyName || element.name) : null;
    const index = fn.parameters.indexOf(param);
    if (element) {
      if (key === null || (site.kind === "call" && !site.node.arguments[index]) || (await this.hasDefaultProps(fn))) return null;
    }
    if ((await this.writesOf(decl.name, decl)).length > 0) return null;
    const passed = this.passedAt(site, index, key);
    if (passed.open) return null;
    const given = passed.expr ? literalOf(ts, passed.expr) : { value: passed.value };
    if (!given || given.value !== undefined) return given;
    return decl.initializer ? literalOf(ts, decl.initializer) : given;
  }

  // What a site passes for the parameter at `index`, or for its member `key`: { expr } as written, { value: true } for a
  // JSX flag, {} for nothing; `open` where something else may give it, as a spread does.
  passedAt(site, index, key) {
    const ts = this.ts;
    if (site.kind === "jsx") {
      if (index !== 0 || key === null || key === "children") return { open: true };
      const { properties } = site.node.attributes;
      const spread = properties.findLast((each) => ts.isJsxSpreadAttribute(each));
      const open = Boolean(spread);
      const found = properties.findLast((each) => !ts.isJsxSpreadAttribute(each) && each.name.getText() === key);
      if (!found) return { open, expr: spread?.expression };
      return found.initializer ? { open, expr: this.jsxInitializerValue(found.initializer)?.expr } : { open, value: true };
    }
    const args = site.node.arguments;
    if (args.slice(0, index + 1).some((arg) => ts.isSpreadElement(arg))) return { open: true };
    const arg = args[index];
    if (key === null || !arg) return { expr: arg };
    const literal = unwrap(ts, arg);
    if (!ts.isObjectLiteralExpression(literal)) return { open: true, expr: literal };
    const open = literal.properties.some((p) => ts.isSpreadAssignment(p) || ts.isComputedPropertyName(p.name));
    const found = literal.properties.findLast((p) => p.name && nameText(ts, p.name) === key);
    if (!found) return { open, expr: open ? literal : undefined };
    if (ts.isPropertyAssignment(found)) return { open, expr: found.initializer };
    return { open, expr: ts.isShorthandPropertyAssignment(found) ? found.name : found };
  }

  // Whether `expr` reads, itself or through what it names in `fn`, something the site writes out for a parameter.
  async readsWritten(expr, fn, site) {
    const ts = this.ts;
    const queue = [[expr, null, undefined]];
    const seen = new Set();
    for (const [each, carried, inherited] of queue) {
      for (const node of this.namesRead(each)) {
        // Of `a.b.c`, or of a name taken out of `a`, what `a` gives as `b`.
        let base = node;
        let key = carried;
        for (; ts.isPropertyAccessExpression(base); base = unwrap(ts, base.expression)) key = base.name.text;
        let decl = (await this.declsOf(base))[0];
        let fallback = inherited;
        for (; decl && ts.isBindingElement(decl); decl = decl.parent.parent) {
          fallback ||= decl.initializer;
          if (!decl.dotDotDotToken) key = ts.isObjectBindingPattern(decl.parent) ? nameText(ts, decl.propertyName || decl.name) : null;
        }
        if (!decl || decl === fn || !isWithin(decl, fn)) continue;
        if (ts.isParameter(decl)) {
          if (decl.parent === fn && (await this.isWrittenFor(decl, key, fallback, fn, site))) return true;
          continue;
        }
        let held = null;
        if (ts.isFunctionDeclaration(decl)) held = decl.body;
        else if (ts.isVariableDeclaration(decl) && this.isConstDeclaration(decl)) held = decl.initializer;
        // What a hook or an awaited call gives is known only as the app runs.
        if (!held || ts.isAwaitExpression(held) || (ts.isCallExpression(held) && HOOK_NAME_RE.test(this.calleeName(held.expression)?.text || ""))) continue;
        const read = `${held.pos}:${key}`;
        if (seen.has(read)) continue;
        seen.add(read);
        queue.push([held, key, fallback]);
      }
    }
    return false;
  }

  // The names and `a.b` chains `expr` reads.
  namesRead(expr) {
    const ts = this.ts;
    const found = [];
    const visit = (node) => {
      // Of `mode.has(x)`, the name read is `mode`.
      if (ts.isCallExpression(node)) {
        const callee = unwrap(ts, node.expression);
        walkNodes(ts, ts.isPropertyAccessExpression(callee) ? callee.expression : callee, visit);
        for (const argument of node.arguments) walkNodes(ts, argument, visit);
        return false;
      }
      let base = node;
      while (ts.isPropertyAccessExpression(base)) base = unwrap(ts, base.expression);
      // Of `f(p).a`, the `p` inside.
      if (!ts.isIdentifier(base)) return true;
      found.push(node);
      return false;
    };
    walkNodes(ts, expr, visit);
    return found;
  }

  // Whether the site writes out what `fn` reads of `param`, at its member `key` if not null.
  async isWrittenFor(param, key, fallback, fn, site) {
    const index = fn.parameters.indexOf(param);
    if (site.kind === "jsx") {
      if (index !== 0) return false;
      if (key === null) return true;
    }
    const { value, expr, open } = this.passedAt(site, index, key);
    if (value) return true;
    if (expr) return await this.isWritten(expr);
    if (open) return false;
    if (site.kind === "jsx" && (await this.hasDefaultProps(fn))) return true;
    const given = fallback || param.initializer;
    return Boolean(given) && (await this.isWritten(given));
  }

  // Whether `expr` is written in the source, made of no value of the run.
  async isWritten(expr, seen = new Set()) {
    const ts = this.ts;
    const e = unwrap(ts, expr);
    if (literalOf(ts, e) || ts.isTemplateExpression(e) || ts.isObjectLiteralExpression(e)) return true;
    if (ts.isArrayLiteralExpression(e) || ts.isFunctionLike(e) || ts.isNewExpression(e)) return true;
    if (ts.isPrefixUnaryExpression(e)) return await this.isWritten(e.operand, seen);
    let parts = null;
    if (ts.isBinaryExpression(e)) parts = [e.left, e.right];
    else if (ts.isConditionalExpression(e)) parts = [e.condition, e.whenTrue, e.whenFalse];
    else if (ts.isElementAccessExpression(e)) parts = [e.expression, e.argumentExpression];
    if (parts) {
      for (const part of parts) {
        if (!(await this.isWritten(part, seen))) return false;
      }
      return true;
    }
    if (!ts.isIdentifier(e) && !ts.isPropertyAccessExpression(e)) return false;
    let decl = (await this.declsOf(e.name || e))[0];
    while (decl && ts.isBindingElement(decl)) decl = decl.parent.parent;
    if (!decl || seen.has(decl)) return Boolean(decl);
    seen.add(decl);
    if (ts.isEnumDeclaration(decl) || ts.isEnumMember(decl) || ts.isFunctionDeclaration(decl) || ts.isClassDeclaration(decl)) return true;
    const held = ts.isPropertyAssignment(decl) || (ts.isVariableDeclaration(decl) && this.isConstDeclaration(decl));
    return Boolean(held && decl.initializer) && (await this.isWritten(decl.initializer, seen));
  }

  // What the defaults of `param` give at `propPath` where `site` leaves it out: { expr, env }; null where one cannot be
  // read; undefined where none applies.
  async siteDefault(fn, site, index, param, propPath) {
    const ts = this.ts;
    // The default at the first level the site leaves out stands for all below it.
    let level = 0;
    while (level < propPath.length && (await this.siteValue(site, index, propPath.slice(0, level))) !== undefined) level += 1;
    if (site.kind === "jsx" && level === 1 && (await this.hasDefaultProps(fn))) return null;
    const defaults = [param.initializer];
    let pattern = param.name;
    for (const name of propPath) {
      const element = pattern && ts.isObjectBindingPattern(pattern) ? pattern.elements.find((el) => !el.dotDotDotToken && nameText(ts, el.propertyName || el.name) === name) : null;
      defaults.push(element?.initializer);
      pattern = element?.name;
    }
    for (; level <= propPath.length; level += 1) {
      if (!defaults[level]) continue;
      if (level === propPath.length) return { expr: defaults[level], env: new Map() };
      const found = await this.objectLiteralOf(defaults[level], new Map(), 0);
      const value = found ? await this.navigateSite(found, propPath.slice(level)) : null;
      if (value !== undefined) return value;
    }
    return undefined;
  }

  // Whether something writes `defaultProps` on the component `fn`: what a site leaves out of it is then not known.
  async hasDefaultProps(fn) {
    let found = this.defaultPropsOf.get(fn);
    if (found === undefined) {
      found = false;
      for (const base of this.defaultPropsBases) {
        if (!found) found = (await this.tieExpr(base, fn, 0)) !== "other";
      }
      this.defaultPropsOf.set(fn, found);
    }
    return found;
  }

  // Whether every use of the function `fn` that `decl` names is one of the calls `listed`. Proven only where nothing
  // outside its file can name it: of an exported function, or of a global script's, the callers cannot all be told.
  async onlyCalledAs(decl, fn, listed) {
    const ts = this.ts;
    const sf = decl.getSourceFile();
    const statement = ts.isVariableDeclaration(decl) ? decl.parent.parent : decl;
    if (!this.hasModuleSyntax(sf) || hasModifier(ts, statement, ts.SyntaxKind.ExportKeyword) || this.hasDynamicScope(sf)) return false;
    // A hook such as `useCallback` is handed the function itself.
    if (this.functionOfDecl(decl) !== fn) return false;
    for (const ref of await this.refsOf(decl, sf)) {
      // Only the function's own `arguments` can change what it was handed.
      if (ref.text === "arguments" && !isWithin(ref, fn)) continue;
      const { node, parent } = parentThroughTransparent(ts, ref);
      if (!listed.has(parent) || parent.expression !== node) return false;
    }
    return true;
  }

  // The declaration that names `fn` where it is a function declaration or a `const` function, also one kept by
  // `useCallback`, that is the only one a call of the name can run; a method or a member may be called through the
  // object that holds it.
  async helperDeclaration(fn) {
    const ts = this.ts;
    if (fn.asteriskToken || fn.parameters.some((p) => p.dotDotDotToken || p.name.getText() === "this")) return null;
    let decl = null;
    if (ts.isFunctionDeclaration(fn)) decl = fn.name ? fn : null;
    else if (ts.isArrowFunction(fn) || (ts.isFunctionExpression(fn) && !fn.name)) {
      let { node, parent } = parentThroughTransparent(ts, fn);
      if (ts.isCallExpression(parent) && this.calleeName(parent.expression)?.text === "useCallback" && parent.arguments[0] === node) {
        parent = parentThroughTransparent(ts, parent).parent;
      }
      if (ts.isVariableDeclaration(parent) && ts.isIdentifier(parent.name) && this.isConstDeclaration(parent)) decl = parent;
    }
    if (!decl || (await this.assignmentsOf(decl)).length > 0) return null;
    // Global scripts of several pages may declare the name, and the checker merges them.
    return (await this.sharedDecls(decl.name.text))?.decls.length > 1 ? null : decl;
  }

  // Whether `fn` requests, in the call `at`, the URL `url` as it was handed it: a parameter of `fn`, or a member or a
  // destructured name of one, that `fn` never writes, with nothing before the request that could turn it back.
  async requestsAsHanded(fn, at, url) {
    const ts = this.ts;
    let root = url && unwrap(ts, url);
    while (root && ts.isPropertyAccessExpression(root)) root = unwrap(ts, root.expression);
    if (!root || !ts.isIdentifier(root)) return false;
    let param = (await this.declsOf(root))[0];
    while (param && (ts.isBindingElement(param) || ts.isObjectBindingPattern(param))) param = param.parent;
    if (!param || !ts.isParameter(param) || param.parent !== fn) return false;
    let node = at;
    // What is done with the response comes after the request.
    const chained = (parent) =>
      ts.isAwaitExpression(parent) || ts.isParenthesizedExpression(parent) || ts.isNonNullExpression(parent) || ts.isAsExpression(parent) ||
      ((ts.isPropertyAccessExpression(parent) || ts.isCallExpression(parent)) && parent.expression === node);
    while (node !== ts.bodyOf(fn) && node.parent && chained(node.parent)) node = node.parent;
    if (node !== ts.bodyOf(fn)) {
      let statement = node.parent;
      if (statement && ts.isVariableDeclaration(statement) && statement.initializer === node) statement = statement.parent.parent;
      else if (!statement || !(ts.isReturnStatement(statement) || ts.isExpressionStatement(statement))) return false;
      while (statement !== ts.bodyOf(fn)) {
        const holder = statement.parent;
        if (!holder) return false;
        if (ts.isBlock(holder)) {
          const before = holder.statements.slice(0, holder.statements.indexOf(statement));
          if (!before.every((each) => ts.isExpressionStatement(each) || ts.isVariableStatement(each))) return false;
        } else if (!(ts.isTryStatement(holder) && statement === holder.tryBlock)) return false;
        statement = holder;
      }
    }
    let written = false;
    const names = (target) => {
      let each = unwrap(ts, target);
      while (ts.isPropertyAccessExpression(each) || ts.isElementAccessExpression(each)) each = unwrap(ts, each.expression);
      return !ts.isIdentifier(each) || each.text === root.text;
    };
    walkNodes(ts, ts.bodyOf(fn), (each) => {
      if (ts.isBinaryExpression(each) && each.operatorToken.kind >= ts.SyntaxKind.FirstAssignment && each.operatorToken.kind <= ts.SyntaxKind.LastAssignment) {
        written ||= names(each.left);
      }
      return true;
    });
    return !written;
  }

  // The function's display name and the name its sites are found by, or null
  // when it is neither a component nor a hook. An anonymous component
  // exported as the default (`export default memo(({ path }) => ...)`) is
  // found through the module's default key.
  propFlowTarget(fn) {
    const ts = this.ts;
    const name = callerName(ts, fn);
    if (isComponentName(name) || HOOK_NAME_RE.test(name || "")) return { name, key: name };
    if (name !== "default" || !containsJsxOutsideNestedFunctions(ts, ts.bodyOf(fn))) return null;
    return { name: "the default export", key: this.defaultKey(fn.getSourceFile().fileName) };
  }

  async isClientsUrl(site, index, propPath) {
    const known = site.kind === "call" && (await this.knownClientCall(site.node));
    if (!known || known.spec === UNRESOLVED) return false;
    const url = await this.requestUrl(site.node, known.spec, known.verb);
    const value = await this.siteValue(site, index, propPath);
    return Boolean(url && value) && url.expr === value.expr;
  }

  sourceOf(node) {
    const sf = node.getSourceFile();
    return this.sources.find((s) => s.sf === sf) || null;
  }

  // The program also holds files that are not scanned, as a gitignored module a listed file imports.
  pathOf(node) {
    return this.sourceOf(node)?.path ?? node.getSourceFile().fileName;
  }

  // The URL parts of each value a site may pass: a string, or a template that starts as a path, whose other parts
  // stay holes of the site. Null where one of them is neither.
  async siteParts(value) {
    const ctx = this.newContext({ propFlow: false, record: false });
    const values = [];
    const variants = await this.evalExpr(value.expr, value.env, ctx, 0);
    if (ctx.truncated) return null;
    for (const v of variants) {
      const parts = compress(v.parts);
      const path = parts.length > 0 && parts[0].hole === undefined && parts[0].text.startsWith("/");
      if (!path && parts.some((part) => part.hole !== undefined)) return null;
      values.push(parts.length ? parts : [{ text: "" }]);
    }
    return values;
  }

  async literalTexts(value) {
    const ctx = this.newContext({ propFlow: false, record: false });
    const variants = await this.evalExpr(value.expr, value.env, ctx, 0);
    const texts = [];
    for (const v of variants) {
      const parts = compress(v.parts);
      if (parts.some((p) => p.hole !== undefined)) return null;
      texts.push(parts.length ? parts[0].text : "");
    }
    return texts;
  }

  // undefined: not passed; null: passed but unreadable; else {expr, env}.
  async siteValue(site, index, propPath) {
    if (site.kind === "call") return await this.callSiteValue(site.node.arguments, index, propPath);
    if (index !== 0 || propPath.length === 0) return null;
    const attrValue = this.jsxAttributeValue(site.node.attributes.properties, propPath[0]);
    if (!attrValue || propPath.length === 1) return attrValue;
    const found = await this.objectLiteralOf(attrValue.expr, attrValue.env, 0);
    return found ? await this.navigateSite(found, propPath.slice(1)) : null;
  }

  async callSiteValue(args, index, propPath) {
    if (args.slice(0, index + 1).some((a) => this.ts.isSpreadElement(a))) return null;
    const arg = args[index];
    if (!arg) return undefined;
    if (propPath.length === 0) return { expr: arg, env: new Map() };
    const found = await this.objectLiteralOf(arg, new Map(), 0);
    return found ? await this.navigateSite(found, propPath) : null;
  }

  // The last value given for JSX attribute `name`: a spread after it may
  // override it, so it is then unreadable, as is a spread with no attribute.
  jsxAttributeValue(properties, name) {
    const ts = this.ts;
    let spread = false;
    let attrValue;
    for (const attr of properties) {
      if (ts.isJsxSpreadAttribute(attr)) {
        spread = true;
      } else if (attr.name.getText() === name) {
        spread = false;
        attrValue = this.jsxInitializerValue(attr.initializer);
      }
    }
    if (attrValue === undefined) return spread ? null : undefined;
    return attrValue;
  }

  jsxInitializerValue(init) {
    const ts = this.ts;
    if (init && ts.isStringLiteral(init)) return { expr: init, env: new Map() };
    if (init && ts.isJsxExpression(init) && init.expression) return { expr: init.expression, env: new Map() };
    return null;
  }

  async navigateSite(found, propPath) {
    let cur = found;
    for (let i = 0; i < propPath.length; i++) {
      const prop = await this.propertyValue(cur.object, propPath[i], cur.env);
      if (prop.ambiguous) return null;
      if (prop.value === null) return undefined;
      if (i === propPath.length - 1) return { expr: prop.value, env: cur.env };
      const next = await this.objectLiteralOf(prop.value, cur.env, 0);
      if (!next) return null;
      cur = next;
    }
    return null;
  }

  // Call and JSX sites whose name may denote `fn`: each is tied to `fn`
  // through the checker (`tie: "fn"`), or could not be traced (`tie:
  // "untied"`, its value then unknown). Sites of other declarations are dropped.
  async sitesOf(fn, name) {
    const ts = this.ts;
    if (this.callSites.has(fn)) return this.callSites.get(fn);
    // A component or a hook is also handed on: rendered, wrapped, or called on an object that holds it. A plain function
    // is followed only where it is called by a name of its own, or on a module.
    const plain = this.propFlowTarget(fn) === null;
    const names = await this.aliasNames(new Set([name]), { wrapperCalls: !plain });
    const index = await this.siteIndex();
    if (!plain) for (const each of names) for (const holder of this.holderNames.get(each) || []) names.add(holder);
    const sites = [];
    const bySource = new Map();
    for (const entry of [...names].flatMap((each) => index.get(each) || []).sort((a, b) => a.order - b.order)) {
      if (!bySource.has(entry.src)) bySource.set(entry.src, []);
      bySource.get(entry.src).push(entry);
    }
    for (const [src, entries] of bySource) {
      await this.guarded(src, async () => {
        const modules = plain ? moduleNames(ts, src.sf) : null;
        for (const entry of entries) if (!plain || callsByName(ts, entry, modules)) await this.addSite(sites, entry, fn);
      });
    }
    this.callSites.set(fn, sites);
    return sites;
  }

  // Each call and JSX element by the name it is made under, in the order of the sources. Also fills holderNames, what
  // else a name may go by (`t.Cell` of `{ Cell: UrlCell }` or `t.Cell = UrlCell`, `X` of
  // `const X = small ? UrlCell : Row`), memberValues, what is assigned to each member name, and defaultPropsBases, the
  // objects whose `defaultProps` are written.
  async siteIndex() {
    if (this.namedSites) return this.namedSites;
    const ts = this.ts;
    const index = new Map();
    this.holderNames = new Map();
    this.memberValues = new Map();
    this.givenMembers = new Map();
    this.defaultPropsBases = [];
    const holds = (holder, expr) => {
      for (const value of valuesOf(ts, unwrap(ts, expr))) {
        if (!ts.isIdentifier(value)) continue;
        let holders = this.holderNames.get(value.text);
        if (!holders) this.holderNames.set(value.text, (holders = new Set()));
        holders.add(holder);
      }
    };
    const assigned = ({ left, right }) => {
      if (ts.isPropertyAccessExpression(left)) {
        holds(left.name.text, right);
        let values = this.memberValues.get(left.name.text);
        if (!values) this.memberValues.set(left.name.text, (values = []));
        values.push(right);
      }
      for (let at = left; ts.isPropertyAccessExpression(at); at = at.expression) {
        if (at.name.text === "defaultProps") this.defaultPropsBases.push(at.expression);
      }
    };
    let order = 0;
    for (const src of this.sources) {
      await this.guarded(src, () =>
        walkNodes(ts, src.sf, (node) => {
          const key = ts.isPropertyAssignment(node) || (ts.isVariableDeclaration(node) && node.initializer && ts.isIdentifier(node.name)) ? nameText(ts, node.name) : null;
          if (key !== null) holds(key, node.initializer);
          if (ts.isBinaryExpression(node) && node.operatorToken.kind === ts.SyntaxKind.EqualsToken) assigned(node);
          let target = null;
          let kind = null;
          if (ts.isCallExpression(node)) {
            target = this.calleeName(node.expression);
            kind = "call";
          } else if (ts.isJsxSelfClosingElement(node) || ts.isJsxOpeningElement(node)) {
            target = ts.isIdentifier(node.tagName) ? node.tagName : ts.isPropertyAccessExpression(node.tagName) ? node.tagName.name : null;
            kind = "jsx";
          }
          if (target) {
            if (!index.has(target.text)) index.set(target.text, []);
            index.get(target.text).push({ kind, node, src, target, order: order++ });
          }
          return true;
        }),
      );
    }
    return (this.namedSites = index);
  }

  async addSite(sites, { kind, node, src, target }, fn) {
    const decls = await this.declsOf(target);
    const outside = decls.length === 0 && (await this.importsFromOutside(target));
    const access = target.parent && this.ts.isPropertyAccessExpression(target.parent) && target.parent.name === target ? target.parent : null;
    let tie = "other";
    if (!outside) tie = access ? await this.tieMember(access, decls, fn, 0) : await this.tieName(target, decls, fn, 0);
    if (tie !== "other") sites.push({ kind, node, src, tie, target: target.text });
  }

  // tieDecls for the member `access`, which may be given another value than the one that declares it. It is another
  // declaration still where nothing assigned to a member of that name may be `fn`: `Menu.Item = MenuItem` is no `Item`.
  async tieMember(access, decls, fn, depth) {
    const tie = await this.tieDecls(decls, fn, depth);
    if (!(await this.writtenRead(access, decls[0]))) return tie;
    const values = tie === "other" && this.memberValues.get(access.name.text);
    if (!values) return "untied";
    return (await this.mayBeGiven(access.name.text, values, fn)) ? "untied" : "other";
  }

  // Whether one of `values`, assigned to the members called `name`, may be `fn`. Asked once for each name: what is
  // assigned may lead back to the same members, and a name still being asked counts as one that may. The values start at
  // one depth, so that the answer kept for a name does not depend on who asked first.
  async mayBeGiven(name, values, fn) {
    let names = this.givenMembers.get(fn);
    if (!names) this.givenMembers.set(fn, (names = new Map()));
    if (names.has(name)) return names.get(name);
    names.set(name, true);
    for (const value of values) {
      if (this.ts.isPropertyAccessExpression(unwrap(this.ts, value)) || (await this.tieExpr(value, fn, 1)) !== "other") return true;
    }
    names.set(name, false);
    return false;
  }

  // tieDecls for `name`, where global scripts may each declare it: a page's own declaration is what runs in it, and in
  // a file with none, which of several that differ runs cannot be told.
  async tieName(name, decls, fn, depth) {
    const shared = decls.length > 0 && (await this.sharedDecls(name.text));
    if (!shared || !shared.decls.includes(decls[0])) return await this.tieDecls(decls, fn, depth);
    const own = shared.decls.filter((d) => d.getSourceFile() === name.getSourceFile());
    if (own.length > 0) return await this.tieDecls(own, fn, depth);
    const tie = await this.tieDecls(decls, fn, depth);
    return tie === "fn" && shared.differ ? "untied" : tie;
  }

  // "fn" when the declarations denote `fn` (directly, through `const X = Y`,
  // through memo/forwardRef, or loaded by dynamic/lazy), "other" when they
  // denote another declaration, "untied" when they may denote `fn` but the
  // chain cannot be followed.
  async tieDecls(decls, fn, depth) {
    if (decls.length === 0 || depth > 8) return "untied";
    let result = "other";
    for (const d of decls) {
      const tie = d === fn || this.functionOfDecl(d) === fn ? "fn" : await this.tieDecl(d, fn, depth);
      if (tie === "fn") return "fn";
      if (tie === "untied") result = "untied";
    }
    return result;
  }

  async tieDecl(decl, fn, depth) {
    const ts = this.ts;
    if (ts.isBindingElement(decl)) {
      // For a component or a hook a site that cannot be tied keeps its value unknown; tying some would drop that.
      const held = this.propFlowTarget(fn) === null && (await this.returnedMember(decl));
      // What the member holds may be a choice that cannot be told.
      return held && (await this.tieDecls(held, fn, depth + 1)) === "fn" ? "fn" : "untied";
    }
    if (ts.isParameter(decl)) return "untied"; // a component passed in as a value
    // A default import of `export default memo(X)` denotes the exported value.
    if (ts.isExportAssignment(decl)) return await this.tieExpr(decl.expression, fn, depth + 1);
    if (ts.isShorthandPropertyAssignment(decl)) return await this.tieName(decl.name, await this.declsOf(decl.name), fn, depth + 1);
    if (ts.isPropertyAssignment(decl)) return await this.tieExpr(decl.initializer, fn, depth + 1);
    // A member that a type of the program declares may hold `fn`.
    if ((decl.kind === ts.SyntaxKind.PropertySignature || decl.kind === ts.SyntaxKind.MethodSignature) && this.sourceOf(decl)) return "untied";
    if (!ts.isVariableDeclaration(decl)) return "other";
    if (!decl.initializer) return "untied"; // assigned later, to anything
    const tie = await this.tieExpr(decl.initializer, fn, depth + 1);
    // A `let` that starts out as `fn` may be reassigned before the site runs.
    return tie === "fn" && !this.isConstDeclaration(decl) ? "untied" : tie;
  }

  // The declarations of what `const { run } = useRun()` binds: of the member `run` of the object literal that the one
  // return of `useRun` gives, where no spread or second `run` may replace it; else null.
  async returnedMember(binding) {
    const ts = this.ts;
    const declaration = binding.parent.parent;
    if (!ts.isObjectBindingPattern(binding.parent) || !ts.isVariableDeclaration(declaration) || !this.isConstDeclaration(declaration)) return null;
    const call = declaration.initializer && unwrap(ts, declaration.initializer);
    const helper = call && ts.isCallExpression(call) ? await this.helperOf(call) : null;
    const returned = helper?.returns.length === 1 ? unwrap(ts, helper.returns[0]) : null;
    if (!returned || !ts.isObjectLiteralExpression(returned) || returned.properties.some((p) => ts.isSpreadAssignment(p))) return null;
    const wanted = (binding.propertyName || binding.name).getText();
    const members = returned.properties.filter((p) => p.name?.getText() === wanted);
    const [member] = members;
    if (members.length !== 1) return null;
    if (ts.isShorthandPropertyAssignment(member)) return this.declsOf(member.name);
    return ts.isPropertyAssignment(member) && ts.isIdentifier(member.initializer) ? this.declsOf(member.initializer) : null;
  }

  // An initializer ties to `fn` only through a name, a member, or a call one
  // of whose arguments ties back (or loads `fn`); any other value
  // (`styled.button\`\``, an object, a literal) is some other component.
  async tieExpr(expr, fn, depth) {
    const ts = this.ts;
    const e = unwrap(ts, expr);
    if (e === fn) return "fn";
    if (depth > 8) return "untied";
    if (ts.isIdentifier(e)) return await this.tieName(e, await this.declsOf(e), fn, depth + 1);
    if (ts.isPropertyAccessExpression(e)) return await this.tieMember(e, await this.declsOf(e.name), fn, depth + 1);
    if (!ts.isCallExpression(e)) {
      // A choice that may be `fn` is no other component.
      for (const each of valuesOf(ts, e)) if (each !== e && (await this.tieExpr(each, fn, depth + 1)) !== "other") return "untied";
      return "other";
    }
    const callee = this.calleeName(e.expression);
    if (callee?.text === "useCallback" && e.arguments[0] && unwrap(ts, e.arguments[0]) === fn && this.propFlowTarget(fn) === null) return "fn";
    const passesProps = !!callee && COMPONENT_WRAPPERS.has(callee.text);
    for (const arg of e.arguments) {
      const tie = await this.tieArgument(arg, fn, depth, passesProps);
      if (tie !== "other") return tie;
    }
    return "other";
  }

  async tieArgument(arg, fn, depth, passesProps) {
    const loaded = await this.lazyLoadTarget(arg);
    if (loaded) {
      // A loader renders the export it loads with the props it is given.
      if (loaded.member === null && loaded.moduleFile !== null) return "untied";
      return await this.tieDecls(loaded.decls, fn, depth + 1) === "fn" ? "fn" : "other";
    }
    // Another wrapper may change the props on the way to `fn`.
    if (await this.tieExpr(arg, fn, depth + 1) !== "fn") return "other";
    return passesProps ? "fn" : "untied";
  }
}

// Whether a function that `scopes` maps stands around `node`.
function isInside(node, scopes) {
  for (let p = node.parent; p; p = p.parent) if (scopes.has(p)) return true;
  return false;
}

// Whether `node` holds members by name, so that two of them may each declare one of the same name.
function ownsMembers(ts, node) {
  return ts.isClassLike(node) || ts.isInterfaceDeclaration(node) || ts.isTypeLiteralNode(node) || ts.isObjectLiteralExpression(node) ||
    ts.isEnumDeclaration(node) || ts.isModuleDeclaration(node) || ts.isSourceFile(node);
}

// The calls written in the function `fn`.
function callsInside(ts, fn) {
  const calls = [];
  walkNodes(ts, fn, (node) => {
    if (ts.isCallExpression(node)) calls.push(node);
    return true;
  });
  return calls;
}

function pathAdded(path) {
  return { adds: path !== "", path };
}

// The paths of the ways that put each of `prefixes` (null: one that cannot be read) on a URL before what takes it puts
// `under` before that. A call that comes back to itself (`under` is OPEN) adds no way unless it adds to the URL.
function pathsThrough(under, prefixes) {
  const ways = [];
  for (const prefix of prefixes) {
    if (prefix === null) ways.push(PATH_NOT_KNOWN);
    else if (under !== OPEN) ways.push({ adds: prefix !== "" || under.adds, path: under.path === null ? null : under.path + prefix, differ: under.differ });
    else if (prefix !== "") ways.push({ adds: true, path: null });
  }
  return ways;
}

// One answer for every way a URL is sent: the path where they all put the same one, and whether two are known to put
// different ones, here or further on. Null where there is no way.
function everyWay(ways) {
  if (ways.length === 0) return null;
  const [{ path }] = ways;
  const differ = ways.some((way) => way.differ) || new Set(ways.map((way) => way.path).filter((each) => each !== null)).size > 1;
  return { adds: ways.every((way) => way.adds), path: !differ && ways.every((way) => way.path === path) ? path : null, differ };
}

// Client entries by name, then module, then whatever else they say.
function byEntry(a, b) {
  const [x, y] = [a, b].map((spec) => [spec.label, spec.module ?? "", JSON.stringify(spec)]);
  const at = x.findIndex((part, i) => part !== y[i]);
  return at < 0 ? 0 : x[at] < y[at] ? -1 : 1;
}

// The held values of the branches of one choice: IS_FETCH where each is, MAY_FETCH where one is.
function eitherFetch(held) {
  const read = held.filter((each) => each !== undefined);
  if (read.length === 0) return undefined;
  if (read.every((each) => each === IS_FETCH)) return IS_FETCH;
  return read.some(Boolean) ? MAY_FETCH : null;
}

// The arguments `f.apply(thisArg, [a, b])` gives `f`; null where they are not written out.
function appliedArguments(ts, call) {
  const list = call.arguments[1] && unwrap(ts, call.arguments[1]);
  if (!list) return [];
  if (!ts.isArrayLiteralExpression(list) || list.elements.some((e) => ts.isSpreadElement(e) || ts.isOmittedExpression(e))) return null;
  return [...list.elements];
}

// The own name of a function or class expression; null for anything else.
function inlineName(ts, n) {
  return (ts.isFunctionExpression(n) || ts.isClassExpression(n)) && n.name ? n.name.text : null;
}

// Source text quoted as Markdown code; a template literal is quoted already.
function codeSpan(text) {
  return text.startsWith("`") ? text : `\`${text}\``;
}

// A JavaScript file's JSDoc is reparsed into modifier nodes (`@private`, `@readonly`) that nothing checks or erases.
function isJavaScriptFile(node) {
  return /\.[cm]?jsx?$/i.test(node.getSourceFile().fileName);
}

// A primitive keyword or literal type: values of it are never called.
function isUncallableType(ts, type) {
  const K = ts.SyntaxKind;
  return Boolean(type) && [K.NumberKeyword, K.StringKeyword, K.BooleanKeyword, K.BigIntKeyword, K.SymbolKeyword, K.NullKeyword, K.UndefinedKeyword, K.VoidKeyword, K.LiteralType, K.TemplateLiteralType].includes(type.kind);
}

function isModuleExports(ts, node) {
  const key = ts.isPropertyAccessExpression(node) ? node.name : ts.isElementAccessExpression(node) ? unwrap(ts, node.argumentExpression) : null;
  return key?.text === "exports" && ts.isIdentifier(node.expression) && node.expression.text === "module";
}

function hasModifier(ts, node, kind) {
  return (node.modifiers || []).some((m) => m.kind === kind && (m.flags & ts.NodeFlags.Reparsed) === 0);
}

function isParameterProperty(ts, param) {
  const kinds = ts.SyntaxKind;
  return [kinds.ReadonlyKeyword, kinds.PublicKeyword, kinds.PrivateKeyword, kinds.ProtectedKeyword].some((k) => hasModifier(ts, param, k));
}

function containsThis(ts, root) {
  let hit = false;
  walkNodes(ts, root, (n) => {
    if (n.kind === ts.SyntaxKind.ThisKeyword) hit = true;
    return !hit;
  });
  return hit;
}

function makeVariant(parts, origin) {
  return { parts, origins: new Set([origin]), via: [], confidence: "exact" };
}

function joinVariants(a, b) {
  return {
    parts: [...a.parts, ...b.parts],
    origins: new Set([...a.origins, ...b.origins]),
    via: [...a.via, ...b.via.filter((x) => !a.via.includes(x))],
    confidence: a.confidence === "possible" || b.confidence === "possible" ? "possible" : "exact",
    ...((a.tests || b.tests) && { tests: [...(a.tests || []), ...(b.tests || [])] }),
  };
}

function withOrigin(v, origin) {
  return { ...v, origins: new Set([...v.origins, origin]) };
}

function withVia(v, name) {
  return v.via.includes(name) ? v : { ...v, via: [name, ...v.via] };
}

function withConfidence(v, confidence) {
  return { ...v, confidence };
}

// Tells apart values that read alike: a hole by what it stands for, behind a mark no URL holds.
function valueKey(part) {
  if (part.hole === undefined) return part.text;
  // Where it is read says which of the writes on a parameter it has seen.
  return `\0${part.param ? `${part.param.getSourceFile().fileName}:${part.param.pos}.${part.propPath}@${part.read?.pos}` : part.expr}`;
}

function slotKey(param, propPath) {
  return `${param.pos}.${propPath.join(".")}`;
}

// { value } where `expr` is a primitive written out; else null.
function literalOf(ts, expr) {
  const K = ts.SyntaxKind;
  const e = unwrap(ts, expr);
  if (ts.isStringLiteralLike(e)) return { value: e.text };
  if (ts.isNumericLiteral(e)) return { value: Number(e.text) };
  if (e.kind === K.TrueKeyword || e.kind === K.FalseKeyword) return { value: e.kind === K.TrueKeyword };
  if (e.kind === K.NullKeyword) return { value: null };
  return isUndefinedValue(ts, e) ? { value: undefined } : null;
}

function compress(parts) {
  const out = [];
  for (const p of parts) {
    if (p.text !== undefined) {
      if (p.text === "") continue;
      const last = out[out.length - 1];
      if (last && last.text !== undefined) out[out.length - 1] = { text: last.text + p.text };
      else out.push({ text: p.text });
    } else out.push(p);
  }
  return out;
}

function isAbsoluteUrl(parts) {
  return parts.length > 0 && parts[0].text !== undefined && ABSOLUTE_URL_RE.test(parts[0].text);
}

// What an axios-style instance requests: `baseURL` joined to a relative URL
// with exactly one slash between. An absolute URL is left as it is.
function withBasePath(v, basePath) {
  const first = v.parts[0];
  if (first === undefined || first.text === undefined || isAbsoluteUrl(v.parts)) return v;
  const text = first.text.startsWith("/") ? first.text : `/${first.text}`;
  return { ...v, parts: [{ text: basePath + text }, ...v.parts.slice(1)] };
}

// Whether the text of compressed parts starts with `prefix`; null where a hole leaves it open.
function startsWithText(parts, prefix) {
  const head = parts[0]?.text ?? "";
  if (head.startsWith(prefix)) return true;
  return parts.every((p) => p.text !== undefined) || !prefix.startsWith(head) ? false : null;
}

// startsWithText for `startsWith`, `endsWith` and `includes`.
function textHas(parts, method, literal) {
  if (method === "startsWith") return startsWithText(parts, literal);
  const written = parts.every((p) => p.text !== undefined);
  if (method === "includes") {
    if (parts.some((p) => p.text?.includes(literal))) return true;
    // A value the URL takes as a path segment holds no query mark.
    return written || literal === "?" ? false : null;
  }
  const tail = parts.at(-1)?.text ?? "";
  if (tail.endsWith(literal)) return true;
  return written || !literal.endsWith(tail) ? false : null;
}

// The text a variant starts with, "" where it starts with a value.
function leadingText(v) {
  return compress(v.parts)[0]?.text ?? "";
}

// The first of the choices objectChoices gives that read the same thing in the same environment.
function distinctChoices(choices) {
  const met = new Map(); // what a choice reads -> the environments it is read in
  return choices.filter((choice) => {
    const read = choice?.expr || choice?.write || null;
    const envs = met.get(read) || new Set();
    if (envs.has(choice?.env)) return false;
    met.set(read, envs.add(choice?.env));
    return true;
  });
}

function distinct(variants) {
  const found = new Map(variants.map((v) => [JSON.stringify(compress(v.parts).map((p) => p.text ?? [p.expr])), v]));
  return [...found.values()];
}

function isWithin(node, outer) {
  return node.getSourceFile() === outer.getSourceFile() && node.pos >= outer.pos && node.end <= outer.end;
}

// For whether a client requests its own URL (ctx.ownUrl), what follows the start of a query says nothing: variants
// that differ only there are one, so that a query's choices leave no other URL out of max_url_variants.
function cutAtQuery(variant) {
  const parts = compress(variant.parts);
  const query = parts.findIndex(addsNoPath);
  return query < 0 ? variant : { ...variant, parts: parts.slice(0, query + 1) };
}

// Past the start of a query nothing more is read, so that its choices cannot make a reading truncated.
function allQueried(variants) {
  return variants.length > 0 && variants.every((v) => compress(v.parts).some(addsNoPath));
}

function kindOf(variant) {
  const kind = (part) => {
    if (part.text !== undefined) return addsNoPath(part) ? part.text[0] : part.text;
    return part.param ? [part.param.getSourceFile().fileName, part.param.pos, part.propPath] : null;
  };
  return JSON.stringify(compress(variant.parts).map(kind));
}

// Whether a part of a URL that stands after another one only adds a query or a fragment to it.
function addsNoPath(part) {
  return /^[?#&]/.test(part?.text ?? "");
}

function startsWithPath(parts) {
  return parts.length > 0 && parts[0].text !== undefined && parts[0].text.startsWith("/");
}

// Hole kinds: after a literal `?` a hole is query; a last hole that fills
// a whole segment is a param, one glued to earlier text is unknown.
function classifyHoles(parts) {
  let inQuery = false;
  return parts.map((p, i) => {
    if (p.text !== undefined) {
      if (p.text.includes("?")) inQuery = true;
      return p;
    }
    let kind = "param";
    if (inQuery) kind = "query";
    else if (i === parts.length - 1) {
      const prev = parts[i - 1];
      kind = prev && prev.text !== undefined && prev.text.endsWith("/") ? "param" : "unknown";
    }
    return { ...p, hole: kind };
  });
}

// A WebSocket URL keeps the path from the marker on; a base URL before it is dropped.
function cutAtMarker(v, marker) {
  const idx = v.parts.findIndex((p) => p.text !== undefined && p.text.includes(marker));
  if (idx === -1) return null;
  const first = v.parts[idx].text;
  const parts = [{ text: first.slice(first.indexOf(marker)) }, ...v.parts.slice(idx + 1)];
  return { ...v, parts: classifyHoles(parts.map((p) => (p.text !== undefined ? p : { hole: "param", expr: p.expr }))) };
}

function variantJson(v) {
  const origin = ORIGIN_RANK.find((o) => v.origins.has(o)) || "literal";
  return {
    parts: v.parts.map((p) => (p.text !== undefined ? { text: wellFormed(p.text) } : { hole: p.hole, expr: p.expr })),
    confidence: v.confidence,
    origin,
    via: v.via,
  };
}

// The name a module goes by in an import path or a file name: `./lib/api.js` and `./lib/api/index.js` are both `api`.
function moduleBase(path) {
  const parts = path.replace(/\.[cm]?[jt]sx?$/, "").split("/").filter((p) => p !== "" && p !== "." && p !== "..");
  if (parts[parts.length - 1] === "index") parts.pop();
  return parts[parts.length - 1] || "";
}

function isRelative(specifier) {
  return /^\.\.?(\/|$)/.test(specifier);
}

// What a specifier resolves against: the importing file's directory.
function specifierKey(sf, specifier) {
  return `${sf.fileName.replace(/[^/]*$/, "")}\0${specifier}`;
}

const assignedValues = new WeakMap(); // each link of `a = b = v` -> v

// The value `a = b = v` stores. Every link asks, so each keeps the answer.
function assignedValue(ts, expr) {
  const links = [];
  let e = unwrap(ts, expr);
  while (!assignedValues.has(e) && ts.isBinaryExpression(e) && e.operatorToken.kind === ts.SyntaxKind.EqualsToken) {
    links.push(e);
    e = unwrap(ts, e.right);
  }
  const value = assignedValues.get(e) ?? e;
  for (const link of links) assignedValues.set(link, value);
  return value;
}

function isUndefinedValue(ts, expr) {
  return expr.kind === ts.SyntaxKind.VoidExpression || (ts.isIdentifier(expr) && expr.text === "undefined");
}

// Whether the value of `expr` cannot be `undefined`, by how it is written.
function isNeverUndefined(ts, expr) {
  const e = unwrap(ts, expr);
  if (ts.isStringLiteralLike(e) || ts.isTemplateExpression(e)) return true;
  if (ts.isConditionalExpression(e)) return isNeverUndefined(ts, e.whenTrue) && isNeverUndefined(ts, e.whenFalse);
  return ts.isBinaryExpression(e) && e.operatorToken.kind === ts.SyntaxKind.PlusToken;
}

// Whether the assignment `a`, through any parentheses and binary expressions around it, is a whole statement of its file
// or what one declares (`let api = exports.api = void 0`, as Babel writes a namespace). An operand of `&&`, `||` or `??`,
// which takes an assignment only in parentheses, is a branch.
function isTopLevel(ts, a) {
  const K = ts.SyntaxKind;
  const branches = [K.AmpersandAmpersandToken, K.BarBarToken, K.QuestionQuestionToken];
  let node = a;
  while (ts.isBinaryExpression(node.parent) || ts.isParenthesizedExpression(node.parent)) {
    if (ts.isParenthesizedExpression(node) && ts.isBinaryExpression(node.parent) && branches.includes(node.parent.operatorToken.kind)) return false;
    node = node.parent;
  }
  const statement = ts.isVariableDeclaration(node.parent) ? node.parent.parent.parent : node.parent;
  return (ts.isExpressionStatement(statement) || ts.isVariableStatement(statement)) && ts.isSourceFile(statement.parent);
}

function isFunctionValue(ts, node) {
  return ts.isMethodDeclaration(node) || ts.isArrowFunction(node) || ts.isFunctionExpression(node);
}

// Whether two written keys may name one member: a key that cannot be read is null and may name any.
function sameMember(a, b) {
  return a === null || b === null || a === b;
}

// Whether a member of an instance of this name makes a request.
function isRequestMember(name) {
  return INSTANCE_VERBS.has(name) || name === INSTANCE_REQUEST;
}

// Whether an identifier is assigned: `x = v`, `x += v`, `x++`, `[x] = v`, `({ x } = v)`, `for (x of v)`.
function isWriteTarget(ts, id) {
  let node = id;
  let parent = node.parent;
  while (
    parent &&
    (ts.isArrayLiteralExpression(parent) || ts.isObjectLiteralExpression(parent) || ts.isSpreadElement(parent) || ts.isSpreadAssignment(parent) || ts.isShorthandPropertyAssignment(parent) || ts.isParenthesizedExpression(parent) || (ts.isPropertyAssignment(parent) && parent.initializer === node))
  ) {
    node = parent;
    parent = node.parent;
  }
  if (!parent) return false;
  const K = ts.SyntaxKind;
  if (ts.isBinaryExpression(parent)) return parent.left === node && parent.operatorToken.kind >= K.FirstAssignment && parent.operatorToken.kind <= K.LastAssignment;
  if (ts.isPrefixUnaryExpression(parent) || ts.isPostfixUnaryExpression(parent)) return parent.operator === K.PlusPlusToken || parent.operator === K.MinusMinusToken;
  return (ts.isForOfStatement(parent) || ts.isForInStatement(parent)) && parent.initializer === node;
}

// The names a file binds a module or what one exports to: by an import, or a top-level `require()` or `await import()`.
function moduleNames(ts, sf) {
  const names = new Set();
  for (const statement of sf.statements) {
    if (ts.isImportEqualsDeclaration(statement)) names.add(statement.name.text);
    else if (ts.isImportDeclaration(statement) && statement.importClause) {
      const { name, namedBindings } = statement.importClause;
      if (name) names.add(name.text);
      if (namedBindings) for (const each of ts.isNamespaceImport(namedBindings) ? [namedBindings] : namedBindings.elements) names.add(each.name.text);
    } else if (ts.isVariableStatement(statement)) {
      for (const { name, initializer } of statement.declarationList.declarations) {
        if (initializer && ts.isIdentifier(name) && /^(await\s+import|require)\s*\(/.test(initializer.getText(sf))) names.add(name.text);
      }
    }
  }
  return names;
}

// Whether a site of siteIndex calls a plain function: `get()`, or `http.get()` under such a name, but no `cache.get()`.
function callsByName(ts, { kind, node, target }, modules) {
  if (kind !== "call") return false;
  const callee = unwrap(ts, node.expression);
  if (callee === target) return true;
  let object = callee;
  while (ts.isPropertyAccessExpression(object) || ts.isElementAccessExpression(object)) object = unwrap(ts, object.expression);
  return object !== callee && modules.has(object.text);
}

// The node and its nearest ancestor that is not a transparent wrapper.
function parentThroughTransparent(ts, node) {
  let c = node;
  let p = node.parent;
  while (isTransparent(ts, p)) {
    c = p;
    p = p.parent;
  }
  return p ? { node: c, parent: p } : null;
}

// RoutesAnalyzer: for tests/rename_kinds_check.cjs.
module.exports = { run, RoutesAnalyzer };
