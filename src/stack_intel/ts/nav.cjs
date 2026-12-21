"use strict";
// `nav` mode: where one name is used, over every tsconfig project (protocol 1).
//
// The request names a definition (a line the symbol index found, a member of
// one, or a line that uses it) and the files that spell the name. The response
// says, for every identifier spelled like it in those files, whose it is:
//
//   proven       the checker attributes the site to the definition and to no other,
//                in every project that holds the file
//   several      to the definition and to another (a union receiver, an import merged
//                with a local declaration, a name two function bodies define)
//   disagree     one project attributes it to the definition and another does not
//   unconfirmed  the references list holds it and the checker's own answer there
//                does not name the definition
//   none         the checker names no symbol there
//   other        another definition (`owner`)
//   override     another definition of a member, which the references list ties
//                to this one (a subclass's, an implementing class's), or which no
//                references list covers
//   standin      a member of the object a module mock puts in place of the
//                definition's module, or a use of that member
//   error        the checker answered the file's batch with an error
//   skipped      past `max_sites`
//
// Two answers of the compiler are kept apart on purpose. The references list
// (`getReferencedSymbolsForNode`) is the set a rename would touch: it holds
// overrides and implementations too, so by itself it proves nothing. The
// symbol at a site (`getSymbolAtLocation`, one request per file) names one
// symbol, and its declarations are compared with the definition's as the
// checker merged them: overloads, merged interfaces and a namespace merged
// with a function are one symbol, never matched by name. Two function bodies,
// two classes or `var`s of two files that the checker merged all the same
// (scripts that share the global scope) stay apart: `definitionsOf`.
//
// Which characters end a word is this file's and `nav_ts.py`'s guess; which
// identifiers are named like the definition is the compiler's answer
// (`scanWord`), and `nav_ts.py` refuses an answer where the two differ.

const path = require("path");
const { ProtocolError, callerName, lineColumn, lineStarts, wellFormed } = require("./common.cjs");
const progress = require("./progress.cjs");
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
// Other names one file may have the name under; past it the rest are not followed.
const MAX_ALIASES = 16;

// Past the request's deadline. The message says what was left.
class Stopped extends Error {}

class Clock {
  // `stopAt`: milliseconds since the epoch, so the time the runtime took to start counts.
  constructor(stopAt) {
    this.stopAt = stopAt;
    this.ticks = 0;
    this.doing = "opening the projects";
  }

  get doing() {
    return this.step;
  }

  set doing(step) {
    this.step = step;
    progress.doing(step);
  }

  check() {
    if (this.stopAt !== null && Date.now() >= this.stopAt) throw new Stopped(this.doing);
  }

  tick() {
    this.ticks += 1;
    if (this.ticks % TICK_EVERY === 0) this.check();
  }
}

function isAsciiWord(c) {
  return (c >= 48 && c <= 57) || (c >= 65 && c <= 90) || (c >= 97 && c <= 122) || c === 95 || c === 36;
}

// ECMAScript's IdentifierPart outside ASCII. `nav_ts.py` builds the same set from the Unicode
// categories; where the two runtimes' Unicode versions differ, the counts differ and the answer is refused.
const WORD_POINT = /[\p{ID_Continue}‌‍]/u;

function isWordPoint(c) {
  return c < 128 ? isAsciiWord(c) : WORD_POINT.test(String.fromCodePoint(c));
}

function pointBefore(text, at) {
  if (at <= 0) return 32;
  const c = text.charCodeAt(at - 1);
  if (c >= 0xdc00 && c <= 0xdfff && at >= 2) {
    const lead = text.charCodeAt(at - 2);
    if (lead >= 0xd800 && lead <= 0xdbff) return text.codePointAt(at - 2);
  }
  return c;
}

function pointAfter(text, at) {
  return at < text.length ? text.codePointAt(at) : 32;
}

const ESCAPE = "\\\\u[0-9a-fA-F]{4}|\\\\u\\{[0-9a-fA-F]{1,6}\\}";
const ESCAPE_AHEAD = new RegExp(ESCAPE, "y");
const BRACED_ESCAPE_BEHIND = /\\u\{[0-9a-fA-F]{1,6}\}$/;
const ESCAPED_TOKEN = new RegExp(`(?:[\\p{ID_Continue}$\\u200c\\u200d]|${ESCAPE})+`, "gu");

function unescaped(token) {
  return token.replace(new RegExp(ESCAPE, "g"), (escape) => {
    const code = parseInt(escape.replace(/[\\u{}]/g, ""), 16);
    return code <= 0x10ffff ? String.fromCodePoint(code) : escape;
  });
}

// Where `text[from:to]` spells `name`: `word` when it stands as a whole word, written plainly or
// with `\u` escapes (an escape is part of the word it touches). A place that is no whole word only
// because of a character outside ASCII is given too: there the Unicode tables decide, and the
// compiler's may differ from this runtime's. Beside an ASCII letter or digit it is part of a longer
// word under any tables, and is left out.
function spellings(text, name, from, to) {
  const found = [];
  for (let at = text.indexOf(name, from); at !== -1 && at + name.length <= to; at = text.indexOf(name, at + 1)) {
    const before = pointBefore(text, at);
    const after = pointAfter(text, at + name.length);
    if (isAsciiWord(before) || isAsciiWord(after)) continue;
    let word = !isWordPoint(before) && !isWordPoint(after);
    if (word && after === 92) {
      ESCAPE_AHEAD.lastIndex = at + name.length;
      word = !ESCAPE_AHEAD.test(text);
    }
    if (word && before === 125) word = !BRACED_ESCAPE_BEHIND.test(text.slice(Math.max(at - 10, 0), at));
    if (word || before >= 128 || after >= 128) found.push({ at, word });
  }
  const escape = text.indexOf("\\u", from);
  if (escape === -1 || escape >= to) return found;
  ESCAPED_TOKEN.lastIndex = from;
  for (let match = ESCAPED_TOKEN.exec(text); match !== null && match.index < to; match = ESCAPED_TOKEN.exec(text)) {
    const token = match[0];
    if (match.index + token.length <= to && token.includes("\\u") && unescaped(token) === name) {
      found.push({ at: match.index, word: true });
    }
  }
  return found.sort((a, b) => a.at - b.at);
}

