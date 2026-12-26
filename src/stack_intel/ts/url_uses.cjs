"use strict";
// What a client of `routes` mode does with the URL it is given. The URL is followed to every place it goes, and each is
// a request the scan reads, a harmless use, or a use that is not read. A use that is not read changes nothing where a
// request of the client's own URL is made on every run that comes to it, so only the others are answered.

const {
  BUILTIN_FETCH,
  INSTANCE_REQUEST,
  INSTANCE_VERBS,
  PROBE_METHODS,
  STRING_TESTS,
  UNRESOLVED,
  calledMember,
  choicesOf,
  nameText,
  parentThroughTransparent,
  unwrapValue: unwrap,
  walkNodes,
} = require("./common.cjs");

// A member by one of these names reports the URL.
const REPORTS = new Set(["trace", "debug", "info", "log", "warn", "error"]);
// The parts of a URL that are not what it requests.
const URL_PARTS = new Set(["origin", "host", "hostname", "port", "protocol", "search", "searchParams", "hash", "length"]);
// These give back what they are handed, or a text made of it.
const PASSES_ON = new Set(["JSON.stringify", "String", "encodeURI", "encodeURIComponent", "decodeURI", "decodeURIComponent", "Object.assign", "Object.freeze", "Object.entries", "Object.values", "Object.keys", "Object.fromEntries", "Array.from", "Promise.resolve", "structuredClone"]);
const ONLY_TESTS = new Set(["Promise.reject", "Boolean", "Array.isArray"]);
const TESTS_ITS_ARGUMENT = new Set(["includes", "indexOf", "lastIndexOf", "startsWith", "endsWith", "test"]);
const URL_HOLDERS = new Set(["URL", "Request", "URLSearchParams"]);
const OWN_OBJECTS = new Set(["URL", "URLSearchParams", "Headers", "Request", "FormData"]);
const COLLECTIONS = new Set(["Map", "Set", "WeakMap", "WeakSet"]);
const STORAGE = new Set(["localStorage", "sessionStorage"]);
// A key looked up cannot be read back out of its collection; one stored there can, where the keys are listed.
const LOOKUPS = new Set(["get", "has", "delete", "getItem", "removeItem"]);
const STORES = new Set(["set", "add", "setItem"]);
// The members of a collection that give no key back.
const KEEPS_KEYS = new Set([...LOOKUPS, ...STORES, "clear", "size", "hasOwnProperty"]);
// What gives back or runs what a function written for it gives, and sends nothing of it.
const VALUE_METHODS = new Set(["then", "catch", "finally", "map", "flatMap", "filter", "reduce", "find", "findIndex", "sort", "some", "every", "forEach", "replace", "replaceAll", "from", "useMemo"]);
const FLOWS = ["sends", "own", "reads", "sure", "unread", "returns"];

class UrlUses {
  constructor(analyzer) {
    this.a = analyzer;
    this.ts = analyzer.ts;
    this.listed = new Map(); // a declaration or a storage's file -> whether its keys are listed
    this.sites = null; // name called or made with `new` -> the calls
    this.reset();
  }

  // Forgets what was read with the clients known until now.
  reset() {
    this.flows = new Map(); // helper spec -> what its function does with the URL
    this.unsettled = []; // [spec, its flows] still being worked out
    this.settling = false;
  }

  // What the client `spec` does with the URL its function `fn` takes as `url`, where `k` is its init:
  // { requests: [{ call, known, made, own, read, whole }], unread: [node], sure, returns }. `known` is the request
  // `call` is read as, null where the function is none of the program's; `made` what it does to the method, as initCopy
  // answers; `own` whether it is of the client's own URL. What a request made on every run covers is left out.
  async of(spec, fn, url, k) {
    const walk = { spec, fn, url, k, seen: new Set(), requests: [], unread: [], named: new Map(), handed: [], built: new Set(), returns: false };
    await this.walkBinding(url, walk);
    // Marked after the walk: the URL in a choice reaches such a request before the builder beside it does.
    for (const r of walk.requests) if (walk.built.has(r.call)) Object.assign(r, { own: r.passes ?? true, covers: false });
    const requests = [];
    for (const request of walk.requests) if (!(await this.isDroppedProbe(request, walk))) requests.push(request);
    const covering = requests.filter((r) => r.covers).map((r) => r.call);
    const covered = (node) => covering.some((call) => call !== node && this.runsWhenever(call, node, fn));
    for (const call of walk.handed) if (!requests.some((r) => r.read && r.own && this.isCallbackOf(r.call, call))) walk.unread.push(call);
    return {
      requests: requests.filter((r) => (r.read && r.own) || !covered(r.call)),
      unread: walk.unread.filter((node) => !covered(node)),
      named: walk.named,
      sure: covering.some((call) => this.runsWhenever(call, null, fn)),
      returns: walk.returns,
    };
  }

  // Whether the request is a preflight, which is no request of the method: in a helper any the helper does not return.
  async isDroppedProbe({ call, made }, walk) {
    if (walk.spec.helper) return made.sets.length === 1 && !made.sets[0].fill && PROBE_METHODS.has(made.sets[0].value) && !(await this.a.isReturned(call));
    return this.a.isPreflight(call, made, async () => walk.requests);
  }

  // Whether the request `r` is made on every run of `fn` that comes to `u`, or on every run where `u` is null. Where both
  // are in one function written in `fn`, on every run of that.
  runsWhenever(r, u, client) {
    const ts = this.ts;
    const fn = this.a.enclosingFunction(r);
    if (fn !== client && !(u && u.pos >= fn.pos && u.end <= fn.end)) return false;
    let use = u;
    for (let n = u; n && n !== fn; n = n.parent) if (ts.isFunctionLike(n)) use = n;
    const holds = (node) => (use ? node.pos <= use.pos && node.end >= use.end : node === fn);
    for (let at = r; !holds(at); at = at.parent) if (this.mayPass(at.parent, at, use, r)) return false;
    // A function declaration may be called from anywhere in its block.
    const from = use && ts.isFunctionDeclaration(use) ? use.parent.pos : (use ?? fn).pos;
    return from >= r.pos || !this.leavesBetween(fn, from, r);
  }

  // Whether a run that comes to `up` may go on without running its child `at`, which holds `r`; `use`, where the run is
  // also to come.
  mayPass(up, at, use, r) {
    const ts = this.ts;
    const K = ts.SyntaxKind;
    if (ts.isIfStatement(up)) return at !== up.expression;
    if (ts.isConditionalExpression(up)) return at !== up.condition;
    if (ts.isBinaryExpression(up)) {
      const skips = [K.AmpersandAmpersandToken, K.BarBarToken, K.QuestionQuestionToken, K.AmpersandAmpersandEqualsToken, K.BarBarEqualsToken, K.QuestionQuestionEqualsToken];
      return at === up.right && skips.includes(up.operatorToken.kind);
    }
    if (ts.isCaseOrDefaultClause(up) || ts.isCatchClause(up)) return true;
    if (ts.isForStatement(up)) return at === up.statement || at === up.incrementor;
    if (ts.isForOfStatement(up) || ts.isForInStatement(up) || ts.isWhileStatement(up) || ts.isDoStatement(up)) return at === up.statement;
    if ((ts.isBindingElement(up) || ts.isParameter(up)) && at === up.initializer) return true;
    // `a?.b(at)` and `a?.[at]`
    if ((ts.isCallExpression(up) || ts.isElementAccessExpression(up)) && ts.isOptionalChain(up)) return at !== up.expression;
    if (!ts.isTryStatement(up) || at !== up.tryBlock || !up.catchClause) return false;
    const caught = up.catchClause;
    if (use && use.pos >= caught.pos && use.end <= caught.end) return this.mayThrowBefore(at, r);
    return (!use || use.pos >= up.end) && !this.a.leaves(caught.block);
  }

  // Whether anything in the `try` block may throw before `r` is made, so that its `catch` runs without it.
  mayThrowBefore(block, r) {
    const ts = this.ts;
    let found = false;
    walkNodes(ts, block, (n) => {
      found ||= n.end <= r.pos && (ts.isCallExpression(n) || ts.isNewExpression(n) || ts.isAwaitExpression(n) || ts.isThrowStatement(n));
      return !found;
    });
    return found;
  }

  // Whether a statement between `from` and `r` may leave before `r` is reached.
  leavesBetween(fn, from, r) {
    const ts = this.ts;
    let left = false;
    walkNodes(ts, fn, (n) => {
      if (n !== fn && ts.isFunctionLike(n)) return false;
      if (n.end > from && n.end <= r.pos) {
        if (ts.isReturnStatement(n) || ts.isThrowStatement(n)) left = true;
        else if (ts.isBreakStatement(n) || ts.isContinueStatement(n)) left ||= this.jumpsOver(n, r);
      }
      return !left;
    });
    return left;
  }

