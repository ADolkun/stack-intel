"use strict";
// `nav` mode: where one name is used, over every tsconfig project (protocol 1).
//
// The request names a definition (a line the symbol index found, a member of
// one, or a line that uses it) and the files that spell the name. The response
// says, for every identifier spelled like it in those files, whose it is:
//
//   proven       the checker attributes the site to the definition and to no other
//   several      to the definition and to another (a union receiver, an intersection)
//   unconfirmed  the references list holds it and the checker's own answer there
//                does not name the definition, or two projects disagree about it
//   none         the checker names no symbol there
//   other        another definition (`owner`)
//   override     another definition of a member, which the references list ties
//                to this one (a subclass's, an implementing class's), or which no
//                references list covers
//   standin      another definition, in a file that replaces the definition's
//                module with a mock
//   error        the checker answered the file's batch with an error
//   skipped      past `max_sites`
//
// Two answers of the compiler are kept apart on purpose. The references list
// (`getReferencedSymbolsForNode`) is the set a rename would touch: it holds
// overrides and implementations too, so by itself it proves nothing. The
// symbol at a site (`getSymbolAtLocation`, one request per file) names one
// symbol, and its declarations are compared with the definition's as the
// checker merged them: overloads, merged interfaces and a namespace merged
// with a function are one symbol, never matched by name.

const path = require("path");
const { ProtocolError, callerName, lineColumn, lineStarts, wellFormed } = require("./common.cjs");
const { openProjects, requestFailure } = require("./tsapi.cjs");

const NAV_SCHEMA = 1;
const WINDOW = 32;
const TICK_EVERY = 256;
const HEADER_MAX = 200;
const FLAG_ATTRIBUTE = 1;
const FLAG_IMPORT = 2;
const FLAG_CALL = 4;
const FLAG_LISTED = 8;
const MOCKERS = new Set(["vi", "jest"]);
const MOCK_CALLS = new Set(["mock", "doMock", "unstable_mockModule"]);

// Past the request's deadline. The message says what was left.
class Stopped extends Error {}

class Clock {
  constructor(deadlineMs) {
    this.stopAt = deadlineMs === null ? null : Date.now() + deadlineMs;
    this.ticks = 0;
    this.doing = "starting";
  }

  check() {
    if (this.stopAt !== null && Date.now() >= this.stopAt) throw new Stopped(this.doing);
  }

  tick() {
    this.ticks += 1;
    if (this.ticks % TICK_EVERY === 0) this.check();
  }
}

// Unicode spaces and line ends, which may stand beside an identifier as an ASCII space may.
function isSpaceCode(c) {
  return (
    c === 0xa0 || c === 0x1680 || (c >= 0x2000 && c <= 0x200a) || c === 0x2028 || c === 0x2029 || c === 0x202f ||
    c === 0x205f || c === 0x3000 || c === 0xfeff
  );
}

// Every other character outside ASCII counts as part of a word: the same on every runtime, whatever
// Unicode tables it has, and the same as `nav_ts.py`, which counts the words again.
function isWordCode(c) {
  return (
    (c >= 48 && c <= 57) || (c >= 65 && c <= 90) || (c >= 97 && c <= 122) || c === 95 || c === 36 ||
    (c >= 128 && !isSpaceCode(c))
  );
}

const ESCAPE = "\\\\u[0-9a-fA-F]{4}|\\\\u\\{[0-9a-fA-F]{1,6}\\}";
const ESCAPE_AHEAD = new RegExp(ESCAPE, "y");
const BRACED_ESCAPE_BEHIND = /\\u\{[0-9a-fA-F]{1,6}\}$/;
const SPACES = "\\u00a0\\u1680\\u2000-\\u200a\\u2028\\u2029\\u202f\\u205f\\u3000\\ufeff";
const ESCAPED_TOKEN = new RegExp(`(?:[A-Za-z0-9_$]|[^\\x00-\\x7f${SPACES}]|${ESCAPE})+`, "g");

function unescaped(token) {
  return token.replace(new RegExp(ESCAPE, "g"), (escape) => {
    const code = parseInt(escape.replace(/[\\u{}]/g, ""), 16);
    return code <= 0x10ffff ? String.fromCodePoint(code) : escape;
  });
}

// Where `name` stands as a whole word in `text[from:to]`, written plainly or with `\u` escapes,
// which an identifier may be and a string may hold. An escape is part of the word it touches.
function wordStarts(text, name, from, to) {
  const found = [];
  for (let at = text.indexOf(name, from); at !== -1 && at + name.length <= to; at = text.indexOf(name, at + 1)) {
    const before = at > 0 ? text.charCodeAt(at - 1) : 32;
    const after = at + name.length < text.length ? text.charCodeAt(at + name.length) : 32;
    if (isWordCode(before) || isWordCode(after)) continue;
    if (after === 92) {
      ESCAPE_AHEAD.lastIndex = at + name.length;
      if (ESCAPE_AHEAD.test(text)) continue;
    }
    if (before === 125 && BRACED_ESCAPE_BEHIND.test(text.slice(Math.max(at - 10, 0), at))) continue;
    found.push(at);
  }
  const escape = text.indexOf("\\u", from);
  if (escape === -1 || escape >= to) return found;
  ESCAPED_TOKEN.lastIndex = from;
  for (let match = ESCAPED_TOKEN.exec(text); match !== null && match.index < to; match = ESCAPED_TOKEN.exec(text)) {
    const token = match[0];
    if (match.index + token.length <= to && token.includes("\\u") && unescaped(token) === name) found.push(match.index);
  }
  return found.sort((a, b) => a - b);
}

function kinds(ts, names) {
  return new Set(names.map((name) => ts.SyntaxKind[name]).filter((kind) => kind !== undefined));
}

