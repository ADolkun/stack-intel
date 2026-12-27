"use strict";
// Helpers shared by the TypeScript helper modes. CommonJS because the helper
// lives outside the frontend, whose package.json may set "type": "module".

const fs = require("fs");
const { LoadError, isResolvable, loadTypeScript: loadApi, wellFormed } = require("./tsapi.cjs");

// A request the helper refuses: helper.cjs exits 2 with {"protocol_error"}.
class ProtocolError extends Error {}

// Loads the TypeScript API from the package in `dir` (see tsapi.cjs). Checks
// package.json first so a STACK_INTEL_TYPESCRIPT_DIR pointing at the wrong package
// fails with a named error. This guards against mistakes, not against a hostile
// directory: the package's own code runs.
async function loadTypeScript(dir, options) {
  if (typeof dir !== "string" || dir === "") {
    throw new ProtocolError("typescript_dir must be a non-empty string");
  }
  try {
    return await loadApi(dir, options);
  } catch (err) {
    if (err instanceof LoadError) throw new ProtocolError(err.message);
    throw err;
  }
}

// Wrappers that do not change an expression's value for analysis purposes.
function isTransparent(ts, node) {
  return (
    !!node &&
    (ts.isParenthesizedExpression(node) ||
      ts.isAsExpression(node) ||
      ts.isSatisfiesExpression(node) ||
      ts.isNonNullExpression(node) ||
      ts.isTypeAssertionExpression(node))
  );
}

function unwrap(ts, expr) {
  let e = expr;
  while (isTransparent(ts, e)) e = e.expression;
  return e;
}

// The `name.member` a call names, as in `Object.assign`, `Object["assign"]` and `(Object).assign`; else null.
function calledMember(ts, call) {
  const callee = unwrap(ts, call.expression);
  let member = null;
  if (ts.isPropertyAccessExpression(callee)) member = callee.name.text;
  else if (ts.isElementAccessExpression(callee)) {
    const key = unwrap(ts, callee.argumentExpression);
    if (ts.isStringLiteralLike(key)) member = key.text;
  }
  const base = member === null ? null : unwrap(ts, callee.expression);
  return base && ts.isIdentifier(base) ? `${base.text}.${member}` : null;
}

// `Object.freeze(x)`, which gives `x` itself.
function isFreeze(ts, node) {
  return Boolean(node) && ts.isCallExpression(node) && node.arguments.length === 1 && calledMember(ts, node) === "Object.freeze";
}

// What `e` takes its value from when it is a choice, each { value, when: [[condition, whether it holds]] }: the
// branches of `? :`, `||` and `??`, the right of `=` and a comma, and either side of `&&`, its left being `falsy`: it is
// the value only where it chose against the right. Null for any other expression.
function choicesOf(ts, e) {
  const K = ts.SyntaxKind;
  if (ts.isConditionalExpression(e)) return [{ value: e.whenTrue, when: [[e.condition, true]] }, { value: e.whenFalse, when: [[e.condition, false]] }];
  if (!ts.isBinaryExpression(e)) return null;
  const op = e.operatorToken.kind;
  if (op === K.BarBarToken || op === K.QuestionQuestionToken) return [{ value: e.left, when: [] }, { value: e.right, when: [[e.left, false]] }];
  if (op === K.AmpersandAmpersandToken) return [{ value: e.right, when: [[e.left, true]] }, { value: e.left, when: [[e.left, false]], falsy: true }];
  return op === K.EqualsToken || op === K.CommaToken ? [{ value: e.right, when: [] }] : null;
}

// `unwrap` for a reader of values and object literals.
function unwrapValue(ts, expr) {
  let e = unwrap(ts, expr);
  while (isFreeze(ts, e)) e = unwrap(ts, e.arguments[0]);
  return e;
}

// The expressions `expr` may take its value from, down through wrappers and choices; else itself.
function valuesOf(ts, expr) {
  const e = unwrapValue(ts, expr);
  const choices = choicesOf(ts, e);
  return choices ? choices.filter((choice) => !choice.falsy).flatMap((choice) => valuesOf(ts, choice.value)) : [e];
}

// The outermost expression with the value of `node`: what `unwrapValue` reads back to it.
function wrappedValue(ts, node) {
  let c = node;
  while (isTransparent(ts, c.parent) || isFreeze(ts, c.parent)) c = c.parent;
  return c;
}