  // Whether a `break` or `continue` leaves what holds `r`.
  jumpsOver(jump, r) {
    const ts = this.ts;
    let target = jump.parent;
    while (target.parent) {
      const stops = jump.label
        ? ts.isLabeledStatement(target) && target.label.text === jump.label.text
        : ts.isIterationStatement(target, false) || (ts.isBreakStatement(jump) && ts.isSwitchStatement(target));
      if (stops) break;
      target = target.parent;
    }
    return target.pos <= r.pos && target.end >= r.end;
  }

  isCallbackOf(node, call) {
    let inFunction = false;
    for (let at = node; at.parent; at = at.parent) {
      inFunction ||= this.ts.isFunctionLike(at);
      if (at.parent === call) return inFunction && call.arguments.includes(at);
    }
    return false;
  }

  async walkBinding(declaration, walk) {
    const { name } = declaration;
    if (this.ts.isIdentifier(name)) return this.walkName(declaration, walk);
    for (const element of name.elements) if (element.name) await this.walkBinding(element, walk);
  }

  async walkName(decl, walk) {
    if (walk.seen.has(decl)) return;
    walk.seen.add(decl);
    for (const ref of await this.a.refsOf(decl, walk.fn)) {
      if (!this.mayBeUrl(ref, decl, walk)) continue;
      let next = ref;
      while (next) next = await this.walkUp(next, walk);
    }
  }

  // Of `arguments` and of a client's `...args`, one element by number is the URL.
  mayBeUrl(ref, decl, walk) {
    const ts = this.ts;
    const whole = ref.text === "arguments" && decl.name.text !== "arguments";
    if (whole && (decl !== walk.url || this.ownerOfArguments(ref) !== walk.fn)) return false;
    const rest = decl === walk.url && decl.dotDotDotToken && !walk.spec.helper;
    if (!whole && !rest) return true;
    const access = ref.parent;
    if (!ts.isElementAccessExpression(access) || access.expression !== ref || !ts.isNumericLiteral(access.argumentExpression)) return true;
    return Number(access.argumentExpression.text) === (whole ? walk.spec.urlArg : 0);
  }

  ownerOfArguments(node) {
    let owner = this.a.enclosingFunction(node);
    while (owner && this.ts.isArrowFunction(owner)) owner = this.a.enclosingFunction(owner);
    return owner;
  }

  // Follows `node`, whose value may hold the URL, one step: the node that holds it next, or null where it ends.
  async walkUp(node, walk) {
    const ts = this.ts;
    const { node: at, parent: up } = parentThroughTransparent(ts, node);
    if (this.goesOn(at, up)) return up;
    if (this.endsIn(at, up)) return null;
    if (ts.isBinaryExpression(up)) return this.walkOperand(at, up, walk);
    if (ts.isPropertyAccessExpression(up)) return this.walkMember(up, walk);
    if (ts.isElementAccessExpression(up)) return at === up.argumentExpression ? this.walkKey(up, walk) : up;
    if (ts.isReturnStatement(up) || (ts.isArrowFunction(up) && up.body === at)) return this.walkReturned(up, walk);
    if (ts.isCallExpression(up)) return at === up.expression ? this.unread(up, walk) : this.walkArgument(up, at, walk);
    if (ts.isSpreadElement(up) && ts.isCallExpression(up.parent)) return this.walkSpread(up.parent, up.expression, walk);
    if (ts.isNewExpression(up)) return this.walkConstructed(at, up, walk);
    if ((ts.isVariableDeclaration(up) || ts.isBindingElement(up) || ts.isParameter(up)) && at === up.initializer) {
      // Of the names taken from `...args`, the first is the URL.
      const fromArgs = walk.url.dotDotDotToken && !walk.spec.helper && ts.isArrayBindingPattern(up.name) && ts.isIdentifier(at) && (await this.a.declsOf(at))[0] === walk.url;
      const bound = fromArgs ? up.name.elements[0] : up;
      if (bound?.name) await this.walkBinding(bound, walk);
      return null;
    }
    if (ts.isForOfStatement(up) && at === up.expression) {
      if (ts.isVariableDeclarationList(up.initializer)) for (const each of up.initializer.declarations) await this.walkBinding(each, walk);
      else await this.walkAssigned(up.initializer, up, walk);
      return null;
    }
    return this.unread(up, walk);
  }

  // `named`: where a helper `node` calls uses the URL.
  unread(node, walk, named = null) {
    if (named) walk.named.set(node, named);
    walk.unread.push(node);
    return null;
  }

  // Whether the value of `up` may hold what its part `at` does.
  goesOn(at, up) {
    const ts = this.ts;
    if (ts.isConditionalExpression(up)) return at !== up.condition;
    if (ts.isSpreadElement(up)) return !ts.isCallExpression(up.parent) && !ts.isNewExpression(up.parent);
    return (
      ts.isAwaitExpression(up) || ts.isObjectLiteralExpression(up) || ts.isArrayLiteralExpression(up) || ts.isTemplateExpression(up) || ts.isTemplateSpan(up) ||
      ts.isPropertyAssignment(up) || ts.isShorthandPropertyAssignment(up) || ts.isSpreadAssignment(up) || ts.isComputedPropertyName(up)
    );
  }

  // Whether `up` only tests `at`, discards it or throws it.
  endsIn(at, up) {
    const ts = this.ts;
    if (ts.isForOfStatement(up)) return false;
    if (ts.isConditionalExpression(up)) return at === up.condition;
    return (
      ts.isExpressionStatement(up) || ts.isThrowStatement(up) || ts.isTypeOfExpression(up) || ts.isVoidExpression(up) || ts.isDeleteExpression(up) ||
      ts.isPrefixUnaryExpression(up) || ts.isPostfixUnaryExpression(up) || ts.isIfStatement(up) || ts.isSwitchStatement(up) || ts.isCaseClause(up) ||
      ts.isWhileStatement(up) || ts.isDoStatement(up) || ts.isForStatement(up) || ts.isForInStatement(up)
    );
  }

  async walkOperand(at, up, walk) {
    const K = this.ts.SyntaxKind;
    const op = up.operatorToken.kind;
    if ([K.PlusToken, K.BarBarToken, K.QuestionQuestionToken].includes(op)) return up;
    if (op === K.AmpersandAmpersandToken || op === K.CommaToken) return at === up.right ? up : null;
    const assigns = [K.EqualsToken, K.PlusEqualsToken, K.BarBarEqualsToken, K.QuestionQuestionEqualsToken, K.AmpersandAmpersandEqualsToken];
    // Else compared or counted.
    if (!assigns.includes(op)) return null;
    if (at === up.left) return op === K.EqualsToken ? null : up;
    await this.walkAssigned(up.left, up, walk);
    return up;
  }

  // The value is put into `target`: what the client declares is followed, anything else is not read.
  async walkAssigned(target, use, walk) {
    const ts = this.ts;
    const left = unwrap(ts, target);
    if (ts.isArrayLiteralExpression(left) || ts.isObjectLiteralExpression(left)) {
      const names = [];
      walkNodes(ts, left, (n) => {
        if (ts.isIdentifier(n)) names.push(n);
        return true;
      });
      for (const name of names) await this.walkHeld(name, false, use, walk);
      return null;
    }
    let root = left;
    while (ts.isPropertyAccessExpression(root) || ts.isElementAccessExpression(root)) root = unwrap(ts, root.expression);
    return this.walkHeld(root, root !== left, use, walk);
  }

  // Follows the variable `name` of the client, which the value is put in, or with `member` in a member of.
  async walkHeld(name, member, use, walk) {
    const ts = this.ts;
    const d = ts.isIdentifier(name) ? (await this.a.declsOf(name))[0] : null;
    const declared = d && (ts.isVariableDeclaration(d) || ts.isBindingElement(d) || ts.isParameter(d)) && d.pos >= walk.fn.pos && d.end <= walk.fn.end;
    if (!declared || (member && !(await this.isOwnObject(d)))) return this.unread(use, walk);
    await this.walkBinding(d, walk);
    return null;
  }

  // Whether the variable `d` only holds objects written or made where it is declared and assigned.
  async isOwnObject(d) {
    const ts = this.ts;
    if (!ts.isVariableDeclaration(d) || !ts.isIdentifier(d.name) || !d.initializer) return false;
    const values = [d.initializer, ...(await this.a.assignmentsOf(d)).map((write) => write.value)];
    return values.every((value) => {
      const made = value && unwrap(ts, value);
      if (!made) return false;
      if (ts.isObjectLiteralExpression(made) || ts.isArrayLiteralExpression(made)) return true;
      return ts.isNewExpression(made) && ts.isIdentifier(made.expression) && OWN_OBJECTS.has(made.expression.text);
    });
  }