function tables(ts) {
  return {
    names: kinds(ts, ["Identifier", "PrivateIdentifier"]),
    // Tokens whose text is data: a word in one is a mention, never an identifier.
    strings: kinds(ts, [
      "StringLiteral",
      "NoSubstitutionTemplateLiteral",
      "TemplateHead",
      "TemplateMiddle",
      "TemplateTail",
      "JsxText",
      "RegularExpressionLiteral",
    ]),
    quoted: kinds(ts, ["StringLiteral", "NoSubstitutionTemplateLiteral"]),
    declarations: kinds(ts, [
      "FunctionDeclaration",
      "FunctionExpression",
      "ClassDeclaration",
      "ClassExpression",
      "InterfaceDeclaration",
      "TypeAliasDeclaration",
      "EnumDeclaration",
      "EnumMember",
      "ModuleDeclaration",
      "VariableDeclaration",
      "BindingElement",
      "Parameter",
      "MethodDeclaration",
      "MethodSignature",
      "PropertyDeclaration",
      "PropertySignature",
      "PropertyAssignment",
      "ShorthandPropertyAssignment",
      "GetAccessor",
      "SetAccessor",
      "TypeParameter",
    ]),
    members: kinds(ts, [
      "MethodDeclaration",
      "MethodSignature",
      "PropertyDeclaration",
      "PropertySignature",
      "PropertyAssignment",
      "ShorthandPropertyAssignment",
      "GetAccessor",
      "SetAccessor",
      "EnumMember",
    ]),
    literalMembers: kinds(ts, [
      "PropertyAssignment",
      "ShorthandPropertyAssignment",
      "MethodDeclaration",
      "GetAccessor",
      "SetAccessor",
      "JsxAttribute",
    ]),
    containers: kinds(ts, [
      "ClassDeclaration",
      "ClassExpression",
      "InterfaceDeclaration",
      "EnumDeclaration",
      "ModuleDeclaration",
      "TypeAliasDeclaration",
    ]),
    imports: kinds(ts, ["ImportDeclaration", "ImportEqualsDeclaration", "ExportDeclaration"]),
    kindNames: new Map(
      [
        ["FunctionDeclaration", "function"],
        ["FunctionExpression", "function"],
        ["ClassDeclaration", "class"],
        ["ClassExpression", "class"],
        ["InterfaceDeclaration", "interface"],
        ["TypeAliasDeclaration", "type_alias"],
        ["EnumDeclaration", "enum"],
        ["EnumMember", "enum_member"],
        ["ModuleDeclaration", "namespace"],
        ["VariableDeclaration", "variable"],
        ["BindingElement", "variable"],
        ["Parameter", "parameter"],
        ["MethodDeclaration", "method"],
        ["MethodSignature", "method"],
        ["GetAccessor", "method"],
        ["SetAccessor", "method"],
        ["PropertyDeclaration", "property"],
        ["PropertySignature", "property"],
        ["PropertyAssignment", "property"],
        ["ShorthandPropertyAssignment", "property"],
        ["TypeParameter", "type_parameter"],
      ].map(([name, label]) => [ts.SyntaxKind[name], label]),
    ),
  };
}

// ── Request ──────────────────────────────────────────────────────────────

function text(request, key, { optional = false } = {}) {
  const value = request[key];
  if (optional && (value === undefined || value === null)) return null;
  if (typeof value !== "string" || value === "") {
    throw new ProtocolError(`${key} must be a non-empty string, got ${JSON.stringify(value)}`);
  }
  return value;
}

function places(request, key, extra = []) {
  const value = request[key] === undefined ? [] : request[key];
  const ok =
    Array.isArray(value) &&
    value.every(
      (item) =>
        item &&
        typeof item.file === "string" &&
        Number.isInteger(item.line) &&
        item.line > 0 &&
        extra.every((field) => typeof item[field] === "string" && item[field] !== ""),
    );
  if (!ok) throw new ProtocolError(`${key} must be an array of {file, line${extra.map((f) => `, ${f}`).join("")}}`);
  return value;
}

function readRequest(request) {
  const strings = (key) => {
    const value = request[key];
    if (!Array.isArray(value) || !value.every((item) => typeof item === "string" && item !== "")) {
      throw new ProtocolError(`${key} must be an array of non-empty strings`);
    }
    return value;
  };
  const whole = (key, fallback) => {
    const value = key in request ? request[key] : fallback;
    if (value !== null && (!Number.isInteger(value) || value < 0)) {
      throw new ProtocolError(`${key} must be a whole number, got ${JSON.stringify(value)}`);
    }
    return value;
  };
  const read = {
    frontendRoot: text(request, "frontendRoot"),
    repoRoot: text(request, "repoRoot"),
    configs: strings("configs"),
    name: text(request, "name"),
    owner: text(request, "owner", { optional: true }),
    targets: places(request, "targets"),
    owners: places(request, "owners", ["name"]),
    use: request.use === undefined || request.use === null ? null : places({ use: [request.use] }, "use")[0],
    files: strings("files"),
    callers: request.view === "callers",
    maxSites: whole("max_sites", 5000),
    deadlineMs: whole("deadline_ms", null),
  };
  const asked = [read.targets.length > 0, read.owners.length > 0, read.use !== null].filter(Boolean).length;
  if (asked !== 1) throw new ProtocolError("exactly one of targets, owners and use must name the definition");
  return read;
}

// ── Trees ────────────────────────────────────────────────────────────────

// The `param` of `@param`: a word of the comment, where a JSX element's `tagName` is a reference.
function isTagName(ts, node) {
  const parent = node.parent;
  return parent !== undefined && parent.tagName === node && (parent.flags & ts.NodeFlags.JSDoc) !== 0;
}

// A quoted name stands one character into its token.
function siteStart(t, sf, node) {
  return node.getStart(sf) + (t.quoted.has(node.kind) ? 1 : 0);
}