// Whether `parent` may have the value of its child `node`: what `valuesOf` leads down from, one step, and an `await`,
// which gives back a value that is no promise.
function givesValue(ts, parent, node) {
  if (isTransparent(ts, parent) || ts.isAwaitExpression(parent)) return true;
  if (isFreeze(ts, parent)) return parent.arguments[0] === node;
  return Boolean(choicesOf(ts, parent)?.some((choice) => !choice.falsy && choice.value === node));
}

const SURROGATE_RE = /[\uD800-\uDFFF]/;
const LF = 10;
const CR = 13;

// Line starts that break only at \r\n, \r and \n. TypeScript also breaks at
// U+2028 and U+2029, which editors, rg and Python's line counting do not, so
// one such character in a string would shift every later line number.
const lineStartCache = new WeakMap();

function lineStarts(sf) {
  let starts = lineStartCache.get(sf);
  if (starts === undefined) {
    starts = [0];
    const text = sf.text;
    for (let i = 0; i < text.length; i += 1) {
      const c = text.charCodeAt(i);
      if (c === LF) starts.push(i + 1);
      else if (c === CR) {
        if (text.charCodeAt(i + 1) === LF) i += 1;
        starts.push(i + 1);
      }
    }
    lineStartCache.set(sf, starts);
  }
  return starts;
}

// 0-based index of the line holding `pos`.
function lineIndex(sf, pos) {
  const starts = lineStarts(sf);
  let lo = 0;
  let hi = starts.length - 1;
  while (lo < hi) {
    const mid = (lo + hi + 1) >> 1;
    if (starts[mid] <= pos) lo = mid;
    else hi = mid - 1;
  }
  return lo;
}

// 1-based [line, column]; the column counts code points so it agrees with
// Python string indexing on the same line.
function lineColumn(sf, pos) {
  const index = lineIndex(sf, pos);
  const slice = sf.text.slice(lineStarts(sf)[index], pos);
  const width = SURROGATE_RE.test(slice) ? Array.from(slice).length : slice.length;
  return [index + 1, width + 1];
}

const LINE_END_RE = /(?:\r\n|\r|\n)$/;

// Text of 1-based `line` without its terminator; "" when out of range.
function lineText(sf, line) {
  const starts = lineStarts(sf);
  if (!Number.isInteger(line) || line < 1 || line > starts.length) return "";
  const end = line < starts.length ? starts[line] : sf.text.length;
  return sf.text.slice(starts[line - 1], end).replace(LINE_END_RE, "");
}

function scriptKindFor(ts, filePath) {
  const lower = filePath.toLowerCase();
  if (lower.endsWith(".tsx")) return ts.ScriptKind.TSX;
  if (lower.endsWith(".ts") || lower.endsWith(".mts") || lower.endsWith(".cts")) return ts.ScriptKind.TS;
  if (lower.endsWith(".jsx")) return ts.ScriptKind.JSX;
  if (lower.endsWith(".js") || lower.endsWith(".mjs") || lower.endsWith(".cjs")) return ts.ScriptKind.JS;
  throw new Error(`${filePath}: unsupported file extension`);
}

// The parent rule (docs/analysis.md, "Parent rule"): a function declaration
// or expression with a name, or an arrow/function expression that
// initializes a variable directly or as a direct call argument (through
// transparent wrappers).
function readmeFunctionName(ts, fn) {
  const node = readmeFunctionNode(ts, fn);
  return node === undefined ? undefined : node.text;
}

function readmeFunctionNode(ts, fn) {
  if ((ts.isFunctionDeclaration(fn) || ts.isFunctionExpression(fn)) && fn.name) return fn.name;
  if (ts.isArrowFunction(fn) || ts.isFunctionExpression(fn)) {
    let c = fn;
    let p = fn.parent;
    for (;;) {
      if (isTransparent(ts, p)) {
        c = p;
        p = p.parent;
        continue;
      }
      if (p && ts.isCallExpression(p) && p.arguments.includes(c)) {
        c = p;
        p = p.parent;
        continue;
      }
      break;
    }
    if (p && ts.isVariableDeclaration(p) && ts.isIdentifier(p.name) && p.initializer === c) return p.name;
  }
  return undefined;
}

// The parent rule, then method/accessor name, property-assignment name,
// class-field name, assignment target or "default" for `export default`.
function callerName(ts, fn) {
  const place = callerPlace(ts, fn);
  return place === undefined ? undefined : place.name;
}