  // `x[url]`
  async walkKey(access, walk) {
    const ts = this.ts;
    const { node, parent } = parentThroughTransparent(ts, access);
    const K = ts.SyntaxKind;
    const written =
      (ts.isBinaryExpression(parent) && parent.left === node && parent.operatorToken.kind >= K.FirstAssignment && parent.operatorToken.kind <= K.LastAssignment) ||
      ((ts.isPrefixUnaryExpression(parent) || ts.isPostfixUnaryExpression(parent)) && [K.PlusPlusToken, K.MinusMinusToken].includes(parent.operator));
    if (!written) return null;
    const store = await this.declaredName(access.expression);
    if (!store || ts.isParameter(store.decl) || (await this.listsKeys(store.decl, store.name))) return this.unread(parent, walk);
    return null;
  }

  // { decl, name } of what `expr` reads by a name or a member.
  async declaredName(expr) {
    const ts = this.ts;
    const e = unwrap(ts, expr);
    const name = ts.isIdentifier(e) ? e : ts.isPropertyAccessExpression(e) ? e.name : null;
    const decl = name && (await this.a.declsOf(name))[0];
    return decl ? { decl, name: name.text } : null;
  }

  // Whether the keys of the collection `decl`, or of the storage `name`, are read back out of it.
  async listsKeys(decl, name) {
    if (!this.listed.has(decl)) this.listed.set(decl, new Map());
    const byName = this.listed.get(decl);
    if (!byName.has(name)) byName.set(name, await this.readListsKeys(decl, name));
    return byName.get(name);
  }

  async readListsKeys(decl, name) {
    const ts = this.ts;
    const storage = STORAGE.has(name) && ts.isSourceFile(decl);
    // Another module may list what this one exports.
    const statement = ts.isVariableDeclaration(decl) && decl.parent.parent;
    if (statement && ts.isVariableStatement(statement) && statement.modifiers?.some((m) => m.kind === ts.SyntaxKind.ExportKeyword)) return true;
    const ids = [];
    walkNodes(ts, decl.getSourceFile(), (n) => {
      if (ts.isIdentifier(n) && n.text === name) ids.push(n);
      return true;
    });
    for (const id of ids) {
      const up = id.parent;
      // Taken out of its holder or exported under its name, whatever that declares for the checker.
      if (ts.isExportSpecifier(up) || (ts.isBindingElement(up) && ts.isObjectBindingPattern(up.parent))) return true;
      const access = ts.isPropertyAccessExpression(up) && up.name === id;
      if (!this.keepsKeys(access ? up : id) && (storage || (await this.a.declsOf(id))[0] === decl)) return true;
    }
    return false;
  }

  // Whether the use `node` of a collection gives no key of it back: it declares or fills it, looks a key up, stores one
  // or tests it. Any other may read them under another name.
  keepsKeys(node) {
    const ts = this.ts;
    const { node: at, parent: up } = parentThroughTransparent(ts, node);
    if ((ts.isVariableDeclaration(up) || ts.isPropertyDeclaration(up) || ts.isPropertyAssignment(up)) && up.name === at) return true;
    if (ts.isBinaryExpression(up)) {
      const K = ts.SyntaxKind;
      return (up.left === at && up.operatorToken.kind === K.EqualsToken) || up.operatorToken.kind === K.InKeyword;
    }
    if (ts.isElementAccessExpression(up)) return up.expression === at;
    if (ts.isPropertyAccessExpression(up)) return up.expression === at && KEEPS_KEYS.has(up.name.text);
    if (ts.isCallExpression(up)) return this.isConsole(unwrap(ts, up.expression));
    return ts.isTypeOfExpression(up) || ts.isPrefixUnaryExpression(up) || ts.isIfStatement(up);
  }

  // The collection or web storage `expr` holds, as listsKeys takes it; null for anything else.
  async collectionOf(expr) {
    const ts = this.ts;
    const e = unwrap(ts, expr);
    const global = ts.isPropertyAccessExpression(e) && ts.isIdentifier(e.expression) && e.expression.text === "window" ? e.name : e;
    if (ts.isIdentifier(global) && STORAGE.has(global.text) && !this.a.isBound(global)) return { decl: e.getSourceFile(), name: global.text };
    const held = await this.declaredName(e);
    if (!held) return null;
    const values = await this.a.valuesHeld(held.decl);
    const collects = (value) => {
      const made = unwrap(ts, value);
      return ts.isNewExpression(made) && ts.isIdentifier(made.expression) && COLLECTIONS.has(made.expression.text);
    };
    return values.length > 0 && values.every(collects) ? held : null;
  }

  async walkMember(access, walk) {
    const ts = this.ts;
    const { node, parent } = parentThroughTransparent(ts, access);
    if (ts.isCallExpression(parent) && parent.expression === node) return this.walkMethod(parent, access.name.text, walk);
    return URL_PARTS.has(access.name.text) ? null : access;
  }

  // A method called on what holds the URL: its value holds it, and so may what a function written for it takes.
  async walkMethod(call, name, walk) {
    const ts = this.ts;
    // A method of the program may send what its object holds.
    if (await this.a.helperOf(call)) return this.unread(call, walk);
    if (STRING_TESTS.has(name) || name === "test") return null;
    for (const arg of call.arguments) {
      const given = unwrap(ts, arg);
      if (ts.isArrowFunction(given) || ts.isFunctionExpression(given)) for (const param of given.parameters) await this.walkBinding(param, walk);
      else if ((ts.isIdentifier(given) || ts.isPropertyAccessExpression(given)) && (await this.a.helperNamed({ expression: given }))) return this.unread(call, walk);
    }
    return call;
  }

  async walkReturned(up, walk) {
    const ts = this.ts;
    const fn = ts.isArrowFunction(up) ? up : this.a.enclosingFunction(up);
    if (fn === walk.fn) {
      walk.returns = true;
      return null;
    }
    return this.walkClosure(fn, walk);
  }

  // What a function inside the client returns goes where it is called from.
  async walkClosure(closure, walk) {
    const ts = this.ts;
    const { node, parent } = parentThroughTransparent(ts, closure);
    // Handed to a call or called where it is written, the call may give it back, and one handed it may also send it.
    if (ts.isCallExpression(parent)) {
      const callee = unwrap(ts, parent.expression);
      const value = VALUE_METHODS.has(this.a.calleeName(callee)?.text);
      if (parent.arguments.includes(node) && !value && !this.isConsole(callee)) this.unread(parent, walk);
      return parent;
    }
    const declared = ts.isFunctionDeclaration(closure) ? closure : ts.isVariableDeclaration(parent) && parent.initializer === node ? parent : null;
    if (!declared?.name || !ts.isIdentifier(declared.name)) return this.unread(parent, walk);
    if (walk.seen.has(closure)) return null;
    walk.seen.add(closure);
    for (const ref of await this.a.refsOf(declared, walk.fn)) {
      const use = parentThroughTransparent(ts, ref);
      let next = use.parent;
      if (!ts.isCallExpression(next) || next.expression !== use.node) this.unread(next, walk);
      else while (next) next = await this.walkUp(next, walk);
    }
    return null;
  }

  async walkConstructed(at, made, walk) {
    const ts = this.ts;
    if (at === made.expression || !ts.isIdentifier(made.expression)) return this.unread(made, walk);
    const name = made.expression.text;
    if (URL_HOLDERS.has(name)) return made;
    return this.isThrown(made) ? null : this.unread(made, walk);
  }

  // An `Error`, or what is thrown.
  isThrown(made) {
    const ts = this.ts;
    return /(Error|Exception)$/.test(nameText(ts, made.expression) ?? "") || ts.isThrowStatement(parentThroughTransparent(ts, made).parent);
  }

  isConsole(callee) {
    const ts = this.ts;
    const base = ts.isPropertyAccessExpression(callee) || ts.isElementAccessExpression(callee) ? unwrap(ts, callee.expression) : null;
    return Boolean(base) && ts.isIdentifier(base) && base.text === "console" && !this.a.isBound(base);
  }