// The innermost node whose text holds `at`: the token there, or the node around a comment, a
// keyword or punctuation. Looking a position up reads the nodes on the way to it and no others,
// where a walk of a whole file reads every node.
function nodeAt(sf, at) {
  let node = sf;
  for (;;) {
    let inner = null;
    const within = (child) => {
      if (inner === null && child.pos <= at && at < child.end) inner = child;
    };
    if (node.jsDoc) node.jsDoc.forEach(within);
    if (inner === null) node.forEachChild(within);
    if (inner === null) return node;
    node = inner;
  }
}

// What the scan of one file found. `names` are the identifiers spelled like
// the name, by start; `others` the nodes at `wanted` starts (reference sites
// under another name); `mentions` the whole words inside string-like tokens,
// with the token when the token is exactly the quoted name; `comments` counts
// every other whole word; `mocks` are the modules the file replaces.
function scanFile(ts, t, sf, name, wanted, clock) {
  const source = sf.text;
  const found = { names: new Map(), others: new Map(), mentions: new Map(), mocks: [], comments: 0 };
  for (const at of wordStarts(source, name, 0, source.length)) {
    clock.tick();
    const node = nodeAt(sf, at);
    const kind = node.kind;
    // A JavaScript file's JSDoc types are in the tree twice, at the same place: the first is kept.
    if (t.names.has(kind) && node.text === name && node.getStart(sf) === at && node.end > at && !isTagName(ts, node)) {
      found.names.set(at, node);
    } else if (t.strings.has(kind) && node.getStart(sf) <= at) {
      const from = node.getStart(sf);
      const exact = t.quoted.has(kind) && node.text === name && node.end - from === name.length + 2 && at === from + 1;
      found.mentions.set(at, exact ? node : null);
    } else found.comments += 1;
  }
  if (wanted !== undefined) {
    for (const [end, start] of wanted) {
      const node = nodeAt(sf, start);
      if (t.names.has(node.kind) && node.text !== name && node.end === end && node.getStart(sf) === start) {
        found.others.set(start, node);
      }
    }
  }
  for (const word of MOCK_CALLS) {
    for (const at of wordStarts(source, word, 0, source.length)) {
      const call = nodeAt(sf, at).parent?.parent;
      const specifier = call && ts.isCallExpression(call) ? mockedSpecifier(ts, call) : null;
      if (specifier !== null) found.mocks.push(specifier);
    }
  }
  return found;
}

// The module a `vi.mock("x")` or `jest.mock("x")` call replaces; null for any other call.
function mockedSpecifier(ts, call) {
  const callee = call.expression;
  if (!ts.isPropertyAccessExpression(callee) || !ts.isIdentifier(callee.expression)) return null;
  if (!MOCKERS.has(callee.expression.text) || !MOCK_CALLS.has(callee.name.text)) return null;
  let first = call.arguments[0];
  // `vi.mock(import("./x"))`
  if (first && ts.isCallExpression(first) && first.expression.kind === ts.SyntaxKind.ImportKeyword) {
    first = first.arguments[0];
  }
  return first && ts.isStringLiteralLike(first) ? first.text : null;
}

// The file whose module the `vi.mock` or `jest.mock` call around a declaration replaces; null outside one.
async function mockedModule(ts, projects, at) {
  for (let up = at.node.parent; up && !ts.isSourceFile(up); up = up.parent) {
    const specifier = ts.isCallExpression(up) ? mockedSpecifier(ts, up) : null;
    if (specifier !== null) return projects.resolved(at.entry, at.sf.fileName, specifier);
  }
  return null;
}

function findName(t, sf, start, name) {
  const node = nodeAt(sf, start);
  return t.names.has(node.kind) && node.text === name && node.getStart(sf) === start ? node : null;
}

function isDeclarationName(t, node) {
  return node.parent !== undefined && node.parent.name === node && t.declarations.has(node.parent.kind);
}

// The name on `line` that a definition there declares; else the first use of it there.
function nameOnLine(ts, t, sf, name, line) {
  const starts = lineStarts(sf);
  if (line < 1 || line > starts.length) return null;
  const end = line < starts.length ? starts[line] : sf.text.length;
  const onLine = [];
  for (const at of wordStarts(sf.text, name, starts[line - 1], end)) {
    const node = nodeAt(sf, at);
    if (t.names.has(node.kind) && node.text === name && node.getStart(sf) === at && !isTagName(ts, node)) onLine.push(node);
  }
  return onLine.find((node) => isDeclarationName(t, node)) || onLine[0] || null;
}

// The class, interface, enum, namespace or object a declaration is a member of, as written.
function containerOf(ts, t, declaration) {
  for (let node = declaration.parent; node; node = node.parent) {
    if (t.containers.has(node.kind)) return node.name && typeof node.name.text === "string" ? node.name.text : null;
    if (ts.isObjectLiteralExpression(node)) return objectHolder(ts, node);
    if (ts.isFunctionLike(node) || ts.isSourceFile(node)) return null;
  }
  return null;
}

function objectHolder(ts, object) {
  let value = object;
  let holder = object.parent;
  while (
    holder &&
    (ts.isParenthesizedExpression(holder) ||
      ts.isAsExpression(holder) ||
      ts.isSatisfiesExpression(holder) ||
      ts.isNonNullExpression(holder))
  ) {
    value = holder;
    holder = holder.parent;
  }
  if (!holder) return null;
  if (ts.isVariableDeclaration(holder) && holder.initializer === value && ts.isIdentifier(holder.name)) {
    return holder.name.text;
  }
  if (ts.isPropertyAssignment(holder) && holder.initializer === value && typeof holder.name.text === "string") {
    return holder.name.text;
  }
  return null;
}