function wordStarts(text, name, from, to) {
  return spellings(text, name, from, to)
    .filter((found) => found.word)
    .map((found) => found.at);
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
    bodied: kinds(ts, ["FunctionDeclaration", "FunctionExpression", "MethodDeclaration"]),
    classes: kinds(ts, ["ClassDeclaration", "ClassExpression"]),
    aliases: kinds(ts, [
      "ImportSpecifier",
      "ImportClause",
      "NamespaceImport",
      "ImportEqualsDeclaration",
      "ExportSpecifier",
      "NamespaceExport",
    ]),
    // What a declaration declares, for telling a merge of one meaning from one of several.
    meanings: new Map(
      [
        ["VariableDeclaration", "value"],
        ["BindingElement", "value"],
        ["FunctionDeclaration", "value"],
        ["ClassDeclaration", "class"],
        ["EnumDeclaration", "enum"],
        ["InterfaceDeclaration", "type"],
        ["TypeAliasDeclaration", "type"],
        // `@typedef` and `@callback` in JavaScript, under TypeScript 7's name and TypeScript 6's.
        ["JSTypeAliasDeclaration", "type"],
        ["JSDocTypedefTag", "type"],
        ["JSDocCallbackTag", "type"],
        ["ModuleDeclaration", "namespace"],
      ]
        .filter(([kind]) => ts.SyntaxKind[kind] !== undefined)
        .map(([kind, meaning]) => [ts.SyntaxKind[kind], meaning]),
    ),
    kindNames: new Map(
      [
        ["FunctionDeclaration", "function"],
        ["FunctionExpression", "function"],
        ["ClassDeclaration", "class"],
        ["ClassExpression", "class"],
        ["InterfaceDeclaration", "interface"],
        ["TypeAliasDeclaration", "type_alias"],
        ["JSTypeAliasDeclaration", "type_alias"],
        ["JSDocTypedefTag", "type_alias"],
        ["JSDocCallbackTag", "type_alias"],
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
      ]
        .filter(([name]) => ts.SyntaxKind[name] !== undefined)
        .map(([name, label]) => [ts.SyntaxKind[name], label]),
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
    stopAt: whole("deadline_at_ms", null),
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

function isNamed(ts, t, sf, node, name) {
  return t.names.has(node.kind) && node.text === name && node.end > node.getStart(sf) && !isTagName(ts, node);
}

// Every place `sf` spells `word`. `names`: the compiler's identifiers of that name, by start, found
// at every spelling whatever this file's word rule says of it, and at every `\u` escape. `mentions`:
// the whole words inside string-like tokens, with the token when it is exactly the quoted word.
// `foreign` counts the whole words inside an identifier of another name (`#word`, or one the compiler
// reads further than the word rule does), and `comments` every other whole word.
function scanWord(ts, t, sf, word, clock) {
  const source = sf.text;
  const found = { names: new Map(), mentions: new Map(), comments: 0, foreign: 0 };
  for (const spelling of spellings(source, word, 0, source.length)) {
    clock.tick();
    const at = spelling.at;
    const node = nodeAt(sf, at);
    // A JavaScript file's JSDoc types are in the tree twice, at the same place: the first is kept.
    if (isNamed(ts, t, sf, node, word) && node.getStart(sf) === at) found.names.set(at, node);
    else if (!spelling.word) continue;
    else if (t.strings.has(node.kind) && node.getStart(sf) <= at) {
      const from = node.getStart(sf);
      const exact = t.quoted.has(node.kind) && node.text === word && node.end - from === word.length + 2 && at === from + 1;
      found.mentions.set(at, exact ? node : null);
    } else if (t.names.has(node.kind) && node.getStart(sf) <= at && !isTagName(ts, node)) found.foreign += 1;
    else found.comments += 1;
  }
  // An identifier written with escapes that the word rule above does not read as this word.
  for (let at = source.indexOf("\\u"); at !== -1; at = source.indexOf("\\u", at + 2)) {
    const node = nodeAt(sf, at);
    if (isNamed(ts, t, sf, node, word)) found.names.set(node.getStart(sf), node);
  }
  return found;
}

// The other name a specifier binds the name to: `b` in `import { a as b }` and `export { a as b }`.
function boundAs(ts, node) {
  const parent = node.parent;
  if (!ts.isImportSpecifier(parent) && !ts.isExportSpecifier(parent)) return null;
  return parent.propertyName === node && parent.name.text !== node.text ? parent.name.text : null;
}

// What the scan of one file found: `scanWord` for the name, and in `aliases` for every other name
// the file has it under (a specifier that renames it, a site the references list holds under
// another name); `mocks` are the calls that replace a module.
function scanFile(ts, t, sf, name, listedNames, clock) {
  const found = { ...scanWord(ts, t, sf, name, clock), aliases: new Map(), mocks: [] };
  const queue = [...listedNames];
  const bind = (nodes) => {
    for (const node of nodes) {
      const alias = boundAs(ts, node);
      if (alias !== null) queue.push(alias);
    }
  };
  bind(found.names.values());
  while (queue.length > 0 && found.aliases.size < MAX_ALIASES) {
    const alias = queue.shift();
    if (alias === name || found.aliases.has(alias)) continue;
    const scanned = scanWord(ts, t, sf, alias, clock);
    found.aliases.set(alias, scanned);
    bind(scanned.names.values());
  }
  for (const word of MOCK_CALLS) {
    for (const at of wordStarts(sf.text, word, 0, sf.text.length)) {
      const call = nodeAt(sf, at).parent?.parent;
      const specifier = call && ts.isCallExpression(call) ? mockedSpecifier(ts, call) : null;
      if (specifier !== null) found.mocks.push({ specifier, pos: call.pos, end: call.end, ...mockObjects(ts, call) });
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

function bare(ts, expression) {
  let inner = expression;
  while (
    inner &&
    (ts.isParenthesizedExpression(inner) || ts.isAsExpression(inner) || ts.isSatisfiesExpression(inner) || ts.isAwaitExpression(inner))
  ) {
    inner = inner.expression;
  }
  return inner;
}

// What a mock's factory gives as the module from objects written elsewhere. `wholes`: the
// variables it gives whole (`() => api`, `() => ({ ...api })`, the same after `return`). `parts`: the
// members it gives under a name (`{ accounts: api.accounts }`). An object the factory reads anything
// else of is not the module.
function mockObjects(ts, call) {
  const given = { wholes: [], parts: [] };
  const factory = call.arguments[1];
  if (!factory || !(ts.isArrowFunction(factory) || ts.isFunctionExpression(factory))) return given;
  const take = (expression) => {
    const value = bare(ts, expression);
    if (!value) return;
    if (ts.isIdentifier(value)) given.wholes.push(value.text);
    if (!ts.isObjectLiteralExpression(value)) return;
    for (const property of value.properties) {
      const from = bare(ts, ts.isSpreadAssignment(property) ? property.expression : property.initializer);
      if (!from) continue;
      if (ts.isSpreadAssignment(property) && ts.isIdentifier(from)) given.wholes.push(from.text);
      if (ts.isPropertyAssignment(property) && ts.isPropertyAccessExpression(from) && ts.isIdentifier(from.expression)) {
        given.parts.push({ variable: from.expression.text, member: from.name.text, as: property.name.text });
      }
    }
  };
  if (!ts.isBlock(factory.body)) take(factory.body);
  else for (const statement of factory.body.statements) if (ts.isReturnStatement(statement)) take(statement.expression);
  return given;
}

// Whether `object` is a member's value in the object `factory` returns: `{ list }` in
// `() => ({ accounts: { list } })`, and not an object a statement of the factory's body holds.
function isReturnedBy(ts, object, factory) {
  let value = object;
  for (let up = object.parent; up; [value, up] = [up, up.parent]) {
    if (ts.isParenthesizedExpression(up) || ts.isAsExpression(up) || ts.isSatisfiesExpression(up)) continue;
    if (ts.isAwaitExpression(up) || ts.isObjectLiteralExpression(up)) continue;
    if (ts.isPropertyAssignment(up) && up.initializer === value) continue;
    if (ts.isReturnStatement(up)) {
      for (up = up.parent; up && !ts.isFunctionLike(up); up = up.parent);
      return up === factory;
    }
    return up === factory && ts.isArrowFunction(up) && up.body === value;
  }
  return false;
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
    if (isNamed(ts, t, sf, node, name) && node.getStart(sf) === at) onLine.push(node);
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

// `property`: only the property the object is the value of, so null for the object a variable holds.
function objectHolder(ts, object, { property = false } = {}) {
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
  if (!property && ts.isVariableDeclaration(holder) && holder.initializer === value && ts.isIdentifier(holder.name)) {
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
    if (specifier === "") return null;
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

function placeKey(key, start) {
  return `${key}#${start}`;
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

// What makes a declaration a definition of its own when the checker merged it with another of the
// kind: a function or method body, a class, and a `var` per file. The checker merges those where
// the language lets one name be declared twice (script files share one global scope, sloppy
// JavaScript redeclares a function), and they are two things all the same. Everything else merges
// by meaning: interfaces, enums, namespaces, overload signatures, ambient declarations. `var`s of
// one file are one binding, as the language has it, and a name a `var` destructures is a `var`.
function bodyOf(ts, t, declaration, key, id) {
  if (t.bodied.has(declaration.kind)) return declaration.body ? `body ${id}` : null;
  if (t.classes.has(declaration.kind)) return `class ${id}`;
  let root = declaration;
  while (ts.isBindingElement(root)) root = root.parent.parent;
  if (ts.isVariableDeclaration(root) && (root.flags & ts.NodeFlags.Ambient) === 0) return `var ${key}`;
  return null;
}

// The node whose scope the binding `nameNode` declares lives in: the function, namespace or file
// around a `var` or a function declaration, the block or file around a `let`, `const` or class.
// Null for any other declaration, and for an ambient one, which describes a binding and makes none.
function bindingScope(ts, nameNode) {
  let declaration = nameNode.parent;
  if (!declaration || declaration.name !== nameNode) return null;
  while (ts.isBindingElement(declaration)) declaration = declaration.parent.parent;
  if ((declaration.flags & ts.NodeFlags.Ambient) !== 0) return null;
  const functionScope = (node) => {
    let up = node.parent;
    while (!ts.isSourceFile(up) && !ts.isFunctionLike(up) && !ts.isModuleBlock(up) && !ts.isClassStaticBlockDeclaration(up)) {
      up = up.parent;
    }
    return up;
  };
  if (ts.isVariableDeclaration(declaration)) {
    const list = declaration.parent;
    if ((list.flags & ts.NodeFlags.BlockScoped) === 0) return functionScope(declaration);
    return ts.isVariableStatement(list.parent) ? list.parent.parent : list.parent;
  }
  if (ts.isFunctionDeclaration(declaration)) return functionScope(declaration);
  if (ts.isClassDeclaration(declaration)) return declaration.parent;
  return null;
}

// The declarations of the name that make one binding with the definition although the checker
// gave them symbols of their own or kept them apart: the top-level declarations of every script
// file, which share one global scope, and a `var` beside a function of the name in one scope. Which
// of them a use reads depends on the order they run in, so when there are any, none of the name's
// sites is proven. `{ keys, places }` (their declaration keys and name places), or null.
async function sharedBinding(ts, t, projects, classifier, definition, scans, name) {
  const read = scans.get(definition.key);
  const asked = read ? findName(t, read.sf, definition.start, name) : null;
  const scope = asked ? bindingScope(ts, asked) : null;
  if (scope === null) return null;
  const scripts = new Map();
  const isScript = async (key, sf) => {
    if (!scripts.has(key)) {
      let script = false;
      for (const entry of projects.holding(key)) script ||= !(await entry.project.checker.getSymbolAtLocation(sf));
      scripts.set(key, script);
    }
    return scripts.get(key);
  };
  const global = ts.isSourceFile(scope) && (await isScript(definition.key, read.sf));
  const binding = [];
  for (const [key, { sf, scan }] of scans) {
    for (const [start, node] of scan.names) {
      if (key === definition.key && start === definition.start) continue;
      const other = bindingScope(ts, node);
      if (other === null) continue;
      const shared = other === scope || (global && ts.isSourceFile(other) && key !== definition.key && (await isScript(key, sf)));
      if (shared) binding.push({ key, start, node });
    }
  }
  if (binding.length === 0) return null;
  const entry = (key) => classifier.projectFor(key);
  const own = await entry(definition.key).project.checker.getSymbolAtLocation(asked);
  const ownKeys = own ? declarationKeys(own) : [];
  const keys = new Set(ownKeys);
  const places = new Set();
  let split = false;
  for (const found of binding) {
    const symbol = await entry(found.key).project.checker.getSymbolAtLocation(found.node);
    const theirs = symbol ? declarationKeys(symbol) : [];
    split ||= !sameKeys(theirs, ownKeys) || found.key !== definition.key;
    for (const declared of theirs) keys.add(declared);
    places.add(placeKey(found.key, found.start));
  }
  // `var`s of one name in one scope are one declaration list of one symbol, as the language has it.
  return split ? { keys, places } : null;
}

// The definitions `symbol` holds, each `{ keys, declared }`: the declaration keys that are one
// definition, and its declarations in the repository as `describe` gives them (`spelled`: under
// `name`). One, unless the symbol has two bodies (`bodyOf`): then one per body, and a declaration
// without a body (an overload signature, a namespace) is one by itself, since nothing says whose it is.
// An import or export specifier the checker merged with a declaration of the file is never part of
// that declaration's definition: it is one by itself. `mixed`: the definition merges declarations of
// different meanings (`const X` beside `type X`, a function beside a namespace, a declaration outside
// the repository), which may be unrelated things of one name.
async function definitionsOf(ts, t, projects, entry, symbol, name) {
  const rows = [];
  for (const handle of symbol.declarations) {
    const id = `${handle.path}#${handle.index}`;
    const row = { id, body: null, described: null, alias: false, meaning: "outside" };
    rows.push(row);
    if (!projects.inRepository(handle.path)) continue;
    const declaration = await handle.resolve(entry.project);
    row.meaning = null;
    if (!declaration) continue;
    row.alias = t.aliases.has(declaration.kind);
    row.meaning = t.meanings.get(declaration.kind) ?? null;
    row.body = bodyOf(ts, t, declaration, handle.path, id);
    const nameNode = declaration.name;
    if (!nameNode || !t.names.has(nameNode.kind)) continue;
    row.described = describe(ts, t, projects, declaration.getSourceFile(), nameNode);
    row.described.spelled = nameNode.text === name;
  }
  const order = (a, b) => (a.key === b.key ? a.start - b.start : a.key < b.key ? -1 : 1);
  const definition = (members) => ({
    keys: members.map((row) => row.id),
    declared: members.map((row) => row.described).filter(Boolean).sort(order),
    mixed: new Set(members.map((row) => row.meaning).filter(Boolean)).size > 1,
  });
  const imported = rows.filter((row) => row.alias);
  const local = imported.length < rows.length ? rows.filter((row) => !row.alias) : rows;
  const out = [];
  const bodies = new Set(local.map((row) => row.body).filter(Boolean));
  if (bodies.size < 2) out.push(definition(local));
  else {
    for (const body of bodies) out.push(definition(local.filter((row) => row.body === body)));
    for (const row of local) if (row.body === null) out.push(definition([row]));
  }
  if (local !== rows) for (const row of imported) out.push(definition([row]));
  return out;
}

function holds(definition, key, start) {
  return definition.declared.some((declared) => declared.key === key && declared.start === start);
}

// What an import or a re-export stands for. A specifier merged with a declaration of the file's own
// (`import { Foo }` beside `const Foo`) is both, and `keys` has both.
async function resolved(ts, checker, symbol) {
  if (!symbol) return { symbol: undefined, keys: [] };
  if ((symbol.flags & ts.SymbolFlags.Alias) === 0) return { symbol, keys: declarationKeys(symbol) };
  const target = await checker.getAliasedSymbol(symbol);
  // An import that resolves to nothing aliases the checker's unknown symbol.
  const real = target && target.declarations.length > 0 ? target : undefined;
  const keys = real ? declarationKeys(real) : [];
  const own = ts.SymbolFlags.Value | ts.SymbolFlags.Type | ts.SymbolFlags.Namespace;
  if ((symbol.flags & own) !== 0) return { symbol: real, keys: [...keys, ...declarationKeys(symbol)], merged: true };
  return { symbol: real, keys };
}

function sameKeys(a, b) {
  return a.length === b.length && a.every((key) => b.includes(key));
}

// The name declared or used at `line` of `place.file`, with the checker's symbol for it, in the
// widest project that holds the file.
async function symbolOnLine(ts, t, projects, place, name) {
  const key = projects.canonical(place.file);
  const entry = projects.holding(key)[0];
  if (entry === undefined) return { missing: "project", key };
  const sf = await projects.tree(entry, key);
  if (!sf) return { missing: "project", key };
  const node = nameOnLine(ts, t, sf, name, place.line);
  if (node === null) return { missing: "name", key };
  return { entry, sf, node, symbol: await entry.project.checker.getSymbolAtLocation(node), key };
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

async function symbolAt(t, projects, entry, declared) {
  const sf = await projects.tree(entry, declared.key);
  if (!sf) return null;
  const node = nodeAt(sf, declared.start);
  if (!t.names.has(node.kind) || node.getStart(sf) !== declared.start) return null;
  return (await entry.project.checker.getSymbolAtLocation(node)) || null;
}

// `{ status: "ok", definition }`, or the answer that ends the request.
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
    const real = await resolved(ts, at.entry.project.checker, at.symbol);
    if (!real.symbol) return { status: "not_found", detail: `the checker names no definition for \`${name}\` on ${where}` };
    const severally = (count) => ({
      status: "not_found",
      detail: `\`${name}\` on ${where} may be one of ${count} definitions`,
    });
    if (real.merged) return severally(2);
    const definitions = await definitionsOf(ts, t, projects, at.entry, real.symbol, name);
    if (definitions.length > 1) return severally(definitions.length);
    const declared = definitions[0].declared;
    if (declared.length === 0) {
      return { status: "not_found", detail: `\`${name}\` on ${where} is defined outside the repository` };
    }
    // A union receiver gives a symbol made of several; each declaration's own symbol tells.
    const first = await symbolAt(t, projects, at.entry, declared[0]);
    if (first === null || !sameKeys(declarationKeys(first), declarationKeys(real.symbol))) {
      return severally(real.symbol.declarations.length);
    }
    const spelled = declared.find((declaration) => declaration.spelled);
    if (spelled === undefined) {
      return {
        status: "not_found",
        detail: `\`${name}\` on ${where} is defined at ${rel(declared[0].file)}:${declared[0].line} under another name`,
      };
    }
    return { status: "ok", definition: spelled };
  }
  const groups = [];
  // Of one definition's declarations, a value is the one asked (`const X` beside `type X`),
  // whichever is written first.
  const add = (definition, keys, candidate, valued = false) => {
    const group = groups.find((seen) => sameKeys(seen.keys, keys));
    if (group === undefined) groups.push({ keys, definition, valued, candidates: [candidate] });
    else {
      group.candidates.push(candidate);
      if (valued && !group.valued) Object.assign(group, { definition, valued });
    }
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
      const definitions = await definitionsOf(ts, t, projects, at.entry, at.symbol, name);
      const own = definitions.find((found) => holds(found, definition.key, definition.start));
      const valued = ["value", "class", "enum"].includes(t.meanings.get(at.node.parent.kind));
      add(definition, own ? own.keys : [placeKey(definition.key, definition.start)], index, valued);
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
      const checker = at.entry.project.checker;
      const whole = (await resolved(ts, checker, at.symbol)).symbol;
      if (!whole) continue;
      for (const member of await membersOf(ts, checker, whole, name)) {
        for (const found of await definitionsOf(ts, t, projects, at.entry, member, name)) {
          // The member of a union or of an intersection is made of its parts' members: each
          // declaration's own symbol tells them apart.
          for (const declared of found.declared.filter((one) => one.spelled)) {
            const own = await symbolAt(t, projects, at.entry, declared);
            if (own === null) continue;
            const parts = await definitionsOf(ts, t, projects, at.entry, own, name);
            const part = parts.find((one) => holds(one, declared.key, declared.start));
            if (part) add(part.declared.find((one) => one.spelled), part.keys, null);
          }
        }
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

function publicDefinition(definition) {
  const { file, line, column, kind, container, header } = definition;
  return { file, line, column, kind, container, header };
}

// ── References ───────────────────────────────────────────────────────────

// What each project that holds the definition says of it. `targets` maps the
// project to the definition as its checker has it: `keys` (its declarations),
// `own` (where their names stand) and `apart` (the names of the declarations
// the checker merged with it and `definitionsOf` keeps apart). `listed` maps
// a file to the sites the references list holds there, by start. A node with
// no extent and a whole file (a module, referenced as one) spell no name, and
// are left out here.
async function references(ts, t, projects, definition, name, clock) {
  const holders = projects.holding(definition.key);
  const listed = new Map();
  const outside = new Set();
  const targets = new Map();
  for (const entry of holders) {
    clock.check();
    const sf = await projects.tree(entry, definition.key);
    const node = sf ? findName(t, sf, definition.start, name) : null;
    if (node === null) return { failed: `the file changed while it was read: ${definition.file}` };
    const symbol = await entry.project.checker.getSymbolAtLocation(node);
    if (!symbol) return { failed: `the checker names no symbol at the definition in ${entry.config}` };
    const definitions = await definitionsOf(ts, t, projects, entry, symbol, name);
    const own = definitions.find((found) => holds(found, definition.key, definition.start));
    if (!own) return { failed: `the checker's declarations lack the definition in ${entry.config}` };
    const target = { keys: new Set(own.keys), own: new Set(), apart: new Map(), mixed: own.mixed };
    for (const found of definitions) {
      for (const declared of found.declared) {
        if (found === own) target.own.add(placeKey(declared.key, declared.start));
        else target.apart.set(placeKey(declared.key, declared.start), declared);
      }
    }
    targets.set(entry, target);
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
    let lacking = true;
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
        if (key === definition.key && start === definition.start) lacking = false;
        let sites = listed.get(key);
        if (sites === undefined) listed.set(key, (sites = new Map()));
        if (sites.has(start)) continue;
        const named = t.names.has(found.kind);
        const [line, column] = lineColumn(file, start);
        sites.set(start, {
          file: file.fileName,
          line,
          column,
          text: wellFormed(named || t.quoted.has(found.kind) ? found.text : file.text.slice(start, end)),
          named,
        });
      }
    }
    if (lacking) return { lacking: entry.config };
  }
  const everywhere = { keys: new Set(), own: new Set(), apart: new Map(), mixed: false };
  for (const target of targets.values()) {
    everywhere.mixed ||= target.mixed;
    for (const key of target.keys) everywhere.keys.add(key);
    for (const place of target.own) everywhere.own.add(place);
    for (const [place, declared] of target.apart) everywhere.apart.set(place, declared);
  }
  return { holders, listed, outside: outside.size, targets, everywhere };
}

// ── Whose each site is ───────────────────────────────────────────────────

class Classifier {
  constructor(ts, t, projects, request, definition, found, clock) {
    Object.assign(this, { ts, t, projects, request, definition, found, clock });
    this.name = request.name;
    this.owners = [];
    this.ownerIndex = new Map();
    this.standins = new Map();
    this.callers = [];
    this.callerIndex = new Map();
    this.budget = request.maxSites;
    this.batches = 0;
    this.shared = null;
  }

  // The widest project that holds the file, among those that hold the definition when one does.
  projectFor(key) {
    const holding = this.projects.holding(key);
    return holding.find((entry) => this.found.holders.includes(entry)) || holding[0];
  }

  listedAt(key, start) {
    return this.found.listed.get(key)?.get(start);
  }

  // The definition as `entry`'s checker has it; a project that does not hold its file can only
  // name the declarations the others do.
  targetOf(entry) {
    return this.found.targets.get(entry) || this.found.everywhere;
  }

  // One request for the symbols of `nodes`; null when the checker answered it with an error.
  async symbols(entry, nodes) {
    this.batches += 1;
    try {
      return await entry.project.checker.getSymbolAtLocation(nodes);
    } catch (err) {
      const failure = requestFailure(this.projects.api, err);
      if (failure !== err) throw failure;
      return null;
    }
  }

  // The other symbols a site stands for: the variable a shorthand property
  // reads, the property an object literal's member or a JSX attribute fills in
  // under its contextual type, the property a destructuring reads.
  async roles(checker, node) {
    const { ts, t } = this;
    const parent = node.parent;
    const out = [];
    if (parent.name !== node) return out;
    const keysOf = async (symbol) => (await resolved(ts, checker, symbol)).keys;
    if (ts.isShorthandPropertyAssignment(parent)) {
      out.push(await keysOf(await checker.getShorthandAssignmentValueSymbol(parent)));
    }
    const holder = parent.parent;
    if (t.literalMembers.has(parent.kind) && (ts.isObjectLiteralExpression(holder) || ts.isJsxAttributes(holder))) {
      const type = await checker.getContextualType(holder);
      if (type) out.push(await keysOf(await checker.getPropertyOfType(type, this.name)));
    } else if (ts.isBindingElement(parent) && !parent.propertyName && ts.isObjectBindingPattern(holder)) {
      const type = await checker.getTypeAtLocation(holder);
      if (type) out.push(await keysOf(await checker.getPropertyOfType(type, this.name)));
    }
    return out.filter((keys) => keys.length > 0);
  }

  // Whose the name at `start` of the file is, in `entry`'s project: `within` the definition alone,
  // `touches` it and another, `apart` (a declaration merged with it that is another definition),
  // `other`, or `none` when the checker names no symbol.
  async judge(entry, key, start, node, symbol, listed) {
    const target = this.targetOf(entry);
    const place = placeKey(key, start);
    // A value and a type of one name may be unrelated: of such a pair, only what the references
    // of the asked declaration list is its own, and the rest may be the other's.
    const asked = key === this.definition.key && start === this.definition.start;
    const shared = asked ? null : this.shared;
    if (shared && shared.places.has(place)) return { state: "touches" };
    const mine = asked || listed || !target.mixed ? "within" : "touches";
    if (target.own.has(place)) return { state: shared ? "touches" : mine };
    if (target.apart.has(place)) return { state: "apart", declared: target.apart.get(place) };
    const checker = entry.project.checker;
    const real = await resolved(this.ts, checker, symbol);
    const within = (keys) => keys.length > 0 && keys.every((declared) => target.keys.has(declared));
    const touches = (keys) => keys.some((declared) => target.keys.has(declared));
    let all = [real.keys];
    if (!within(real.keys) && listed) all = [real.keys, ...(await this.roles(checker, node))];
    if (shared && all.some((keys) => keys.some((declared) => shared.keys.has(declared)))) return { state: "touches" };
    if (all.some(within)) return { state: mine };
    if (all.some(touches)) return { state: "touches" };
    return real.keys.length === 0 ? { state: "none" } : { state: "other", symbol: real.symbol || symbol };
  }

  // The calls of the file that replace the definition's module with a mock.
  async mocking(entry, sf, mocks) {
    const out = [];
    const resolves = new Map();
    for (const mock of mocks) {
      if (!resolves.has(mock.specifier)) {
        resolves.set(mock.specifier, await this.projects.resolved(entry, sf.fileName, mock.specifier));
      }
      if (resolves.get(mock.specifier) === this.definition.key) out.push(mock);
    }
    return out;
  }

  // Whether `symbol` is declared in this file as a member of the object one of `mocks` puts in
  // the module's place: an object written in the mock's factory, or the one the factory gives
  // whole (a `vi.hoisted` object the tests then set up), under the name the definition's owner has.
  async standsIn(entry, key, sf, symbol, mocks) {
    const { ts, t } = this;
    if (this.standins.has(symbol)) return this.standins.get(symbol);
    let found = false;
    const handle = symbol.declarations.find((candidate) => candidate.path === key);
    const declaration = handle ? await handle.resolve(entry.project) : null;
    if (declaration && t.literalMembers.has(declaration.kind) && ts.isObjectLiteralExpression(declaration.parent)) {
      const object = declaration.parent;
      const holder = objectHolder(ts, object, { property: true });
      const container = this.definition.container;
      for (let up = object.parent; up && !ts.isSourceFile(up) && !found; up = up.parent) {
        if (ts.isCallExpression(up)) {
          const given = holder === container && isReturnedBy(ts, object, up.arguments[1]);
          found = given && mocks.some((mock) => mock.pos === up.pos && mock.end === up.end);
        } else if (ts.isVariableDeclaration(up) && ts.isIdentifier(up.name)) {
          const variable = up.name.text;
          const under = (part) => part.variable === variable && part.member === holder && part.as === container;
          found = mocks.some((mock) => (holder === container && mock.wholes.includes(variable)) || mock.parts.some(under));
        }
      }
    }
    this.standins.set(symbol, found);
    return found;
  }

  label(sf, nameNode, declaration) {
    return {
      file: sf.fileName,
      line: lineColumn(sf, nameNode.getStart(sf))[0],
      container: this.ts.isSourceFile(declaration) ? null : containerOf(this.ts, this.t, declaration),
      module: this.ts.isSourceFile(declaration),
    };
  }

  indexed(id, label) {
    const index = this.owners.length;
    this.owners.push(label);
    this.ownerIndex.set(id, index);
    return index;
  }

  async owner(entry, symbol) {
    const known = this.ownerIndex.get(symbol);
    if (known !== undefined) return known;
    let label = { outside: true };
    const handle = symbol.declarations.find((candidate) => this.projects.inRepository(candidate.path));
    const declaration = handle ? await handle.resolve(entry.project) : null;
    if (declaration) {
      const named = declaration.name && this.t.names.has(declaration.name.kind);
      label = this.label(declaration.getSourceFile(), named ? declaration.name : declaration, declaration);
    }
    return this.indexed(symbol, label);
  }

  // The owner that is a declaration the checker merged with the definition.
  apart(declared) {
    const id = placeKey(declared.key, declared.start);
    const known = this.ownerIndex.get(id);
    if (known !== undefined) return known;
    return this.indexed(id, { file: declared.file, line: declared.line, container: declared.container, module: false });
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

  // One file: every name spelled like the definition's, every name it has the
  // definition under, and the quoted names the references list holds.
  async file(key, sf, scan) {
    const { ts, t, definition } = this;
    const entry = this.projectFor(key);
    const isListed = (start) => this.listedAt(key, start) !== undefined;
    // The cap is on the names the references do not list: those could only be other definitions.
    const asked = [];
    const skipped = new Set();
    const ask = (start, node, alias) => {
      if (isListed(start)) asked.push({ start, node, alias });
      else if (this.budget > 0) {
        this.budget -= 1;
        asked.push({ start, node, alias });
      } else skipped.add(start);
    };
    const ordered = (nodes) => [...nodes].sort((a, b) => a[0] - b[0]);
    const names = ordered(scan.names);
    for (const [start, node] of names) ask(start, node, null);
    for (const [alias, scanned] of scan.aliases) {
      for (const [start, node] of ordered(scanned.names)) ask(start, node, alias);
    }
    for (const [start, node] of scan.mentions) {
      if (node !== null && isListed(start)) asked.push({ start, node, alias: null });
    }
    const symbols = asked.length > 0 ? await this.symbols(entry, asked.map((site) => site.node)) : [];
    const mocks = await this.mocking(entry, sf, scan.mocks);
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
        const judged = await this.judge(entry, key, start, node, symbols[i], listed);
        if (judged.state === "within") verdict = "proven";
        else if (judged.state === "touches") verdict = "several";
        else if (judged.state === "none") verdict = listed ? "unconfirmed" : "none";
        else if (judged.state === "apart") [verdict, owner] = ["other", this.apart(judged.declared)];
        else {
          const member = (judged.symbol.flags & MEMBER_FLAGS(ts)) !== 0;
          const covered = this.found.holders.some((holder) => holder.held.has(key));
          if (definition.member && member && (listed || !covered)) verdict = "override";
          else verdict = listed ? "unconfirmed" : "other";
          if (verdict !== "unconfirmed") {
            if (mocks.length > 0 && (await this.standsIn(entry, key, sf, judged.symbol, mocks))) verdict = "standin";
            owner = await this.owner(entry, judged.symbol);
          }
        }
      }
      verdicts.set(start, { verdict, owner, flags, caller: -1, site });
    }
    await this.agree(entry, key, asked, verdicts);
    if (this.request.callers) {
      for (const found of verdicts.values()) {
        if (found.verdict !== "proven" || !isCallee(ts, found.site.node)) continue;
        found.flags |= FLAG_CALL;
        found.caller = this.caller(sf, found.site.node);
      }
    }
    const position = (start) => lineColumn(sf, start);
    const row = (start) => {
      const found = verdicts.get(start);
      if (found === undefined) return [...position(start), "skipped", -1, isListed(start) ? FLAG_LISTED : 0, -1];
      return [...position(start), found.verdict, found.owner, found.flags, found.caller];
    };
    const out = {
      status: "ok",
      project: entry.config,
      names: names.map(([start]) => row(start)),
      others: [],
      aliases: [],
      mentions: [],
      comments: scan.comments,
      foreign: scan.foreign,
    };
    // A name the file has for something else (`import { list as rows } from "./other"`) is no alias.
    const TIED = new Set(["proven", "several", "disagree", "unconfirmed", "skipped", "error"]);
    for (const [alias, scanned] of scan.aliases) {
      const rows = ordered(scanned.names).map(([start]) => [...row(start), wellFormed(alias)]);
      if (!rows.some((found) => TIED.has(found[2]) || (found[4] & FLAG_LISTED) !== 0)) continue;
      out.others.push(...rows);
      out.aliases.push([wellFormed(alias), scanned.mentions.size + scanned.comments + scanned.foreign]);
    }
    for (const start of [...scan.mentions.keys()].sort((a, b) => a - b)) {
      out.mentions.push(verdicts.has(start) ? row(start) : [...position(start), "mention", -1, 0, -1]);
    }
    return out;
  }

  // A site is proven only when every project that holds the file says so: two projects may
  // resolve one import to two files. So the other projects are asked about the sites this one
  // proves, and about those it does not while a references list holds them.
  async agree(entry, key, asked, verdicts) {
    // A project's references list every plain site it resolves to the definition, so a site none
    // lists needs no second opinion, unless it is written with an escape: the references skip those.
    const escaped = (site) => site.node.end - site.start !== site.node.text.length;
    const settles = (site) => {
      const verdict = verdicts.get(site.start).verdict;
      return ["proven", "unconfirmed"].includes(verdict) || (["other", "none"].includes(verdict) && escaped(site));
    };
    const open = asked.filter(settles);
    if (open.length === 0) return;
    for (const other of this.projects.holding(key)) {
      if (other === entry) continue;
      this.clock.check();
      // The other project is asked with this project's nodes: the compiler finds a node by its file
      // and place, and fetching the file's tree a second time costs more than the question.
      const symbols = await this.symbols(other, open.map((site) => site.node));
      for (const [i, site] of open.entries()) {
        const found = verdicts.get(site.start);
        if (symbols === null) found.verdict = "error";
        if (!settles(site)) continue;
        const listed = (found.flags & FLAG_LISTED) !== 0;
        const within = (await this.judge(other, key, site.start, site.node, symbols[i], listed)).state === "within";
        if (within !== (found.verdict === "proven")) found.verdict = "disagree";
      }
    }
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
  const aliases = new Map();
  for (const [key, sites] of found.listed) {
    for (const site of sites.values()) {
      if (!site.named || site.text === request.name) continue;
      if (!aliases.has(key)) aliases.set(key, new Set());
      aliases.get(key).add(site.text);
    }
  }
  const files = new Map(request.files.map((file) => [projects.canonical(file), file]));
  for (const key of aliases.keys()) {
    if (!files.has(key)) files.set(key, found.listed.get(key).values().next().value.file);
  }
  const keys = [...files.keys()].sort();
  const classifier = new Classifier(ts, t, projects, request, definition, found, clock);
  const results = {};
  const scans = new Map();

  let done = 0;
  const step = (what) => {
    clock.doing = `${what}: ${done} of ${keys.length} files done`;
  };
  step("reading the files");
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
      step("reading the files");
      if (broken.has(key)) results[files.get(key)] = { status: "syntax_error" };
      else if (!trees[j]) results[files.get(key)] = { status: "no_project" };
      else scans.set(key, { sf: trees[j], scan: scanFile(ts, t, trees[j], request.name, aliases.get(key) || [], clock) });
    }
  }
  classifier.shared = await sharedBinding(ts, t, projects, classifier, definition, scans, request.name);
  done = 0;
  for (const key of keys) {
    done += 1;
    const read = scans.get(key);
    if (read === undefined) continue;
    step("asking whose each site is");
    clock.check();
    results[files.get(key)] = await classifier.file(key, read.sf, read.scan);
  }

  const engine = [];
  for (const sites of found.listed.values()) {
    for (const site of sites.values()) engine.push([site.file, site.line, site.column, site.text, site.named]);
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

// A request with `batch` asks for several definitions over the projects it opens once: each item
// holds what names one definition (`name`, `targets`, `files`, ...), and the rest is the request's.
// The response's `answers` are, in order, what each would answer alone; a batch the deadline stops
// has status `timeout` and the answers of the items before the one it stopped in.
function readBatch(request) {
  const { batch, ...shared } = request;
  if (batch === undefined) return null;
  if (!Array.isArray(batch) || batch.length === 0 || !batch.every((item) => item && typeof item === "object")) {
    throw new ProtocolError("batch must be a non-empty array of objects");
  }
  return batch.map((item) => readRequest({ ...shared, ...item }));
}

async function run(ts, request) {
  const batch = readBatch(request);
  const read = batch === null ? readRequest(request) : batch[0];
  const response = { protocol: request.protocol, mode: "nav", schema: NAV_SCHEMA };
  if (ts.navigationProblem) return { ...response, status: "unsupported", detail: ts.navigationProblem };
  const clock = new Clock(read.stopAt);
  const opened = await openProjects(ts, read.frontendRoot, read.configs);
  const answers = [];
  try {
    if (batch !== null) {
      for (const item of batch) answers.push(await answer(ts, item, opened, clock));
      return { ...response, typescript: ts.version, status: "ok", answers };
    }
    return { ...response, ...(await answer(ts, read, opened, clock)) };
  } catch (err) {
    if (err instanceof Stopped) {
      const done = batch === null ? {} : { answers };
      return { ...response, typescript: ts.version, status: "timeout", detail: err.message, ...done };
    }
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