  // The value is the argument `at` of `call`: the node that holds it next, or null where it ends.
  async walkArgument(call, at, walk) {
    const ts = this.ts;
    const a = this.a;
    const callee = unwrap(ts, call.expression);
    const member = ts.isPropertyAccessExpression(callee) ? callee.name.text : null;
    if (this.isConsole(callee)) return null;
    const written = ts.isIdentifier(callee) ? callee.text : calledMember(ts, call);
    if (ONLY_TESTS.has(written)) return null;
    if (PASSES_ON.has(written) && !(await a.helperOf(call))) return this.walkPassedOn(call, at, written, walk);
    if (await this.isAppliedArguments(call, at)) {
      if (await this.mayWriteArguments("arguments", walk)) return this.unread(call, walk);
      walk.requests.push({ call, known: { spec: BUILTIN_FETCH, verb: null, call }, made: { holders: [], sets: [] }, own: true, read: true, covers: true, whole: true });
      return null;
    }
    const configured = await a.knownClientCall(call);
    if (!configured || configured.spec === UNRESOLVED) {
      const helper = (await a.helperOf(call)) ?? (await this.madeFunction(call));
      if (helper) return this.walkHelper(call, helper, at, walk);
      if (REPORTS.has(member)) return null;
      const index = call.arguments.indexOf(at);
      // A replacement in a string; `location.replace(url)` takes one argument.
      if (member === "concat" || member === "exec" || (/^replace(All)?$/.test(member) && index === 1 && call.arguments.length === 2)) return call;
      if (TESTS_ITS_ARGUMENT.has(member)) return null;
      if (index === 0 && (LOOKUPS.has(member) || STORES.has(member))) {
        const store = await this.collectionOf(callee.expression);
        if (store) return LOOKUPS.has(member) || !(await this.listsKeys(store.decl, store.name)) ? null : this.unread(call, walk);
      }
    }
    const request = await this.requestRead(call);
    if (request) return this.walkRequest(call, request, at, walk);
    if (!(await this.isOpaque(callee))) return this.unread(call, walk);
    return (await this.buildsUrl(call, walk)) ? call : this.walkOutside(call, at, walk);
  }

  // Whether a function the program does not declare only builds a URL, as `urlJoin(base, url)`: it is no verb, is handed
  // neither the init nor a method or body, and what it gives is requested, and else only reported. `walk.built` takes those requests, whose
  // URL is taken for the client's, though not for sure enough to cover another use of it.
  async buildsUrl(call, walk) {
    const a = this.a;
    const callee = unwrap(this.ts, call.expression);
    if (this.ts.isPropertyAccessExpression(callee) && INSTANCE_VERBS.has(callee.name.text)) return false;
    for (const arg of call.arguments) {
      if (await a.initCopy(arg, walk.k, "method")) return false;
      const found = await a.objectLiteralOf(arg, new Map(), 0);
      for (const name of found ? ["method", "body"] : []) if ((await a.literalProperty(found.object, name, found.env)).value) return false;
    }
    const requests = await this.requestsOf(call, walk);
    for (const request of requests ?? []) walk.built.add(request);
    return requests !== null && requests.length > 0;
  }

  // The requests that take `node` as their URL, directly or through a `const`, a template, a sum, `new URL` or a choice
  // with the URL itself; none where it is only reported, null where anything else is done with it.
  async requestsOf(node, walk) {
    const ts = this.ts;
    if (await this.isReported(node, walk)) return [];
    const { node: at, parent: up } = parentThroughTransparent(ts, node);
    const other = this.otherChoice(at, up);
    if (other) return (await this.isTheUrl(other, walk)) ? this.requestsOf(up, walk) : null;
    if (ts.isTemplateSpan(up)) return this.requestsOf(up.parent, walk);
    if (ts.isBinaryExpression(up) && up.operatorToken.kind === ts.SyntaxKind.PlusToken) return this.requestsOf(up, walk);
    if (ts.isNewExpression(up)) return nameText(ts, up.expression) === "URL" && up.arguments?.[0] === at ? this.requestsOf(up, walk) : null;
    if (ts.isVariableDeclaration(up)) {
      if (!ts.isIdentifier(up.name) || !this.a.isConstDeclaration(up)) return null;
      const requests = [];
      for (const ref of await this.a.refsOf(up, walk.fn)) {
        const found = await this.requestsOf(ref, walk);
        if (!found) return null;
        requests.push(...found);
      }
      return requests;
    }
    if (ts.isShorthandPropertyAssignment(up) || (ts.isPropertyAssignment(up) && up.initializer === at)) {
      const object = parentThroughTransparent(ts, up.parent);
      return ts.isCallExpression(object.parent) ? this.requestAt(object.parent, object.node, up.name.text, walk) : null;
    }
    return ts.isCallExpression(up) && at !== up.expression ? this.requestAt(up, at, null, walk) : null;
  }

  // What `up` may give instead of its branch `at`.
  otherChoice(at, up) {
    const ts = this.ts;
    if (ts.isConditionalExpression(up)) {
      if (at === up.condition) return null;
      return at === up.whenTrue ? up.whenFalse : up.whenTrue;
    }
    const choices = [ts.SyntaxKind.BarBarToken, ts.SyntaxKind.QuestionQuestionToken];
    if (!ts.isBinaryExpression(up) || !choices.includes(up.operatorToken.kind)) return null;
    return at === up.left ? up.right : up.left;
  }

  async isTheUrl(expr, walk) {
    const e = unwrap(this.ts, expr);
    return this.ts.isIdentifier(e) && (await this.a.declsOf(e))[0] === walk.url;
  }

  // Whether `node`, or what is made of it, is only reported: `console`, a logger's member, an `Error`, what is thrown,
  // or a helper of the program that does no more with it than a harmless use.
  async isReported(node, walk) {
    const ts = this.ts;
    const a = this.a;
    const { node: at, parent: up } = parentThroughTransparent(ts, node);
    if (ts.isAwaitExpression(up)) return false;
    if (this.goesOn(at, up) || (ts.isBinaryExpression(up) && up.operatorToken.kind === ts.SyntaxKind.PlusToken)) return this.isReported(up, walk);
    if (ts.isThrowStatement(up)) return true;
    if (ts.isNewExpression(up)) return at !== up.expression && !URL_HOLDERS.has(nameText(ts, up.expression)) && this.isThrown(up);
    if (!ts.isCallExpression(up) || at === up.expression) return false;
    const callee = unwrap(ts, up.expression);
    if (this.isConsole(callee)) return true;
    if (PASSES_ON.has(ts.isIdentifier(callee) ? callee.text : calledMember(ts, up)) && !(await a.helperOf(up))) return this.isReported(up, walk);
    const configured = await a.knownClientCall(up);
    if (configured && configured.spec !== UNRESOLVED) return false;
    const helper = (await a.helperOf(up)) ?? (await this.madeFunction(up));
    if (!helper) return ts.isPropertyAccessExpression(callee) && REPORTS.has(callee.name.text);
    const read = await this.helperReading(up, helper, up.arguments.indexOf(at), walk);
    return Boolean(read) && !read.flows.sends && !read.flows.unread && !read.flows.returns;
  }

  // [call] where `call` requests what it takes at `at`, or at the `property` of the config there.
  async requestAt(call, at, property, walk) {
    const a = this.a;
    const index = call.arguments.indexOf(at);
    const callee = unwrap(this.ts, call.expression);
    const configured = await a.knownClientCall(call);
    if (!configured || configured.spec === UNRESOLVED) {
      const helper = (await a.helperOf(call)) ?? (await this.madeFunction(call));
      if (helper) {
        const read = property === null && (await this.helperReading(call, helper, index, walk));
        return read && read.flows.sends && read.flows.reads && !read.flows.unread && !read.flows.returns ? [call] : null;
      }
    }
    const request = await this.requestRead(call);
    if (!request) {
      const beacon = property === null && index === 0 && this.ts.isPropertyAccessExpression(callee) && callee.name.text === "sendBeacon";
      return beacon && (await this.isOpaque(callee)) ? [call] : null;
    }
    const config = this.configAt(request);
    if (request.call !== call || index !== (config ?? this.urlAt(request.spec))) return null;
    const named = config === null ? null : (request.spec.urlProperty ?? "url");
    return property === named ? [call] : null;
  }

  async requestRead(call) {
    let request = await this.a.requestIn(call);
    if (!request || request.spec === UNRESOLVED) request = await this.a.packageRequest(call);
    return request && request.spec !== UNRESOLVED ? request : null;
  }

  urlAt(spec) {
    if (spec.kind === "instance") return 0;
    return spec.kind === "options" ? spec.optionsArg : spec.urlArg;
  }

  // The argument that is the config object naming the URL, null where the URL is an argument itself.
  configAt({ spec, verb }) {
    if (spec.kind === "options") return spec.optionsArg;
    return spec.kind === "instance" && verb === INSTANCE_REQUEST ? 0 : null;
  }

  async walkPassedOn(call, at, written, walk) {
    const target = call.arguments[0];
    if (written === "Object.assign" && target !== at && this.ts.isIdentifier(unwrap(this.ts, target))) {
      await this.walkHeld(unwrap(this.ts, target), true, call, walk);
    }
    return call;
  }

  // `fetch.apply(this, arguments)`
  async isAppliedArguments(call, at) {
    const via = this.a.functionMethodOf(unwrap(this.ts, call.expression));
    if (via?.method !== "apply" || call.arguments[1] !== at || !this.ts.isIdentifier(at) || at.text !== "arguments") return false;
    return Boolean(await this.a.fetchIn(via.target));
  }