// The name written before a member: `accounts` in `accounts.list` and in `accounts: { list() {} }`.
function qualifierOf(ts, t, node) {
  const parent = node.parent;
  if (ts.isPropertyAccessExpression(parent) && parent.name === node) {
    const receiver = parent.expression;
    if (ts.isIdentifier(receiver)) return receiver.text;
    return ts.isPropertyAccessExpression(receiver) ? receiver.name.text : null;
  }
  if (t.literalMembers.has(parent.kind) && parent.name === node && ts.isObjectLiteralExpression(parent.parent)) {
    return objectHolder(ts, parent.parent);
  }
  return null;
}

function headerOf(sf, declaration) {
  const from = declaration.getStart(sf);
  const first = sf.text.slice(from, Math.min(declaration.end, from + HEADER_MAX * 2)).split(/\r\n|\r|\n/, 1)[0];
  const tidy = first.replace(/\s+/g, " ").trim().replace(/\s*\{$/, "");
  return wellFormed(tidy.length > HEADER_MAX ? `${Array.from(tidy).slice(0, HEADER_MAX).join("")}…` : tidy);
}

// Whether the name is what a call, a `new`, a JSX element or a tagged template invokes.
function isCallee(ts, node) {
  let expression = node;
  let parent = node.parent;
  if (ts.isPropertyAccessExpression(parent) && parent.name === node) [expression, parent] = [parent, parent.parent];
  else if (ts.isElementAccessExpression(parent) && parent.argumentExpression === node) {
    [expression, parent] = [parent, parent.parent];
  }
  while (
    parent &&
    (ts.isParenthesizedExpression(parent) || ts.isNonNullExpression(parent) || ts.isAsExpression(parent)) &&
    parent.expression === expression
  ) {
    [expression, parent] = [parent, parent.parent];
  }
  if (!parent) return false;
  if (ts.isCallExpression(parent) || ts.isNewExpression(parent)) return parent.expression === expression;
  if (ts.isTaggedTemplateExpression(parent)) return parent.tag === expression;
  if (ts.isJsxOpeningElement(parent) || ts.isJsxSelfClosingElement(parent)) return parent.tagName === expression;
  return false;
}

// The declaration a call belongs to: the nearest function with a name of its
// own or a name it is stored under, a method with its class, else the module.
function enclosing(ts, t, sf, node) {
  for (let up = node.parent; up; up = up.parent) {
    if (ts.isSourceFile(up)) break;
    if (!ts.isFunctionLike(up) && !ts.isClassStaticBlockDeclaration(up)) continue;
    let name;
    if (ts.isConstructorDeclaration(up)) name = "constructor";
    else if (ts.isFunctionLike(up)) name = callerName(ts, up);
    if (name === undefined) continue;
    const owner = ts.isClassLike(up.parent) && up.parent.name ? `${up.parent.name.text}.` : "";
    return { name: wellFormed(`${owner}${name}`), line: lineColumn(sf, up.getStart(sf))[0] };
  }
  return { name: "<module>", line: 1 };
}

// ── Projects ─────────────────────────────────────────────────────────────

class Projects {
  constructor(api, opened, repoRoot) {
    this.api = api;
    this.canonical = (file) => api.getCanonicalFileName(path.resolve(file));
    this.repoPrefix = this.canonical(repoRoot) + path.sep;
    this.list = opened
      .map((entry) => ({
        project: entry.project,
        config: entry.config,
        // canonical path -> the name the program knows the file by
        held: new Map(entry.names.map((name) => [this.canonical(name), name])),
        symbols: 0,
      }))
      .sort((a, b) => b.held.size - a.held.size || (a.config < b.config ? -1 : 1));
    this.trees = new Map();
    this.resolvers = new Map();
  }

  // The canonical path `specifier` names for a file of `entry`'s project; null when it names none.
  async resolved(entry, fromFile, specifier) {
    let resolver = this.resolvers.get(entry);
    if (resolver === undefined) {
      const options = entry.project.program.getCompilerOptions();
      resolver = await this.api.createModuleResolver(options);
      this.resolvers.set(entry, resolver);
    }
    try {
      const found = (await resolver.resolveModuleName(specifier, path.dirname(fromFile))).resolvedModule;
      return found ? this.canonical(found.resolvedFileName) : null;
    } catch (err) {
      const failure = requestFailure(this.api, err);
      if (failure !== err) throw failure;
      return null;
    }
  }

  holding(key) {
    return this.list.filter((entry) => entry.held.has(key));
  }

  inRepository(key) {
    return key.startsWith(this.repoPrefix) && !key.split(/[\\/]/).includes("node_modules");
  }

  async tree(entry, key) {
    const id = `${this.list.indexOf(entry)}\0${key}`;
    if (!this.trees.has(id)) this.trees.set(id, await entry.project.program.getSourceFile(entry.held.get(key)));
    return this.trees.get(id);
  }
}

function declarationKeys(symbol) {
  return symbol.declarations.map((handle) => `${handle.path}#${handle.index}`);
}

// ── The definition ───────────────────────────────────────────────────────

function describe(ts, t, projects, sf, nameNode) {
  const declaration = nameNode.parent;
  const start = nameNode.getStart(sf);
  const [line, column] = lineColumn(sf, start);
  return {
    file: sf.fileName,
    key: projects.canonical(sf.fileName),
    start,
    line,
    column,
    kind: t.kindNames.get(declaration.kind) || "name",
    container: containerOf(ts, t, declaration),
    header: headerOf(sf, declaration),
    member: t.members.has(declaration.kind),
  };
}

// The declarations of `symbol` in the repository, each as `describe` gives it.
async function declarationsOf(ts, t, projects, entry, symbol, name) {
  const out = [];
  for (const handle of symbol.declarations) {
    if (!projects.inRepository(handle.path)) continue;
    const declaration = await handle.resolve(entry.project);
    if (!declaration) continue;
    const nameNode = declaration.name;
    if (!nameNode || !t.names.has(nameNode.kind)) continue;
    const described = describe(ts, t, projects, declaration.getSourceFile(), nameNode);
    described.spelled = nameNode.text === name;
    out.push(described);
  }
  return out.sort((a, b) => (a.key === b.key ? a.start - b.start : a.key < b.key ? -1 : 1));
}

async function unaliased(ts, checker, symbol) {
  if (!symbol || (symbol.flags & ts.SymbolFlags.Alias) === 0) return symbol;
  const target = await checker.getAliasedSymbol(symbol);
  // An import that resolves to nothing aliases the checker's unknown symbol.
  return target && target.declarations.length > 0 ? target : undefined;
}

function sameKeys(a, b) {
  return a.length === b.length && a.every((key) => b.includes(key));
}

// The symbol declared or used at `line` of `place.file`, in the widest project that holds the file.
async function symbolOnLine(ts, t, projects, place, name) {
  const key = projects.canonical(place.file);
  const entry = projects.holding(key)[0];
  if (entry === undefined) return { missing: "project", key };
  const sf = await projects.tree(entry, key);
  if (!sf) return { missing: "project", key };
  const node = nameOnLine(ts, t, sf, name, place.line);
  if (node === null) return { missing: "name", key };
  const checker = entry.project.checker;
  const symbol = await unaliased(ts, checker, await checker.getSymbolAtLocation(node));
  return { entry, sf, node, symbol, key };
}

// The members named `name` of the symbol an owner line declares: of the class
// or interface, of what it exports, and of its type and declared type (an
// object, a type alias, an inherited member).
async function membersOf(ts, checker, owner, name) {
  const found = [];
  const add = (symbol) => {
    if (symbol && symbol.declarations.length > 0 && !found.some((seen) => sameKeys(declarationKeys(seen), declarationKeys(symbol)))) {
      found.push(symbol);
    }
  };
  for (const table of [await owner.getMembers(), await owner.getExports()]) add(table.get(name));
  for (const read of ["getDeclaredTypeOfSymbol", "getTypeOfSymbol"]) {
    let type;
    try {
      type = await checker[read](owner);
    } catch {
      continue;
    }
    if (type) add(await checker.getPropertyOfType(type, name));
  }
  return found;
}

// `{ status: "ok", symbol sites }`, or the answer that ends the request.
async function findDefinition(ts, t, projects, request) {
  const name = request.name;
  const rel = (file) => path.relative(request.repoRoot, file).split(path.sep).join("/");
  const noProject = (file) => ({
    status: "failed",
    cause: "no_project",
    detail: `no tsconfig project includes ${rel(file)}`,
  });
  if (request.use !== null) {
    const at = await symbolOnLine(ts, t, projects, request.use, name);
    const where = `${rel(request.use.file)}:${request.use.line}`;
    if (at.missing === "project") return noProject(request.use.file);
    if (at.missing === "name") return { status: "not_found", detail: `\`${name}\` is not written on ${where}` };
    if (!at.symbol) return { status: "not_found", detail: `the checker names no definition for \`${name}\` on ${where}` };
    const declared = await declarationsOf(ts, t, projects, at.entry, at.symbol, name);
    if (declared.length === 0) {
      return { status: "not_found", detail: `\`${name}\` on ${where} is defined outside the repository` };
    }
    // A union receiver gives a symbol made of several; each declaration's own symbol tells.
    const first = await declared0Symbol(ts, at.entry, declared[0], name, t, projects);
    if (first === null || !sameKeys(declarationKeys(first), declarationKeys(at.symbol))) {
      return {
        status: "not_found",
        detail: `\`${name}\` on ${where} may be one of ${at.symbol.declarations.length} definitions`,
      };
    }
    const spelled = declared.find((declaration) => declaration.spelled);
    if (spelled === undefined) {
      const real = declared[0];
      return {
        status: "not_found",
        detail: `\`${name}\` on ${where} is defined at ${rel(real.file)}:${real.line} under another name`,
      };
    }
    return { status: "ok", definition: spelled };
  }
  const groups = [];
  const add = (definition, symbol, candidate) => {
    const keys = declarationKeys(symbol);
    const group = groups.find((seen) => sameKeys(seen.keys, keys));
    if (group) group.candidates.push(candidate);
    else groups.push({ keys, definition, candidates: [candidate] });
  };
  if (request.targets.length > 0) {
    for (const [index, target] of request.targets.entries()) {
      const at = await symbolOnLine(ts, t, projects, target, name);
      if (at.missing === "project") return noProject(target.file);
      if (at.missing === "name" || !at.symbol || !isDeclarationName(t, at.node)) {
        return {
          status: "failed",
          cause: "changed",
          detail: `${rel(target.file)} line ${target.line} does not define \`${name}\``,
        };
      }
      const definition = describe(ts, t, projects, at.sf, at.node);
      definition.mocks = await mockedModule(ts, projects, at);
      add(definition, at.symbol, index);
    }
    // A member of a module mock's factory stands in for the module's own, which is the definition.
    const real = groups.filter((group) => !groups.some((other) => other.definition.key === group.definition.mocks));
    if (real.length === 1) groups.splice(0, groups.length, real[0]);
  } else {
    let unheld = null;
    for (const owner of request.owners) {
      const at = await symbolOnLine(ts, t, projects, owner, owner.name);
      if (at.missing === "project") {
        unheld = owner.file;
        continue;
      }
      if (at.missing || !at.symbol) continue;
      for (const member of await membersOf(ts, at.entry.project.checker, at.symbol, name)) {
        const declared = (await declarationsOf(ts, t, projects, at.entry, member, name)).filter((d) => d.spelled);
        if (declared.length > 0) add(declared[0], member, null);
      }
    }
    if (groups.length === 0) {
      if (unheld !== null) return noProject(unheld);
      return { status: "not_found", detail: `\`${request.owners[0].name}\` has no member \`${name}\` the checker knows` };
    }
  }
  if (groups.length > 1) {
    return {
      status: "ambiguous",
      groups: groups.map((group) => ({ candidates: group.candidates, definition: publicDefinition(group.definition) })),
    };
  }
  return { status: "ok", definition: groups[0].definition };
}

async function declared0Symbol(ts, entry, declaration, name, t, projects) {
  const sf = await projects.tree(entry, declaration.key);
  if (!sf) return null;
  const node = nodeAt(sf, declaration.start);
  if (!t.names.has(node.kind) || node.getStart(sf) !== declaration.start) return null;
  return (await entry.project.checker.getSymbolAtLocation(node)) || null;
}

function publicDefinition(definition) {
  const { file, line, column, kind, container, header } = definition;
  return { file, line, column, kind, container, header };
}

// ── References ───────────────────────────────────────────────────────────

// What each project that holds the definition lists as its references:
// `listed` maps a file to its sites by start, each with the projects that
// list it. A node with no extent and a whole file (a module, referenced as
// one) spell no name, and are left out here.
async function references(ts, t, projects, definition, name, clock) {
  const holders = projects.holding(definition.key);
  const listed = new Map();
  const outside = new Set();
  const symbols = new Map();
  for (const entry of holders) {
    clock.check();
    const sf = await projects.tree(entry, definition.key);
    const node = sf ? findName(t, sf, definition.start, name) : null;
    if (node === null) return { failed: `the file changed while it was read: ${definition.file}` };
    const symbol = await entry.project.checker.getSymbolAtLocation(node);
    if (!symbol) return { failed: `the checker names no symbol at the definition in ${entry.config}` };
    symbols.set(entry, new Set(declarationKeys(symbol)));
    const entries = await entry.project.languageService.getReferencedSymbolsForNode(node, definition.start);
    const handles = new Map();
    for (const found of entries || []) {
      for (const handle of found.references) {
        clock.tick();
        // A site outside the repository is one site, whichever projects list it.
        const id = `${handle.path}#${handle.index}`;
        if (projects.inRepository(handle.path)) handles.set(id, handle);
        else outside.add(id);
      }
    }
    const wanted = [...handles.values()];
    for (let i = 0; i < wanted.length; i += WINDOW) {
      clock.check();
      const nodes = await Promise.all(wanted.slice(i, i + WINDOW).map((handle) => handle.resolve(entry.project)));
      for (const found of nodes) {
        if (!found || ts.isSourceFile(found)) continue;
        const file = found.getSourceFile();
        const start = siteStart(t, file, found);
        const end = found.end - (t.quoted.has(found.kind) ? 1 : 0);
        if (end <= start) continue;
        const key = projects.canonical(file.fileName);
        let sites = listed.get(key);
        if (sites === undefined) listed.set(key, (sites = new Map()));
        let site = sites.get(start);
        if (site === undefined) {
          const named = t.names.has(found.kind) || t.quoted.has(found.kind);
          const [line, column] = lineColumn(file, start);
          site = {
            file: file.fileName,
            line,
            column,
            end: found.end,
            text: wellFormed(named ? found.text : file.text.slice(start, end)),
            named: t.names.has(found.kind),
            by: new Set(),
          };
          sites.set(start, site);
        }
        site.by.add(entry);
      }
    }
    if (!listed.get(definition.key)?.get(definition.start)?.by.has(entry)) {
      return { lacking: entry.config };
    }
  }
  return { holders, listed, outside: outside.size, symbols };
}

// ── Whose each site is ───────────────────────────────────────────────────

class Classifier {
  constructor(ts, t, projects, request, definition, found, clock) {
    Object.assign(this, { ts, t, projects, request, definition, found, clock });
    this.name = request.name;
    this.owners = [];
    this.ownerIndex = new Map();
    this.callers = [];
    this.callerIndex = new Map();
    this.budget = request.maxSites;
    this.batches = 0;
  }

  // The widest project that holds the file, among those that hold the definition when one does.
  projectFor(key) {
    const holding = this.projects.holding(key);
    return holding.find((entry) => this.found.holders.includes(entry)) || holding[0];
  }

  listedAt(key, start) {
    return this.found.listed.get(key)?.get(start);
  }

  // Whether the projects that list references and hold this file agree that the site is one.
  agreed(key, start) {
    const site = this.listedAt(key, start);
    const covering = this.found.holders.filter((entry) => entry.held.has(key));
    return site === undefined || covering.every((entry) => site.by.has(entry));
  }

  async keysOf(checker, symbol) {
    const real = await unaliased(this.ts, checker, symbol);
    return real ? declarationKeys(real) : [];
  }

  // The other symbols a site stands for: the variable a shorthand property
  // reads, the property an object literal's member or a JSX attribute fills in
  // under its contextual type, the property a destructuring reads.
  async roles(checker, node) {
    const { ts, t } = this;
    const parent = node.parent;
    const out = [];
    if (parent.name !== node) return out;
    if (ts.isShorthandPropertyAssignment(parent)) {
      out.push(await this.keysOf(checker, await checker.getShorthandAssignmentValueSymbol(parent)));
    }
    const holder = parent.parent;
    if (t.literalMembers.has(parent.kind) && (ts.isObjectLiteralExpression(holder) || ts.isJsxAttributes(holder))) {
      const type = await checker.getContextualType(holder);
      if (type) out.push(await this.keysOf(checker, await checker.getPropertyOfType(type, this.name)));
    } else if (ts.isBindingElement(parent) && !parent.propertyName && ts.isObjectBindingPattern(holder)) {
      const type = await checker.getTypeAtLocation(holder);
      if (type) out.push(await this.keysOf(checker, await checker.getPropertyOfType(type, this.name)));
    }
    return out.filter((keys) => keys.length > 0);
  }

  async mocksDefinition(entry, sf, specifiers) {
    for (const specifier of new Set(specifiers)) {
      if ((await this.projects.resolved(entry, sf.fileName, specifier)) === this.definition.key) return true;
    }
    return false;
  }

  async owner(entry, symbol) {
    let index = this.ownerIndex.get(symbol);
    if (index !== undefined) return index;
    const { ts, t, projects } = this;
    let label = { outside: true };
    const handle = symbol.declarations.find((candidate) => projects.inRepository(candidate.path));
    if (handle !== undefined) {
      const declaration = await handle.resolve(entry.project);
      if (declaration) {
        const sf = declaration.getSourceFile();
        const nameNode = declaration.name && t.names.has(declaration.name.kind) ? declaration.name : declaration;
        label = {
          file: sf.fileName,
          line: lineColumn(sf, nameNode.getStart(sf))[0],
          container: ts.isSourceFile(declaration) ? null : containerOf(ts, t, declaration),
          module: ts.isSourceFile(declaration),
        };
      }
    }
    index = this.owners.length;
    this.owners.push(label);
    this.ownerIndex.set(symbol, index);
    return index;
  }

  caller(sf, node) {
    const { name, line } = enclosing(this.ts, this.t, sf, node);
    const id = `${sf.fileName}\0${line}\0${name}`;
    let index = this.callerIndex.get(id);
    if (index === undefined) {
      index = this.callers.length;
      this.callers.push({ name, file: sf.fileName, line });
      this.callerIndex.set(id, index);
    }
    return index;
  }

  // One file: every name spelled like the definition's, the reference sites
  // under another name, and the quoted names the references list holds.
  async file(key, sf, scan) {
    const { ts, t, definition } = this;
    const entry = this.projectFor(key);
    const checker = entry.project.checker;
    const target = this.found.symbols.get(entry) || new Set();
    const isListed = (start) => this.listedAt(key, start) !== undefined;
    const names = [...scan.names].sort((a, b) => a[0] - b[0]);
    // The cap is on the names the references do not list: those could only be other definitions.
    const asked = [];
    const skipped = new Set();
    for (const [start, node] of names) {
      if (isListed(start)) asked.push({ start, node, spelled: true });
      else if (this.budget > 0) {
        this.budget -= 1;
        asked.push({ start, node, spelled: true });
      } else skipped.add(start);
    }
    for (const [start, node] of scan.others) asked.push({ start, node, spelled: false });
    for (const [start, node] of scan.mentions) {
      if (node !== null && isListed(start)) asked.push({ start, node, spelled: false, quoted: true });
    }
    let symbols = null;
    if (asked.length > 0) {
      this.batches += 1;
      try {
        symbols = await checker.getSymbolAtLocation(asked.map((site) => site.node));
      } catch (err) {
        const failure = requestFailure(this.projects.api, err);
        if (failure !== err) throw failure;
      }
    }
    const mocked = await this.mocksDefinition(entry, sf, scan.mocks);
    const verdicts = new Map();
    for (const [i, site] of asked.entries()) {
      this.clock.tick();
      const { start, node } = site;
      const listed = isListed(start);
      let flags = listed ? FLAG_LISTED : 0;
      if (ts.isPropertyAccessExpression(node.parent) && node.parent.name === node) flags |= FLAG_ATTRIBUTE;
      for (let up = node.parent; up && !ts.isSourceFile(up); up = up.parent) {
        if (t.imports.has(up.kind)) flags |= FLAG_IMPORT;
        if (ts.isBlock(up) || ts.isFunctionLike(up)) break;
      }
      let verdict;
      let owner = -1;
      if (symbols === null) verdict = "error";
      else {
        const real = await unaliased(ts, checker, symbols[i]);
        const direct = real ? declarationKeys(real) : [];
        const within = (keys) => keys.length > 0 && keys.every((declared) => target.has(declared));
        const touches = (keys) => keys.some((declared) => target.has(declared));
        let all = [direct];
        if (!within(direct) && listed) all = [direct, ...(await this.roles(checker, node))];
        if (all.some(within)) verdict = this.agreed(key, start) ? "proven" : "unconfirmed";
        else if (all.some(touches)) verdict = "several";
        else if (direct.length === 0) verdict = listed ? "unconfirmed" : "none";
        else {
          const member = (real.flags & MEMBER_FLAGS(ts)) !== 0;
          const covered = this.found.holders.some((holder) => holder.held.has(key));
          if (definition.member && member && (listed || !covered)) verdict = "override";
          else verdict = listed ? "unconfirmed" : "other";
          const replaced =
            mocked && (this.request.owner === null || qualifierOf(ts, t, node) === this.request.owner);
          if (replaced && verdict !== "unconfirmed") verdict = "standin";
          if (verdict !== "unconfirmed") owner = await this.owner(entry, real);
        }
      }
      let caller = -1;
      if (verdict === "proven" && this.request.callers && isCallee(ts, node)) {
        flags |= FLAG_CALL;
        caller = this.caller(sf, node);
      }
      verdicts.set(start, { verdict, owner, flags, caller, site });
    }
    const position = (start) => lineColumn(sf, start);
    const row = (start) => {
      const found = verdicts.get(start);
      return [...position(start), found.verdict, found.owner, found.flags, found.caller];
    };
    const out = { status: "ok", project: entry.config, names: [], others: [], mentions: [], comments: scan.comments };
    for (const [start] of names) {
      out.names.push(skipped.has(start) ? [...position(start), "skipped", -1, isListed(start) ? FLAG_LISTED : 0, -1] : row(start));
    }
    for (const [start, node] of scan.others) out.others.push([...row(start), wellFormed(node.text)]);
    for (const start of [...scan.mentions.keys()].sort((a, b) => a - b)) {
      const found = verdicts.get(start);
      out.mentions.push(found ? row(start) : [...position(start), "mention", -1, 0, -1]);
    }
    return out;
  }
}

const MEMBER_FLAGS = (ts) =>
  ts.SymbolFlags.Property | ts.SymbolFlags.Method | ts.SymbolFlags.GetAccessor | ts.SymbolFlags.SetAccessor;

// ── The answer ───────────────────────────────────────────────────────────

async function answer(ts, request, opened, clock) {
  const t = tables(ts);
  const projects = new Projects(opened.api, opened.projects, request.repoRoot);
  const base = {
    typescript: ts.version,
    projects: projects.list.map((entry) => ({ config: entry.config, files: entry.held.size })),
    // Files of installed packages in the programs, TypeScript's own libraries aside.
    package_files: projects.list.reduce(
      (count, entry) =>
        count +
        [...entry.held.keys()].filter((key) => {
          const parts = key.split(/[\\/]/);
          const at = parts.lastIndexOf("node_modules");
          return at !== -1 && parts[at + 1] !== "typescript" && parts[at + 1] !== "@typescript";
        }).length,
      0,
    ),
  };
  clock.doing = "finding the definition";
  clock.check();
  const defined = await findDefinition(ts, t, projects, request);
  if (defined.status !== "ok") return { ...base, ...defined };
  const definition = defined.definition;

  clock.doing = "asking for the references";
  const found = await references(ts, t, projects, definition, request.name, clock);
  if (found.failed) return { ...base, status: "failed", cause: "changed", detail: found.failed };
  if (found.lacking) {
    return {
      ...base,
      status: "failed",
      cause: "declaration",
      detail: `the references of \`${request.name}\` in ${found.lacking} lack its definition`,
      definition: publicDefinition(definition),
    };
  }

  // The requested files, and the files the references list names a site in under another name.
  const wanted = new Map();
  for (const [key, sites] of found.listed) {
    for (const [start, site] of sites) {
      if (!site.named || site.text === request.name) continue;
      let ends = wanted.get(key);
      if (ends === undefined) wanted.set(key, (ends = new Map()));
      ends.set(site.end, start);
    }
  }
  const files = new Map(request.files.map((file) => [projects.canonical(file), file]));
  for (const key of wanted.keys()) {
    if (!files.has(key)) files.set(key, found.listed.get(key).values().next().value.file);
  }
  const keys = [...files.keys()].sort();
  const classifier = new Classifier(ts, t, projects, request, definition, found, clock);
  const results = {};
  const scans = new Map();

  let done = 0;
  const progress = (what) => {
    clock.doing = `${what}: ${done} of ${keys.length} files done`;
  };
  progress("reading the files");
  const held = keys.filter((key) => {
    if (classifier.projectFor(key) !== undefined) return true;
    results[files.get(key)] = { status: "no_project" };
    return false;
  });
  // One request per project says which of the files do not parse.
  const broken = new Set();
  const byProject = new Map();
  for (const key of held) {
    const entry = classifier.projectFor(key);
    if (!byProject.has(entry)) byProject.set(entry, []);
    byProject.get(entry).push(entry.held.get(key));
  }
  for (const [entry, names] of byProject) {
    clock.check();
    for (const diagnostic of await entry.project.program.getSyntacticDiagnostics(names)) {
      if (diagnostic.fileName) broken.add(projects.canonical(diagnostic.fileName));
    }
  }
  for (let i = 0; i < held.length; i += WINDOW) {
    clock.check();
    const window = held.slice(i, i + WINDOW);
    const trees = await Promise.all(window.map((key) => projects.tree(classifier.projectFor(key), key)));
    for (const [j, key] of window.entries()) {
      done += 1;
      progress("reading the files");
      if (broken.has(key)) results[files.get(key)] = { status: "syntax_error" };
      else if (!trees[j]) results[files.get(key)] = { status: "no_project" };
      else scans.set(key, { sf: trees[j], scan: scanFile(ts, t, trees[j], request.name, wanted.get(key), clock) });
    }
  }
  done = 0;
  for (const key of keys) {
    done += 1;
    const read = scans.get(key);
    if (read === undefined) continue;
    progress("asking whose each site is");
    clock.check();
    results[files.get(key)] = await classifier.file(key, read.sf, read.scan);
  }

  const engine = [];
  for (const sites of found.listed.values()) {
    for (const site of sites.values()) engine.push([site.file, site.line, site.column, site.text]);
  }
  return {
    ...base,
    status: "ok",
    definition: publicDefinition(definition),
    reference_projects: found.holders.map((entry) => entry.config),
    files: results,
    owners: classifier.owners,
    callers: classifier.callers,
    engine,
    outside: found.outside,
    symbol_batches: classifier.batches,
  };
}

async function run(ts, request) {
  const read = readRequest(request);
  const response = { protocol: request.protocol, mode: "nav", schema: NAV_SCHEMA };
  if (ts.navigationProblem) return { ...response, status: "unsupported", detail: ts.navigationProblem };
  const clock = new Clock(read.deadlineMs);
  const opened = await openProjects(ts, read.frontendRoot, read.configs);
  try {
    return { ...response, ...(await answer(ts, read, opened, clock)) };
  } catch (err) {
    if (err instanceof Stopped) return { ...response, typescript: ts.version, status: "timeout", detail: err.message };
    throw requestFailure(opened.api, err);
  } finally {
    try {
      await opened.api.close();
    } catch {
      // the compiler may already be gone
    }
  }
}

module.exports = { run };