// `callerName` and the node that declares it: the identifier, the property or
// method name; null for an assignment and for `export default`, which declare
// no name the checker can take as a definition.
function callerPlace(ts, fn) {
  const own = readmeFunctionNode(ts, fn);
  if (own !== undefined) return { name: own.text, node: own };
  if ((ts.isMethodDeclaration(fn) || ts.isGetAccessor(fn) || ts.isSetAccessor(fn)) && fn.name) {
    return { name: fn.name.getText(), node: fn.name };
  }
  if (ts.isArrowFunction(fn) || ts.isFunctionExpression(fn)) return assignedPlace(ts, fn);
  return undefined;
}

// The name a function expression is stored under, seen through wrappers and
// the calls it is an argument of: a property, a class field, an assignment
// target, or "default" for `export default`.
function assignedPlace(ts, fn) {
  let c = fn;
  let p = fn.parent;
  while (isTransparent(ts, p) || (p && ts.isCallExpression(p) && p.arguments.includes(c))) {
    c = p;
    p = p.parent;
  }
  if (!p) return undefined;
  if ((ts.isPropertyAssignment(p) || ts.isPropertyDeclaration(p)) && p.initializer === c) {
    return { name: p.name.getText(), node: p.name };
  }
  if (ts.isBinaryExpression(p) && p.operatorToken.kind === ts.SyntaxKind.EqualsToken && p.right === c) {
    return { name: p.left.getText(), node: null };
  }
  if (ts.isExportAssignment(p)) return { name: "default", node: null };
  return undefined;
}

function isComponentName(name) {
  return typeof name === "string" && /^[A-Z]/.test(name) && /[a-z]/.test(name);
}

// JSX directly in a function's `body`, not inside a nested function-like. A
// body that is itself a function (a curried arrow) belongs to that nested
// function, so it never counts. Iterative: deep JSX trees must not overflow
// the stack.
function containsJsxOutsideNestedFunctions(ts, body) {
  if (!body || ts.isFunctionLike(body)) return false;
  const stack = [body];
  while (stack.length > 0) {
    const node = stack.pop();
    if (ts.isJsxElement(node) || ts.isJsxSelfClosingElement(node) || ts.isJsxFragment(node)) return true;
    if (node !== body && ts.isFunctionLike(node)) continue;
    ts.forEachChild(node, (child) => {
      stack.push(child);
    });
  }
  return false;
}

// Puts the children of `node` on the walk's `stack`, the first one last, so that it is read first. `push` is one for
// the whole walk: an array for each node costs more than the walk.
function pushChildren(ts, node, stack, push) {
  let first = stack.length;
  ts.forEachChild(node, push);
  for (let last = stack.length - 1; first < last; first += 1, last -= 1) {
    const held = stack[first];
    stack[first] = stack[last];
    stack[last] = held;
  }
}

// Pre-order walk with an explicit stack, children in source order: the parser
// accepts nesting deeper than a recursive walk could follow on Node's default
// stack. `visit` returns false to skip a node's children.
function walkNodes(ts, root, visit) {
  const stack = [root];
  const push = (child) => {
    stack.push(child);
  };
  while (stack.length > 0) {
    const node = stack.pop();
    if (visit(node) !== false) pushChildren(ts, node, stack, push);
  }
}

// The identifiers of `sf` that read as one of `names`. Reading a node's text decodes it, so one is read only where the
// source it ends spells a name, or where it is written with a `\u` escape.
function identifiersNamed(ts, sf, names) {
  const text = sf.text;
  const list = [...names];
  const escapes = text.includes("\\u");
  if (!escapes && !list.some((name) => text.includes(name))) return [];
  const out = [];
  walkNodes(ts, sf, (node) => {
    const may = node.kind === ts.SyntaxKind.Identifier && (list.some((name) => text.startsWith(name, node.end - name.length)) || (escapes && endsInEscape(text, node)));
    if (may && names.has(node.text)) out.push(node);
    return true;
  });
  return out;
}

// Whether a backslash stands among the characters of a name that end `node`.
function endsInEscape(text, node) {
  for (let i = node.end - 1; i >= node.pos; i -= 1) {
    if (text[i] === "\\") return true;
    if (!/[\w${}\u0080-\uffff]/.test(text[i])) return false;
  }
  return false;
}

// The identifiers `root` is written with, itself included.
function identifiersIn(ts, root) {
  const out = [];
  walkNodes(ts, root, (node) => {
    if (ts.isIdentifier(node)) out.push(node);
    return true;
  });
  return out;
}