  // Whether a write or a call may reach what `all`, the client's `...args` or `arguments`, holds beside the URL.
  async mayWriteArguments(all, walk) {
    const ts = this.ts;
    const rest = all !== "arguments";
    const refs = [];
    walkNodes(ts, walk.fn, (n) => {
      if (ts.isIdentifier(n) && n.text === all && !(ts.isParameter(n.parent) && n.parent.name === n)) refs.push(n);
      return true;
    });
    const urlAt = rest ? 0 : walk.spec.urlArg;
    for (const ref of refs) if (await this.mayWrite(ref, urlAt, walk)) return true;
    return false;
  }

  // Whether what `node` reads may be written through it; `urlAt`, the element that is the URL, where `node` is all of
  // the arguments.
  async mayWrite(node, urlAt, walk) {
    const ts = this.ts;
    const K = ts.SyntaxKind;
    let { node: at, parent: up } = parentThroughTransparent(ts, node);
    if (ts.isElementAccessExpression(up) && up.expression === at && ts.isNumericLiteral(up.argumentExpression) && Number(up.argumentExpression.text) === urlAt) return false;
    while ((ts.isPropertyAccessExpression(up) || ts.isElementAccessExpression(up)) && up.expression === at) ({ node: at, parent: up } = parentThroughTransparent(ts, up));
    if (ts.isCallExpression(up)) {
      const callee = unwrap(ts, up.expression);
      if (at === up.expression) return !STRING_TESTS.has(callee.name?.text);
      return !this.isConsole(callee) && calledMember(ts, up) !== "JSON.stringify" && !(await this.isAppliedArguments(up, at)) && !(await this.requestRead(up));
    }
    // A spread hands the arguments on; what takes them is walked.
    if (ts.isSpreadElement(up) || ts.isSpreadAssignment(up)) return false;
    if (ts.isDeleteExpression(up)) return true;
    if (ts.isPrefixUnaryExpression(up) || ts.isPostfixUnaryExpression(up)) return [K.PlusPlusToken, K.MinusMinusToken].includes(up.operator);
    if (ts.isBinaryExpression(up)) {
      const kind = up.operatorToken.kind;
      if (kind >= K.FirstAssignment && kind <= K.LastAssignment) return true;
      // `args[1] || {}` is still what the caller gave.
      return [K.BarBarToken, K.QuestionQuestionToken, K.AmpersandAmpersandToken].includes(kind) && (await this.mayWrite(up, null, walk));
    }
    const looped = ts.isForOfStatement(up) && up.expression === at && ts.isVariableDeclarationList(up.initializer) ? up.initializer.declarations[0] : null;
    const declared = ts.isVariableDeclaration(up) && up.initializer === at ? up : looped;
    if (declared) {
      const pattern = ts.isArrayBindingPattern(declared.name) && at === node;
      const names = ts.isIdentifier(declared.name) ? [declared] : declared.name.elements.filter((e, i) => e.name && !(pattern && i === urlAt));
      for (const name of names) {
        if (!ts.isIdentifier(name.name)) return true;
        for (const ref of await this.a.refsOf(name, walk.fn)) if (ref.text === name.name.text && (await this.mayWrite(ref, null, walk))) return true;
      }
      return false;
    }
    return this.goesOn(at, up) ? await this.mayWrite(up, null, walk) : false;
  }

  // The request `known` reads `call` as, which takes the URL at its URL argument; elsewhere it is sent as data.
  async walkRequest(call, known, at, walk) {
    const a = this.a;
    const { spec } = known;
    const index = call.arguments.indexOf(at);
    if (known.call === call && index !== this.urlAt(spec)) {
      return call.arguments.slice(0, index).some((arg) => this.ts.isSpreadElement(arg)) ? this.unread(call, walk) : null;
    }
    if (!(await a.requestUrl(known.call, spec, known.verb)) && !(await this.configNamesUrl(known, walk))) return this.unread(call, walk);
    const made = await this.judgedInit(known, walk);
    if (!made) return this.unread(call, walk);
    const own = await a.requestsOwnUrl(known.call, known, walk.url, walk.spec);
    // Another request that only reports the URL.
    if (!own && (await a.requestsInQuery(known.call, known, walk.url))) return null;
    walk.requests.push({ call, known, made, own, read: true, covers: own && spec !== walk.spec });
    return null;
  }

  // Whether the object `known` is configured by names the URL, where a spread after it may name another.
  async configNamesUrl(known, walk) {
    const a = this.a;
    const { call, spec } = known;
    const at = this.configAt(known);
    const found = at !== null && call.arguments[at] && (await a.objectLiteralOf(call.arguments[at], new Map(), 0));
    const named = found && (await a.literalProperty(found.object, spec.urlProperty ?? "url", found.env)).value;
    return Boolean(named) && (await a.namesParam(named, walk.url));
  }

  // What the request `known` does to the method of the client's init; null where the init it takes is none of the
  // caller's, written out or made from the caller's.
  async judgedInit(known, walk) {
    const a = this.a;
    const { spec, k } = walk;
    const none = { holders: [], sets: [] };
    const arg = a.initArgument(known.call, known.spec, known.verb);
    if (arg && (await this.isRestElement(arg, walk))) return (await this.mayWriteArguments(walk.url.name.text, walk)) ? null : none;
    if (known.spec.kind === "options" && known.spec.methodProperty === null) return none;
    const made = (await a.initUseOfCall(known.call, known, k, spec)) ?? (await a.boundedInit(() => a.newInit(known.call, known, arg, k, "method"), () => null));
    if (made) return made;
    return arg ? this.madeInit(arg, walk) : null;
  }

  // The init `value` is where initCopy does not say: what a function outside the program makes of the caller's, a member
  // that holds a copy of it, or an object `Object.assign` fills with it.
  async madeInit(value, walk) {
    if (await this.isMadeOutside(value, walk)) return { holders: [], sets: [] };
    return (await this.heldMember(value, walk)) ?? (await this.filledObject(value, walk));
  }

  // `req.init` of `const req = { init: { ...init } }` or of what a helper builds so, and of `ref.current = init`, where
  // nothing else reaches that member before it is sent.
  async heldMember(value, walk) {
    const ts = this.ts;
    const a = this.a;
    const e = a.unawaited(value);
    const object = ts.isPropertyAccessExpression(e) && unwrap(ts, e.expression);
    const d = object && ts.isIdentifier(object) ? (await a.declsOf(object))[0] : null;
    if (!d || !ts.isVariableDeclaration(d) || !a.isConstDeclaration(d) || !d.initializer) return null;
    let made = null;
    for (const ref of await this.refsBefore(d, e, walk)) {
      const { node, parent } = parentThroughTransparent(ts, ref);
      if (this.isLogged(node, parent)) continue;
      if (!ts.isPropertyAccessExpression(parent) || parent.expression !== node) return null;
      if (parent.name.text !== e.name.text) continue;
      const { node: to, parent: up } = parentThroughTransparent(ts, parent);
      if (this.isLogged(to, up)) continue;
      const written = ts.isBinaryExpression(up) && up.left === to && up.operatorToken.kind === ts.SyntaxKind.EqualsToken && this.runsFirst(up, e);
      made = written ? await a.initCopy(up.right, walk.k, "method") : null;
      if (!made) return null;
    }
    if (made) return made;
    let literal = unwrap(ts, d.initializer);
    let param = walk.k;
    let given = null;
    if (ts.isCallExpression(literal)) {
      const helper = await a.helperOf(literal);
      if (helper?.returns.length !== 1) return null;
      for (const [i, arg] of literal.arguments.entries()) {
        param = helper.fn.parameters[i];
        given = param && (await a.initCopy(arg, walk.k, "method"));
        if (given) break;
      }
      if (!given) return null;
      literal = unwrap(ts, helper.returns[0]);
    }
    if (!ts.isObjectLiteralExpression(literal)) return null;
    const member = (await a.literalProperty(literal, e.name.text)).value;
    const copy = member && (await a.initCopy(member, param, "method"));
    if (!copy || !given) return copy || null;
    // The object the helper builds is new at each call: what writes another call's is nothing here.
    return { holders: given.holders, sets: [...given.sets, ...copy.sets] };
  }

  // `const o = {}; Object.assign(o, init)` is `{ ...init }` where nothing else reaches `o` before it is sent.
  async filledObject(value, walk) {
    const ts = this.ts;
    const a = this.a;
    const e = a.unawaited(value);
    const d = ts.isIdentifier(e) ? (await a.declsOf(e))[0] : null;
    if (!d || !ts.isVariableDeclaration(d) || !a.isConstDeclaration(d) || !d.initializer || !ts.isObjectLiteralExpression(unwrap(ts, d.initializer))) return null;
    const items = a.initItems(unwrap(ts, d.initializer));
    for (const ref of await this.refsBefore(d, e, walk)) {
      const { node, parent } = parentThroughTransparent(ts, ref);
      if (this.isLogged(node, parent)) continue;
      const fills = ts.isCallExpression(parent) && a.isObjectAssign(parent) && parent.arguments[0] === node && this.runsFirst(parent, e);
      if (!fills) return null;
      items.push(...a.assignItems({ arguments: parent.arguments.slice(1) }));
    }
    return a.copiedInit(items, walk.k, "method", 0, new Set());
  }

  async refsBefore(d, use, walk) {
    const refs = await this.a.refsOf(d, walk.fn);
    return refs.filter((ref) => ref !== d.name && ref.text === d.name.text && ref.end <= use.pos);
  }

  isLogged(node, parent) {
    return this.ts.isCallExpression(parent) && parent.expression !== node && this.isConsole(unwrap(this.ts, parent.expression));
  }

  // Whether the statement `write` is, is done on every run before `use`: one of a block around it, ending before it.
  runsFirst(write, use) {
    const statement = write.parent;
    if (!this.ts.isExpressionStatement(statement) || statement.end > use.pos) return false;
    return statement.parent.pos <= use.pos && use.end <= statement.parent.end;
  }

  // Whether `value` is what a function outside the program makes of the caller's init, handed it or a copy, or a member
  // of that: nothing else that is not read is trusted.
  async isMadeOutside(value, walk, seen = new Set()) {
    const ts = this.ts;
    let e = this.a.unawaited(value);
    while (ts.isPropertyAccessExpression(e) || ts.isElementAccessExpression(e)) e = this.a.unawaited(e.expression);
    if (ts.isIdentifier(e)) {
      const d = (await this.a.declsOf(e))[0];
      let holder = d;
      while (holder && ts.isBindingElement(holder)) holder = holder.parent.parent;
      if (!holder || seen.has(d) || !ts.isVariableDeclaration(holder) || !this.a.isConstDeclaration(holder) || !holder.initializer) return false;
      seen.add(d);
      return this.isMadeOutside(holder.initializer, walk, seen);
    }
    if (!ts.isCallExpression(e) || (await this.a.helperOf(e)) || !(await this.isOpaque(unwrap(ts, e.expression)))) return false;
    for (const arg of e.arguments) if (await this.a.initCopy(arg, walk.k, "method")) return true;
    return false;
  }

  // `args[1]` of a client that takes `...args`, or the name `const [u, o] = args` gives it, where its init stands.
  async isRestElement(arg, walk) {
    const ts = this.ts;
    const e = unwrap(ts, arg);
    const { url, spec } = walk;
    if (!url.dotDotDotToken || spec.initArg === null) return false;
    const at = spec.initArg - spec.urlArg;
    const isArgs = async (node) => ts.isIdentifier(node) && (await this.a.declsOf(node))[0] === url;
    if (ts.isElementAccessExpression(e)) return ts.isNumericLiteral(e.argumentExpression) && Number(e.argumentExpression.text) === at && (await isArgs(unwrap(ts, e.expression)));
    const d = ts.isIdentifier(e) ? (await this.a.declsOf(e))[0] : null;
    if (!d || !ts.isBindingElement(d) || !ts.isArrayBindingPattern(d.parent) || d.parent.elements.indexOf(d) !== at) return false;
    const holder = d.parent.parent;
    return ts.isVariableDeclaration(holder) && this.a.isConstDeclaration(holder) && Boolean(holder.initializer) && (await isArgs(unwrap(ts, holder.initializer)));
  }

  // A function the program does not declare is handed the URL.
  async walkOutside(call, at, walk) {
    const ts = this.ts;
    const a = this.a;
    const callee = unwrap(ts, call.expression);
    const member = ts.isPropertyAccessExpression(callee) ? callee.name.text : null;
    const ownUrl = () => a.requestsOwnUrl(call, { spec: BUILTIN_FETCH, verb: null }, walk.url, walk.spec);
    const sends = (method) => ({ holders: [], sets: [a.setAt(call, method, false)] });
    if (member === "sendBeacon") {
      const isOwn = await ownUrl();
      walk.requests.push({ call, known: null, made: sends("POST"), own: isOwn, read: true, covers: isOwn });
      return null;
    }
    const made = INSTANCE_VERBS.has(member) ? sends(INSTANCE_VERBS.get(member)) : await this.handedObject(call, at, walk);
    if (made) walk.requests.push({ call, known: null, made, own: await ownUrl(), read: false, covers: false });
    else if (call.arguments.some((arg) => this.holdsFunction(arg)) && (await this.isKeyedHook(call, at))) walk.handed.push(call);
    else if (walk.k.pos < 0 && call.arguments.length === 1 && !(await a.objectLiteralOf(at, new Map(), 0)) && (await ownUrl())) walk.requests.push({ call, known: null, made: { holders: [], sets: [a.droppedAt(call, true)] }, own: true, read: false, covers: false });
    else this.unread(call, walk);
    return null;
  }

  holdsFunction(expr) {
    let found = false;
    walkNodes(this.ts, expr, (n) => {
      found ||= this.ts.isArrowFunction(n) || this.ts.isFunctionExpression(n) || this.ts.isMethodDeclaration(n);
      return !found;
    });
    return found;
  }

  // `useSWR(url, () => fetch(url))`: a hook keyed by the URL it is handed first, whose function is the request. A call
  // that names a method sends by itself, and any other function may request only on failure.
  async isKeyedHook(call, at) {
    const callee = unwrap(this.ts, call.expression);
    const name = this.a.calleeName(callee)?.text ?? "";
    if (!/^use[A-Z]/.test(name) || call.arguments[0] !== at) return false;
    for (const arg of call.arguments) {
      const found = await this.a.objectLiteralOf(arg, new Map(), 0);
      for (const name of found ? ["method", "type"] : []) if ((await this.a.literalProperty(found.object, name, found.env)).value) return false;
    }
    return true;
  }

  // The init an outside function is handed beside the URL: the caller's, a copy of it or one object written there, also
  // one object that names both, as `request({ url, method })`.
  async handedObject(call, at, walk) {
    const ts = this.ts;
    const a = this.a;
    const others = call.arguments.filter((arg) => arg !== at);
    for (const arg of others) if (await this.handsASender(arg)) return null;
    for (const arg of others) {
      const copy = await a.initCopy(arg, walk.k, "method");
      if (copy) return copy;
    }
    const written = (object) => a.boundedInit(() => a.writtenInit(object, walk.k, { property: "method", named: "method" }, 0), () => null);
    const only = others.length === 1 ? unwrap(ts, others[0]) : null;
    // jQuery names the method `type`.
    if (only && ts.isObjectLiteralExpression(only)) return only.properties.some((p) => p.name?.text === "type") ? null : written(others[0]);
    const whole = unwrap(ts, at);
    if (others.length > 0 || !ts.isObjectLiteralExpression(whole)) return null;
    const names = new Map(whole.properties.map((p) => [p.name?.text, p]));
    let spreads = false;
    for (const p of whole.properties) if (ts.isSpreadAssignment(p)) spreads ||= Boolean(await a.initCopy(p.expression, walk.k, "method"));
    return names.has("url") && (names.has("method") || spreads) ? written(whole) : null;
  }

  // Whether the function `callee` names, or its `member`, is none of the program's: a package's, a global, what every
  // call gives a parameter, or a `const` or field that holds only that.
  async isOpaque(callee, seen = new Set(), member = null) {
    const ts = this.ts;
    const access = ts.isPropertyAccessExpression(callee);
    const name = access ? callee.name : callee;
    if (!ts.isIdentifier(name)) return false;
    const d = (await this.a.declsOf(name))[0];
    const typed = d && (d.kind === ts.SyntaxKind.PropertySignature || d.kind === ts.SyntaxKind.MethodSignature);
    // A member the program declares no function for is what its holder is given.
    if (access && (!d || (typed && !d.getSourceFile().isDeclarationFile))) return this.isOutsideValue(callee.expression, seen, name.text);
    if (!d) return true;
    if (seen.has(d)) return false;
    seen.add(d);
    if (d.getSourceFile().isDeclarationFile) return true;
    if (ts.isImportSpecifier(d) || ts.isImportClause(d) || ts.isNamespaceImport(d)) return true;
    if (ts.isParameter(d)) return this.isGivenOutside(d, d, member, seen);
    if (ts.isBindingElement(d)) {
      let holder = d;
      while (ts.isBindingElement(holder)) holder = holder.parent.parent;
      if (ts.isParameter(holder)) return this.isGivenOutside(holder, d, member, seen);
      // `const { fetch: f } = resolveDeps(deps)`: the member, of what the helper returns, says what `f` is.
      const taken = d.parent.parent === holder && ts.isObjectBindingPattern(d.parent) ? nameText(ts, d.propertyName ?? d.name) : null;
      return this.a.isConstDeclaration(holder) && Boolean(holder.initializer) && (await this.isOutsideValue(holder.initializer, seen, taken ?? member));
    }
    if (ts.isVariableDeclaration(d)) return this.a.isConstDeclaration(d) && Boolean(d.initializer) && (await this.isOutsideValue(d.initializer, seen, member));
    if (ts.isFunctionLike(d) || ts.isClassLike(d)) return false;
    const values = await this.a.valuesHeld(d);
    for (const value of values) if (!(await this.isOutsideValue(value, new Set(seen), member))) return false;
    return values.length > 0;
  }