// walkNodes for a `visit` that may ask the compiler: a promise it returns is
// awaited before the walk goes on, so nodes are still visited one at a time
// and in the same order. A visitor that returns no promise for a node costs
// that node no trip through the event loop, which matters at a million nodes.
async function walkNodesAsync(ts, root, visit) {
  const stack = [root];
  const push = (child) => {
    stack.push(child);
  };
  while (stack.length > 0) {
    const node = stack.pop();
    let descend = visit(node);
    if (descend !== undefined && descend !== false && descend !== true) descend = await descend;
    if (descend !== false) pushChildren(ts, node, stack, push);
  }
}

// For a UTF-8 lead byte: [continuation bytes, smallest code point it may
// encode]; null for a byte that cannot start a sequence.
function utf8Lead(b) {
  if (b >= 0xc2 && b <= 0xdf) return [1, 0x80];
  if (b >= 0xe0 && b <= 0xef) return [2, 0x800];
  if (b >= 0xf0 && b <= 0xf4) return [3, 0x10000];
  return null;
}

// Length of the valid multi-byte sequence at `i`, or 0 when it is invalid.
function utf8SequenceLength(bytes, i) {
  const lead = utf8Lead(bytes[i]);
  if (lead === null) return 0;
  const [need, min] = lead;
  let cp = bytes[i] & (0x3f >> need);
  for (let k = 1; k <= need; k += 1) {
    const c = bytes[i + k];
    if (c === undefined || (c & 0xc0) !== 0x80) return 0;
    cp = (cp << 6) | (c & 0x3f);
  }
  if (cp < min || cp > 0x10ffff || (cp >= 0xd800 && cp <= 0xdfff)) return 0;
  return need + 1;
}

// Byte offset of the first invalid UTF-8 sequence, or -1.
function invalidUtf8Offset(bytes) {
  let i = 0;
  while (i < bytes.length) {
    const length = bytes[i] < 0x80 ? 1 : utf8SequenceLength(bytes, i);
    if (length === 0) return i;
    i += length;
  }
  return -1;
}

function hasUtf16Bom(bytes) {
  return bytes.length >= 2 && ((bytes[0] === 0xfe && bytes[1] === 0xff) || (bytes[0] === 0xff && bytes[1] === 0xfe));
}

const UTF8 = new TextDecoder("utf-8");

// UTF-16 text with a byte order mark, without the mark.
function decodeUtf16(bytes) {
  const little = bytes[0] === 0xff;
  // An odd trailing byte is dropped, as TypeScript's own reader did.
  const body = Buffer.from(bytes.subarray(2, bytes.length - ((bytes.length - 2) % 2)));
  if (!little) body.swap16();
  return body.toString("utf16le");
}

// The compiler client drops a mark that still opens the text while the compiler's positions count it, so a second
// byte order mark is read as the space it takes up.
const blankMarks = (text) => text.replace(/^\uFEFF+/, (marks) => " ".repeat(marks.length));

// The file's text as TypeScript reads it (UTF-8 with or without a BOM, UTF-16
// with a BOM), plus `decodeError` when bytes are not valid UTF-8: the decoder
// replaces them with U+FFFD, which would otherwise pass silently.
// `readError` is set (and `text` undefined) when the file cannot be read, and `rewritten` where the compiler, left
// to read the file itself, would not hold this text.
function readSourceText(filePath) {
  let bytes;
  try {
    bytes = fs.readFileSync(filePath);
  } catch (err) {
    return { text: undefined, readError: (err && err.message) || String(err), decodeError: null, rewritten: false };
  }
  const utf16 = hasUtf16Bom(bytes);
  const bad = utf16 ? -1 : invalidUtf8Offset(bytes);
  const decodeError = bad === -1 ? null : `byte ${bad} is not valid UTF-8; undecodable bytes were read as U+FFFD`;
  const decoded = utf16 ? decodeUtf16(bytes) : UTF8.decode(bytes);
  const blanked = blankMarks(decoded);
  // The compiler dies on a lone surrogate it is handed.
  const text = wellFormed(blanked);
  return { text, readError: null, decodeError, rewritten: decodeError !== null || blanked !== decoded };
}

// Only the validity check of readSourceText, for files TypeScript reads itself.
function utf8DecodeError(filePath) {
  let bytes;
  try {
    bytes = fs.readFileSync(filePath);
  } catch {
    return null; // the read failure is reported where TypeScript reads the file
  }
  if (hasUtf16Bom(bytes)) return null;
  const bad = invalidUtf8Offset(bytes);
  return bad === -1 ? null : `byte ${bad} is not valid UTF-8; undecodable bytes were read as U+FFFD`;
}