  // Whether `value`, or its `member`, is none of the program's.
  async isOutsideValue(value, seen, member = null) {
    const ts = this.ts;
    const made = this.a.unawaited(value);
    const choices = choicesOf(ts, made);
    if (choices) {
      for (const choice of choices) if (!(await this.isOutsideValue(choice.value, seen, member))) return false;
      return true;
    }
    if (ts.isObjectLiteralExpression(made) && member !== null) {
      const given = (await this.a.literalProperty(made, member)).value;
      if (given) return this.isOutsideValue(given, seen);
      // Nothing is there to call where every property is written with another name.
      return made.properties.every((p) => p.name && (ts.isIdentifier(p.name) || ts.isStringLiteralLike(p.name)) && p.name.text !== member);
    }
    if (ts.isCallExpression(made) || ts.isNewExpression(made)) {
      // `await import('node-fetch')`
      if (made.expression.kind === ts.SyntaxKind.ImportKeyword) return ts.isStringLiteralLike(made.arguments[0]) && !made.arguments[0].text.startsWith(".");
      const helper = ts.isCallExpression(made) ? await this.a.helperOf(made) : null;
      if (!helper) return this.isOpaque(unwrap(ts, made.expression), seen);
      if (member === null || helper.returns.length === 0) return false;
      for (const returned of helper.returns) if (!(await this.isOutsideValue(returned, seen, member))) return false;
      return true;
    }
    return (ts.isIdentifier(made) || ts.isPropertyAccessExpression(made)) && (await this.isOpaque(made, seen, member));
  }

  // Whether each value the program gives the parameter `param`, of which `element` is read, is none of its own. A
  // function handed to outside code is given its values there.
  async isGivenOutside(param, element, member, seen) {
    const ts = this.ts;
    const fn = param.parent;
    const { node, parent } = parentThroughTransparent(ts, fn);
    if (ts.isCallExpression(parent) && parent.arguments.includes(node) && !(await this.a.helperOf(parent)) && (await this.isOpaque(unwrap(ts, parent.expression), new Set(seen)))) return true;
    const key = element !== param && ts.isObjectBindingPattern(element.parent) ? nameText(ts, element.propertyName ?? element.name) : null;
    const values = await this.valuesGiven(param);
    if (!values) return false;
    for (const value of values.values) {
      let given = value;
      let wanted = member;
      if (key !== null) {
        const literal = unwrap(ts, value);
        if (ts.isObjectLiteralExpression(literal) && !(await this.a.literalProperty(literal, key)).value) given = element.initializer;
        else wanted = key;
      }
      // A verb sends by its name, whoever declares it.
      const verb = given && ts.isPropertyAccessExpression(unwrap(ts, given)) && INSTANCE_VERBS.has(unwrap(ts, given).name.text);
      if (!given || verb || !(await this.isOutsideValue(given, new Set(seen), wanted))) return false;
    }
    // A member of what every call leaves out is not there.
    return values.values.length > 0 || (member !== null && values.called);
  }

  // What the program's calls of the function of `param` pass for it, and its default where one passes none, and whether
  // any call was found; null where a spread hides what is passed.
  async valuesGiven(param) {
    const ts = this.ts;
    const fn = param.parent;
    const owner = ts.isConstructorDeclaration(fn) ? fn.parent : fn;
    const holder = parentThroughTransparent(ts, owner).parent;
    const name = owner.name ?? (ts.isVariableDeclaration(holder) || ts.isPropertyAssignment(holder) ? holder.name : null);
    const index = fn.parameters.indexOf(param);
    const values = [];
    let called = false;
    for (const site of name && ts.isIdentifier(name) ? this.sitesNamed(name.text) : []) {
      const target = this.a.calleeName(unwrap(ts, site.expression));
      const d = target && (await this.a.declsOf(target))[0];
      if (!d || (d !== owner && this.a.functionOfDecl(d) !== fn)) continue;
      const args = site.arguments ?? [];
      if (args.slice(0, index + 1).some((arg) => ts.isSpreadElement(arg))) return null;
      called = true;
      values.push(args[index] ?? param.initializer);
    }
    if (values.length === 0) values.push(param.initializer);
    return { values: values.filter(Boolean), called };
  }

  sitesNamed(name) {
    const ts = this.ts;
    if (!this.sites) {
      this.sites = new Map();
      for (const { sf, isTest } of this.a.sources) {
        if (isTest) continue;
        walkNodes(ts, sf, (node) => {
          const target = (ts.isCallExpression(node) || ts.isNewExpression(node)) && this.a.calleeName(unwrap(ts, node.expression));
          if (target) {
            if (!this.sites.has(target.text)) this.sites.set(target.text, []);
            this.sites.get(target.text).push(node);
          }
          return true;
        });
      }
    }
    return this.sites.get(name) ?? [];
  }

  // Whether `arg` is or holds a function of the program that takes what it is handed, or a verb: outside code given it
  // may send with it.
  async handsASender(arg) {
    const ts = this.ts;
    const e = this.a.unawaited(arg);
    if (ts.isArrowFunction(e) || ts.isFunctionExpression(e)) return e.parameters.length > 0;
    if (ts.isObjectLiteralExpression(e)) {
      for (const p of e.properties) {
        if (ts.isMethodDeclaration(p) && p.parameters.length > 0) return true;
        const value = ts.isShorthandPropertyAssignment(p) ? p.name : ts.isPropertyAssignment(p) ? p.initializer : null;
        if (value && (await this.handsASender(value))) return true;
      }
      return false;
    }
    if (ts.isArrayLiteralExpression(e)) {
      for (const each of e.elements) if (await this.handsASender(each)) return true;
      return false;
    }
    if (ts.isPropertyAccessExpression(e) && INSTANCE_VERBS.has(e.name.text)) return true;
    const name = ts.isIdentifier(e) ? e : ts.isPropertyAccessExpression(e) ? e.name : null;
    const d = name && (await this.a.declsOf(name))[0];
    const fn = d && !d.getSourceFile().isDeclarationFile && this.a.functionOfDecl(d);
    return Boolean(fn) && Boolean(ts.bodyOf(fn)) && fn.parameters.length > 0;
  }

  // The function `call` calls through a `const`, or a name taken out of one, that holds what a maker of one `return` or
  // `useCallback` gave.
  async madeFunction(call) {
    const ts = this.ts;
    const a = this.a;
    const callee = unwrap(ts, call.expression);
    const d = ts.isIdentifier(callee) ? (await a.declsOf(callee))[0] : null;
    const taken = d && ts.isBindingElement(d) && ts.isObjectBindingPattern(d.parent) && !d.dotDotDotToken;
    const holder = taken ? d.parent.parent : d;
    if (!holder || !ts.isVariableDeclaration(holder) || !a.isConstDeclaration(holder) || !holder.initializer) return null;
    let returned = await this.memoized(a.unawaited(holder.initializer));
    if (ts.isCallExpression(returned)) {
      const maker = await a.helperOf(returned);
      if (maker?.returns.length !== 1) return null;
      returned = await this.memoized(unwrap(ts, maker.returns[0]));
    }
    if (taken) {
      if (!ts.isObjectLiteralExpression(returned) || returned.properties.some((p) => ts.isSpreadAssignment(p))) return null;
      const value = (await a.literalProperty(returned, nameText(ts, d.propertyName ?? d.name))).value;
      if (!value) return null;
      returned = await this.memoized(unwrap(ts, value));
    }
    let fn = null;
    if (ts.isArrowFunction(returned) || ts.isFunctionExpression(returned)) fn = returned;
    else if (ts.isIdentifier(returned)) fn = a.functionOfDecl((await a.declsOf(returned))[0]);
    return fn && ts.bodyOf(fn) ? { fn, returns: a.returnsOf(fn) } : null;
  }

  // The function `useCallback(f, deps)` keeps, else `value`.
  async memoized(value) {
    const ts = this.ts;
    const kept = ts.isCallExpression(value) && this.a.calleeName(unwrap(ts, value.expression))?.text === "useCallback";
    return kept && value.arguments[0] ? unwrap(ts, value.arguments[0]) : value;
  }

  // A function of the program is handed the URL: what it does with it is read as a client of its own.
  async walkHelper(call, helper, at, walk) {
    const ts = this.ts;
    const index = call.arguments.indexOf(at);
    if (call.arguments.slice(0, index).some((arg) => ts.isSpreadElement(arg))) return this.unread(call, walk);
    const urlArg = this.parameterAt(helper.fn, index);
    // An argument no parameter takes can only be read through `arguments`.
    if (urlArg >= helper.fn.parameters.length) return (await this.a.handedArguments(helper.fn)) ? this.unread(call, walk) : null;
    const value = await this.a.constValue(at);
    if (this.a.isMadeRequest(value)) return this.walkMadeRequest(call, value, helper.fn, urlArg, walk);
    const { initAt, spec, flows } = await this.helperReading(call, helper, index, walk);
    if (flows.sends) {
      const made = await this.handedInit(call, helper.fn, initAt, walk);
      if (!made) return this.unread(call, walk);
      const own = flows.own && (await this.a.requestsOwnUrl(call, { spec, verb: null }, walk.url, walk.spec));
      this.addHelper(walk, call, helper.fn, spec, flows, { made, own, passes: flows.own });
    } else if (flows.unread) this.unread(call, walk, flows.at);
    return flows.returns ? call : null;
  }

  parameterAt(fn, index) {
    const rest = fn.parameters.at(-1)?.dotDotDotToken ? fn.parameters.length - 1 : -1;
    return rest >= 0 && index > rest ? rest : index;
  }

  // What the helper does with its argument `index`, read as a client of its own; null where no parameter takes it.
  async helperReading(call, helper, index, walk) {
    const urlArg = this.parameterAt(helper.fn, index);
    if (urlArg >= helper.fn.parameters.length) return null;
    const initAt = await this.initParameter(call, helper.fn, index, walk);
    const spec = this.a.helperClient(helper.fn, urlArg, initAt, walk.spec);
    return { initAt, spec, flows: await this.flowsOf(spec) };
  }

  // `send(new Request(url, o))` requests what the `Request` is made of, where the helper only hands it to `fetch`.
  async walkMadeRequest(call, value, fn, at, walk) {
    const a = this.a;
    const shape = await a.helperShape(fn, at, walk.spec.basePath, new Map());
    const asGiven = shape && !shape.unread && !shape.forwards && shape.inits.size === 0 && shape.methods.size === 1 && shape.methods.has("GET");
    if (!asGiven || !(await a.isUnshadowed(value.expression))) return this.unread(call, walk);
    return this.walkRequest(call, { spec: BUILTIN_FETCH, verb: null, nameNode: null, call: value }, value.arguments[0], walk);
  }

  addHelper(walk, call, fn, spec, flows, request) {
    const covers = request.own && flows.reads && flows.sure && fn !== walk.fn;
    walk.requests.push({ call, known: { spec, verb: null, nameNode: null, call }, read: flows.reads, covers, ...request });
  }

  // The argument of `call` that the helper `fn` takes its init from: the caller's or a copy, else an object written
  // there, else what a function makes of the caller's; with the URL alone, the parameter beside it, for its default.
  async initParameter(call, fn, index, walk) {
    const ts = this.ts;
    const a = this.a;
    const others = [...call.arguments.entries()].filter(([at]) => at !== index);
    for (const [at, arg] of others) if (await a.initCopy(arg, walk.k, "method")) return at;
    for (const [at, arg] of others) if (await a.objectLiteralOf(arg, new Map(), 0)) return at;
    for (const [at, arg] of others) if (ts.isCallExpression(a.unawaited(arg)) && (await a.namesParam(arg, walk.k))) return at;
    const beside = index === 0 ? 1 : 0;
    const bare = others.length === 0 || others.some(([at, arg]) => at === beside && a.givesNothing(arg));
    return bare && fn.parameters.length > 1 ? beside : null;
  }

  // What handing the parameter `initAt` of the helper `fn` its argument does to the method, as initCopy answers.
  async handedInit(call, fn, initAt, walk) {
    const a = this.a;
    const none = { holders: [], sets: [] };
    // Handed no init, what the helper sends without one is read in the helper.
    if (initAt === null) return none;
    const param = fn.parameters[initAt];
    const arg = call.arguments[initAt];
    if (!arg || a.givesNothing(arg)) {
      // Of helpers that pass on to one another, the default furthest out that reaches the request is the init.
      const initDefault = (await a.requestIn(call))?.initDefault ?? param?.initializer;
      const own = initDefault && (await a.defaultInit(initDefault, walk.k, "method"));
      return own?.sets.length > 0 ? own : { holders: own?.holders ?? [], sets: [a.droppedAt(call, true)] };
    }
    // `send(url, { init })`: the init is a member, not the helper's init.
    if (a.wraps(arg, walk.k)) return null;
    const made = (await a.initCopy(arg, walk.k, "method")) ?? (await a.boundedInit(() => a.writtenInit(arg, walk.k, { property: "method", named: "method" }, 0), () => null));
    if (made) return made;
    return this.madeInit(arg, walk);
  }

  // `send(...arguments)` and `fetch(...args)` hand on all the client was given; any other spread is not read.
  async walkSpread(call, spread, walk) {
    const ts = this.ts;
    const a = this.a;
    const callee = unwrap(ts, call.expression);
    const member = ts.isPropertyAccessExpression(callee) ? callee.name.text : null;
    if (member !== null && ts.isIdentifier(callee.expression) && callee.expression.text === "console") return null;
    const given = unwrap(ts, spread);
    const whole = call.arguments.length === 1 && ts.isIdentifier(given) && (given.text === "arguments" || (await a.declsOf(given))[0] === walk.url);
    if (!whole) return this.unread(call, walk);
    const rest = given.text !== "arguments";
    if (await this.mayWriteArguments(given.text, walk)) return this.unread(call, walk);
    const configured = await a.knownClientCall(call);
    const helper = configured ? null : ((await a.helperOf(call)) ?? (await this.madeFunction(call)));
    if (helper) return this.walkForwarded(call, helper, rest, walk);
    if (REPORTS.has(member)) return null;
    const known = (await a.requestIn(call)) ?? (await a.packageRequest(call));
    const none = { holders: [], sets: [] };
    if (known && known.spec !== UNRESOLVED) {
      const verb = known.verb !== INSTANCE_REQUEST && INSTANCE_VERBS.get(known.verb);
      const made = verb ? { holders: [], sets: [a.setAt(call, verb, false)] } : none;
      walk.requests.push({ call, known, made, own: true, read: true, covers: known.spec !== walk.spec, whole: true });
    } else if (await this.isOpaque(callee)) walk.requests.push({ call, known: null, made: none, own: true, read: false, covers: false });
    else this.unread(call, walk);
    return null;
  }

  async walkForwarded(call, helper, rest, walk) {
    const { spec } = walk;
    const urlArg = rest ? 0 : spec.urlArg;
    const initArg = rest && spec.initArg !== null ? spec.initArg - spec.urlArg : spec.initArg;
    if (!helper.fn.parameters[urlArg]) return this.unread(call, walk);
    const forwarded = this.a.helperClient(helper.fn, urlArg, initArg, spec);
    const flows = await this.flowsOf(forwarded);
    if (flows.sends) this.addHelper(walk, call, helper.fn, forwarded, flows, { made: { holders: [], sets: [] }, own: flows.own, whole: true });
    else if (flows.unread) this.unread(call, walk, flows.at);
    return flows.returns ? call : null;
  }

  // What the helper of `spec` does with the URL. Helpers may hand it to one another, so these are least fixpoints over
  // them: a circle is read again until nothing changes.
  async flowsOf(spec) {
    let flows = this.flows.get(spec);
    if (flows) return flows;
    flows = Object.fromEntries(FLOWS.map((name) => [name, false]));
    this.flows.set(spec, flows);
    this.unsettled.push([spec, flows]);
    const outermost = !this.settling;
    this.settling = true;
    await this.readFlows(spec, flows);
    if (!outermost) return flows;
    for (let changed = true; changed; ) {
      changed = false;
      for (const [each, known] of this.unsettled) changed = (await this.readFlows(each, known)) || changed;
    }
    this.unsettled = [];
    this.settling = false;
    return flows;
  }

  async readFlows(spec, flows) {
    const next = Object.fromEntries(FLOWS.map((name) => [name, false]));
    const outer = this.a.makerArgs;
    for (const { fn, k, args } of this.a.clientInits(spec)) {
      const url = fn.parameters[spec.urlArg];
      if (!url) continue;
      this.a.makerArgs = args;
      const found = await this.of(spec, fn, url, k);
      next.sends ||= found.requests.length > 0;
      next.own ||= found.requests.some((r) => r.own);
      next.reads ||= found.requests.some((r) => r.read && r.own);
      next.sure ||= found.sure;
      next.unread ||= found.unread.length > 0;
      if (found.unread.length > 0) flows.at ??= found.named.get(found.unread[0]) ?? found.unread[0];
      next.returns ||= found.returns;
    }
    this.a.makerArgs = outer;
    // While a circle settles, what is not read stays so and what is sure can only be lost, so that the rounds end.
    if (flows.read) {
      next.unread ||= flows.unread;
      next.sure &&= flows.sure;
    }
    const changed = FLOWS.some((name) => next[name] !== flows[name]);
    Object.assign(flows, next, { read: true });
    return changed;
  }
}

module.exports = { UrlUses };