// At most `n` code points, cut without an ellipsis.
function truncate(s, n) {
  if (s.length <= n) return s;
  const points = Array.from(s);
  return points.length <= n ? s : points.slice(0, n).join("");
}

// An identifier's or string literal's text; null for anything else.
function nameText(ts, n) {
  return n && (ts.isIdentifier(n) || ts.isStringLiteral(n)) ? n.text : null;
}

// A class member's name as a config writes it: `request`, or `#request` for an ECMAScript private one.
function memberNameText(ts, n) {
  return n && ts.isPrivateIdentifier(n) ? n.text : nameText(ts, n);
}

// How far a reader of one value goes through its branches and names, or calls around a method; the walk over an init's
// copies has MAX_COPY_LINKS.
const MAX_COPY_HOPS = 8;
// The packages whose instances take a request as `(url, config)` as well as one object.
const URL_FIRST_PACKAGES = new Set(["axios", "ky"]);
// The members of an `instance` client that make a request, each to the method it
// sends; axios's `…Form` ones send a form body. `request` reads its method from
// its config object and is not listed.
const INSTANCE_VERBS = new Map([
  ...["get", "post", "put", "patch", "delete", "head", "options"].map((verb) => [verb, verb.toUpperCase()]),
  ...["post", "put", "patch"].map((verb) => [`${verb}Form`, verb.toUpperCase()]),
]);
const INSTANCE_REQUEST = "request";
// The member of an instance that a call names by a key nobody can read: `api[method](url)`. Written as the method it
// sends, since every reader takes a member's name for that.
const UNREAD_MEMBER = "unknown";
const URL_WRAPPERS = new Set(["URL", "Request", "String", "encodeURI"]);
// What a replacement of `fetch` does to its caller's method, worst last: the two above UNPROVEN are certain.
const [KEPT, UNPROVEN, FORCED, DROPPED] = [0, 1, 2, 3];
// A callee whose name may denote a client but whose declaration the checker
// cannot find: reported, never silently skipped.
const UNRESOLVED = Symbol("unresolved client");
// A computed property key the evaluator cannot read: it may be any name.
const UNKNOWN_KEY = Symbol("unknown key");

// The calls written in the function `fn`.
function callsInside(ts, fn) {
  const calls = [];
  walkNodes(ts, fn, (node) => {
    if (ts.isCallExpression(node)) calls.push(node);
    return true;
  });
  return calls;
}

// Source text quoted as Markdown code; a template literal is quoted already.
function codeSpan(text) {
  return text.startsWith("`") ? text : `\`${text}\``;
}

function isUndefinedValue(ts, expr) {
  return expr.kind === ts.SyntaxKind.VoidExpression || (ts.isIdentifier(expr) && expr.text === "undefined");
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

function isWithin(node, outer) {
  return node.getSourceFile() === outer.getSourceFile() && node.pos >= outer.pos && node.end <= outer.end;
}

// Whether a part of a URL that stands after another one only adds a query or a fragment to it.
function addsNoPath(part) {
  return /^[?#&]/.test(part?.text ?? "");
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

module.exports = {
  ProtocolError,
  loadTypeScript,
  isTransparent,
  unwrap,
  calledMember,
  isFreeze,
  choicesOf,
  unwrapValue,
  valuesOf,
  wrappedValue,
  givesValue,
  lineStarts,
  lineIndex,
  lineColumn,
  lineText,
  identifiersIn,
  identifiersNamed,
  walkNodes,
  walkNodesAsync,
  readSourceText,
  utf8DecodeError,
  scriptKindFor,
  wellFormed,
  isResolvable,
  readmeFunctionName,
  callerName,
  callerPlace,
  isComponentName,
  containsJsxOutsideNestedFunctions,
  truncate,
  nameText,
  memberNameText,
  MAX_COPY_HOPS,
  URL_FIRST_PACKAGES,
  INSTANCE_VERBS,
  INSTANCE_REQUEST,
  UNREAD_MEMBER,
  URL_WRAPPERS,
  UNRESOLVED,
  UNKNOWN_KEY,
  callsInside,
  codeSpan,
  isUndefinedValue,
  compress,
  isWithin,
  addsNoPath,
  isWriteTarget,
  parentThroughTransparent,
  KEPT,
  UNPROVEN,
  FORCED,
  DROPPED,
};
