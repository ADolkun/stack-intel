"use strict";
// What a client does with its init: whether it keeps, changes, drops or passes on the method its caller gave.

const {
  unwrapValue: unwrap,
  calledMember,
  choicesOf,
  givesValue,
  nameText,
  walkNodes,
  truncate,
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
} = require("./common.cjs");

// The links of an init's copy walk, each a copy or a name handed on: far past what people write, and on every way
// round the walk's recursion, so it bounds the stack too.
const MAX_COPY_LINKS = 64;
const HTTP_METHODS = new Set(["GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS", "TRACE"]);
// The built-in `fetch`, for a call of it in a client that no config names.
const BUILTIN_FETCH = Object.freeze({ kind: "global", label: "fetch", urlArg: 0, initArg: 1, basePath: "", defaultMethod: "GET" });
// How many values, writes and sets of a method may be read to learn what a client, or one call in it, does to an init.
// Each variable is read once, so only variables that take each other in a circle, or methods handed on through many of
// them, whose sets multiply, come near it.
const MAX_INIT_STEPS = 20000;
// Methods a client may send beside its request, as a preflight.
const PROBE_METHODS = new Set(["HEAD", "OPTIONS"]);
// A path, also behind an origin, that has not reached its query.
const PATH_BEFORE = /^(?:(?:[a-z][a-z\d+.-]*:)?\/\/[^/?#]*)?\/[^?#]*$/i;
// A text before a URL that names a server and leaves the URL's own path: a scheme or none, `//` and what follows, or the
// port after a host nobody can read.
const ORIGIN_RE = /^(?:(?:[a-z][a-z0-9+.-]*:)?\/\/|:\d*(?=\/|$))[^?#]*$/i;
// A URL with a server written out: its host and port, and the path after them.
const WRITTEN_SERVER_RE = /^(?:[a-z][a-z0-9+.-]*:)?\/\/([^/?#]+)(\/[^?#]*)?$/i;
const PAGE_LOCATIONS = new Set(["location", "window.location", "globalThis.location"]);

class InitReading {
  constructor(analyzer) {
    this.a = analyzer;
    this.ts = analyzer.ts;
    this.makerArgs = new Map(); // what initUses reads now: parameter of the client's maker -> what the client is made with
    this.firstLeavingCache = new WeakMap(); // statement list -> firstLeaving
    this.noInits = new Map(); // client function with no parameter for an init -> what stands for that init
    this.helperRequests = new Map(); // helper read through no circle -> helperRequest
    this.circleRequests = new Map(); // any other -> helperRequest of a question that starts at it
    this.initUseCache = new Map(); // client spec -> initUses; holds only for the clients known when it was read
    this.originCaches = null; // initUseCache, helperRequests and circleRequests of the reading behindOrigins
    this.readsOrigins = false;
    this.metOrigin = false; // whether a written origin stood before a client's URL anywhere
    this.helperClients = new Map(); // helper -> (its URL and init parameters and base path -> the client spec it is read as)
    this.packageRequests = new Map(); // "axios" or "ky" -> the spec of its requests where no config names it
    // Of boundedInit's walk, else null: `steps` read, `deepest` (the most links it has been asked to follow since
    // perVariable last reset it), `deep` (that was more than it follows), `made` (declaration -> what perVariable kept
    // of it) and `met`, the variables and helpers it came to while their values were being read.
    this.initWalk = null;
    this.spreading = new Set(); // the variables whose own init is being read
    this.otherInits = new WeakMap(); // declaration of an init -> what mayBeOther and truthyWhenGiven answered
    this.methodsAt = new WeakMap(); // node -> init, property and caller's spelling -> methodAt
    this.initWriteCache = new WeakMap(); // init parameter -> property -> initWrites
    this.everyClientInit = null; // clientInits of every client, for asksFor
    this.openQuestions = new WeakMap(); // node -> question `asking` is answering about it -> its place among those
    this.openCount = 0;
    this.firstMet = Infinity; // the earliest place of a question met again
    this.askedAgain = 0; // how often `asking` met a question it was answering
  }

  // The method a constant expression spells, in capitals; null when it is none.
  async methodText(expr) {
    const text = await this.a.constantKey(expr);
    return text === UNKNOWN_KEY ? null : text.toUpperCase();
  }

  // What the request `call`, which a replacement of `fetch` makes with the URL its caller gave, does to the caller's
  // method: KEPT, UNPROVEN, or FORCED or DROPPED where it certainly sends another or none of the caller's. Certain is
  // only what is read to the end: anything not followed is UNPROVEN.
  async methodSent(call, known) {
    const ts = this.ts;
    const fn = this.a.replacementAround(call);
    // A request in a function the replacement hands its input to is not followed back to what it was given.
    if (!fn) return UNPROVEN;
    const url = this.a.replacementUrl(call, known);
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
    const made = await this.a.constValue(input);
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
    return place?.fn === fn && place.index === 0 && (!place.decl || (await this.a.assignmentsOf(place.decl)).length === 0);
  }

  // A verdict is certain for what the replacement `fn` does on every call: what is done under a test may be done only
  // for callers it changes nothing for, and a function `fn` does not call itself may never run.
  async certainly(sent, node, fn) {
    if (sent < FORCED) return sent;
    const host = this.a.enclosingFunction(node);
    if (!this.alwaysRuns(node, host)) return UNPROVEN;
    // Module code runs before any call.
    if (host === fn || !host) return sent;
    // Calling a generator runs none of it, and what follows an `await` of its own may run after the request.
    if (host.asteriskToken || this.a.awaitsBefore(host, node)) return UNPROVEN;
    for (const call of callsInside(this.ts, fn)) {
      if (this.alwaysRuns(call, fn) && (await this.a.calledFunction(call)) === host) return sent;
    }
    return UNPROVEN;
  }

  // Whether `node` is evaluated each time `host` runs (null: each time its file is loaded): under no test or loop, in no
  // `try` that catches, and after no statement that can pass over it.
  alwaysRuns(node, host) {
    if (this.a.conditionsAbove(node, host, false).length > 0) return false;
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
    const decl = (init && (await this.argumentPlace(init))?.decl) || this.a.memberWrites.positional(fn)[1];
    for (const { value, fill, at } of decl?.name && ts.isIdentifier(decl.name) ? await this.a.assignmentsOf(decl) : []) if (!fill) await putInit(value, at);
    const writes = [];
    const holders = [this.a.memberWrites.argumentAt(fn, 1), ...(init ? await this.a.memberWrites.holdersOf(init) : [])];
    await this.a.memberWrites.findWrite(holders.filter((holder) => !holder.unread), "method", { every: writes });
    for (const write of writes) {
      // A write on an object that was not read says nothing certain about these.
      if ((await this.a.memberWrites.holdersOf(write.object)).some((holder) => holder.unread)) continue;
      sent = Math.max(sent, await this.writeSent(write, fn));
    }
    for (const write of this.a.fileFacts(fn.getSourceFile()).memberWrites) {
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
    if (write.member !== "method" || this.ts.isConditionalExpression(await this.a.constValue(write.object))) return UNPROVEN;
    if (this.a.memberWrites.removes(write.at)) return this.certainly(DROPPED, write.at, fn);
    if (write.fill || (await this.writtenMethodKept(write)) !== undefined || (write.value && (await this.isCallersMethod(write.value)))) return KEPT;
    return write.value && (await this.methodText(write.value)) !== null ? this.certainly(FORCED, write.at, fn) : UNPROVEN;
  }

  // The function whose arguments, all of them, `expr` is: `arguments`, a rest parameter that comes first and is not
  // assigned again, or a `const` of either; else null.
  async allArgumentsOf(expr) {
    const ts = this.ts;
    let e = unwrap(ts, expr);
    if (!ts.isIdentifier(e)) return null;
    let d = (await this.a.declsOf(e))[0];
    if (d && ts.isVariableDeclaration(d) && this.a.isConstDeclaration(d) && d.initializer) {
      e = unwrap(ts, d.initializer);
      if (!ts.isIdentifier(e)) return null;
      d = (await this.a.declsOf(e))[0];
    }
    if (e.text === "arguments") return this.a.thisContainer(e);
    const all = d && ts.isParameter(d) && d.dotDotDotToken && d.parent.parameters[0] === d && (await this.a.assignmentsOf(d)).length === 0;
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
    const d = ts.isIdentifier(e) ? (await this.a.declsOf(e))[0] : null;
    if (!d || d.dotDotDotToken || !d.name || !ts.isIdentifier(d.name)) return null;
    if (ts.isParameter(d)) return { fn: d.parent, index: this.a.memberWrites.positional(d.parent).indexOf(d), decl: d };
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
    e = unwrap(ts, this.a.leftOfOrEmpty(e) || e);
    if (ts.isObjectLiteralExpression(e)) return this.literalSent(e, fn, met);
    // `orig(input, null)`, `orig(input, undefined)`
    if (this.a.givesNothing(e)) return DROPPED;
    const place = await this.argumentPlace(e);
    if (place?.fn === fn && place.index === 1) return KEPT;
    const d = ts.isIdentifier(e) ? (await this.a.declsOf(e))[0] : null;
    if (d && ts.isVariableDeclaration(d) && this.a.isConstDeclaration(d) && ts.isIdentifier(d.name) && d.initializer && !met.has(d)) {
      met.add(d);
      const made = await this.initSent(d.initializer, fn, met);
      // `const options = {}; Object.assign(options, init)` fills it after it is made.
      return made !== KEPT && (await this.a.valueUses(d)).length > 1 ? UNPROVEN : made;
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
        if (await this.a.readsArguments(p.expression)) {
          callers = true;
          sent = Math.max(sent, await this.initSent(p.expression, fn, met));
          // What another spread may set is over what was set before it.
        } else if (await this.a.spreadMayDefine(p.expression, "method", new Map(), 0)) sent = UNPROVEN;
        continue;
      }
      const name = nameText(ts, p.name);
      if (name !== "method") {
        if (name === null || name === "__proto__") sent = Math.max(sent, UNPROVEN);
        continue;
      }
      const value = ts.isShorthandPropertyAssignment(p) ? p.name : p.initializer;
      if (value && (await this.a.readsArguments(value))) {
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
        return this.a.calleeName(e)?.text === "method" && (await this.a.readsArguments(e.expression)) ? null : undefined;
      }
      if (ts.isBinaryExpression(e) && e.operatorToken.kind === ts.SyntaxKind.AmpersandAmpersandToken) {
        return (await this.a.readsArguments(e.left)) ? this.keptMethod(e.right, given) : undefined;
      }
      if (ts.isCallExpression(e) && ts.isIdentifier(e.expression) && e.expression.text === "String" && e.arguments.length === 1) {
        return this.keptMethod(e.arguments[0], given);
      }
      // `${init?.method ?? "GET"}`
      if (ts.isTemplateExpression(e) && !e.head.text && e.templateSpans.length === 1 && !e.templateSpans[0].literal.text) {
        return this.keptMethod(e.templateSpans[0].expression, given);
      }
      if (!ts.isIdentifier(e)) return undefined;
      const d = (await this.a.declsOf(e))[0];
      // `const { method } = init`, `(input, { method = "GET" } = {})`
      if (d && ts.isBindingElement(d)) return nameText(ts, d.propertyName || d.name) === "method" && (await this.a.readsArguments(e)) ? null : undefined;
      if (!d || !ts.isVariableDeclaration(d) || this.a.isConstDeclaration(d) || !ts.isIdentifier(d.name)) return undefined;
      // `verb = verb.toUpperCase()`
      if (seen.has(d)) return null;
      seen.add(d);
      // A `let` holds the caller's where all that is put in it is.
      const writes = await this.a.assignmentsOf(d);
      if (!d.initializer && writes.length === 0) return undefined;
      if (d.initializer && (await this.keptMethod(d.initializer, given)) === undefined) return undefined;
      for (const write of writes) {
        if (write.value) {
          if ((await this.keptMethod(write.value, given)) === undefined) return undefined;
        } else if (!write.pattern || this.patternKey(write.at) !== "method" || !(await this.a.readsArguments(write.pattern))) return undefined;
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

  // The request a call written in a client makes, as knownClientCall answers: the built-in `fetch`, however the
  // client reaches it, is one whether or not a config names it, so what a client does with its init does not depend on
  // that. `call` is the node whose arguments the request takes. Only a client is read with this: elsewhere an
  // unconfigured `fetch` is no client.
  async requestIn(call, reading = { on: new Set(), now: null, circles: 0, seen: new Map() }) {
    const ts = this.ts;
    let known = await this.a.knownClientCall(call);
    const global = this.a.globalClients.get("fetch") || BUILTIN_FETCH;
    // What a client gives `fetch.apply` is not followed.
    if (known?.applied) return null;
    if (!known) {
      const callee = unwrap(ts, call.expression);
      if (await this.a.fetchIn(callee)) known = { spec: global, verb: null, nameNode: null };
      // `fetch.call(thisArg, url, init)`
      else if (ts.isPropertyAccessExpression(callee) && callee.name.text === "call" && (await this.a.fetchIn(callee.expression))) {
        known = { spec: this.a.calledFetch(global), verb: null, nameNode: null };
      } else return this.passedRequest(call, reading);
    }
    // `fetch(new Request(url, init))` requests with what the `Request` is made of.
    const [first, second] = call.arguments;
    const made = known.spec === global && !second && first && (await this.a.constValue(first));
    const request = made && this.isMadeRequest(made) && (await this.a.isUnshadowed(made.expression));
    return { ...known, call: request ? made : call };
  }

  // requestIn of a call to a helper that sends `fetch(url, init)` with its own parameters as they are, standing where
  // `fetch` takes them: the call is then that request. `reading`, of one question: the helpers being read `on` the way
  // here and the one read `now`, how many `circles` it has met, and what each helper `seen` answered.
  async passedRequest(call, reading) {
    const helper = await this.a.helperOf(call);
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
      const d = (await this.a.declsOf(inner.arguments[at]))[0];
      if (d !== fn.parameters[at] || (await this.a.assignmentsOf(d)).length > 0) return null;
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
    return (await this.a.declsOf(given.expression))[0] === rest && (await this.a.assignmentsOf(rest)).length === 0;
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
      if (this.a.enclosingFunction(inner) !== fn || this.a.conditionsAbove(inner, fn, false).length > 0) continue;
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
    const helper = await this.a.helperOf(call);
    if (!helper) return null;
    for (const [at, arg] of call.arguments.entries()) {
      if (!(takes ? await takes(arg) : await this.carriesUrl(arg, new Map(), url, spec.basePath))) continue;
      const shape = await this.helperShape(helper.fn, at, spec.basePath, new Map());
      if (!shape) continue;
      if (shape.unread) return { unread: true };
      // All arguments handed on to `fetch` make the call of the helper that request.
      if (shape.forwards) return shape.inits.size || shape.methods.size ? { unread: true } : { known: { spec: BUILTIN_FETCH, verb: null, nameNode: null, call } };
      const made = await this.a.constValue(arg);
      if (this.isMadeRequest(made)) {
        const asGiven = shape.inits.size === 0 && shape.methods.size === 1 && shape.methods.has("GET");
        return asGiven && (await this.a.isUnshadowed(made.expression)) ? { known: { spec: BUILTIN_FETCH, verb: null, nameNode: null, call: made } } : { unread: true };
      }
      if (shape.inits.size === 0) return shape.methods.size === 1 ? { sends: [...shape.methods][0] } : { unread: true };
      // Of several parameters an init is made of, the one the client hands its own init to.
      let initAt = null;
      for (const each of shape.inits) {
        const given = call.arguments[each];
        const own = Boolean(given) && (await this.a.mentionedParams(given, new Set([k]), new Set(), new Set(), true)).size > 0;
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
    const origin = await this.a.instanceOrigin(root, new Set(), true);
    if (!origin || !URL_FIRST_PACKAGES.has(origin.from)) return null;
    // An instance made with a method of its own may send that.
    for (const made of origin.made) if (made.arguments[0] && (await this.literalMethod(made.arguments[0], "method"))) return null;
    let spec = this.packageRequests.get(origin.from);
    if (!spec) this.packageRequests.set(origin.from, (spec = { kind: "instance", label: origin.from, package: origin.from, export: "default", basePath: "", defaultMethod: "GET" }));
    const verb = member ?? INSTANCE_REQUEST;
    if (verb === INSTANCE_REQUEST && (await this.a.takesUrlFirst(call, spec))) return { spec: this.a.urlFirst(spec), verb: null, nameNode: null, call };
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
    for (const call of this.a.fileFacts(fn.getSourceFile()).calls) {
      if (call.pos < fn.pos || call.end > fn.end) continue;
      let known = await this.requestIn(call);
      if (!known || known.spec === UNRESOLVED) known = await this.packageRequest(call);
      // Of `...args`, only all of them handed on say which is the URL and which the init.
      if (url.dotDotDotToken) {
        await this.restShape(call, known, fn, url, basePath, read, shape);
        continue;
      }
      if (known) {
        const sent = await this.a.requestUrl(known.call, known.spec, known.verb);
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
      const inner = await this.a.helperOf(call);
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
    const mentions = async (node) => (await this.a.mentionedParams(node, new Set([rest]), new Set(), new Set(), true)).size > 0;
    if (known) {
      if (whole && known.spec.kind === "global") shape.forwards = true;
      else shape.unread ||= await mentions(call);
      return;
    }
    const inner = await this.a.helperOf(call);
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
      let d = (await this.a.declsOf(id))[0];
      if (d === param) {
        if (ts.isPropertyAccessExpression(id.parent) && id.parent.expression === id) return true;
        continue;
      }
      if (!d || !ts.isBindingElement(d)) continue;
      while (d && ts.isBindingElement(d)) d = d.parent.parent;
      if (d === param) return true;
      if (d && ts.isVariableDeclaration(d) && d.initializer && (await this.a.declsOf(unwrap(ts, d.initializer)))[0] === param) return true;
    }
    return false;
  }

  // The expression that stands for the URL in `expr`: the first argument of `new URL`, `new Request`, `String` or
  // `encodeURI`, what `.toString()` or `.href` is taken of, and the `url` of an object, else what it spreads.
  async urlOperand(expr) {
    const ts = this.ts;
    let e = await this.a.constValue(expr);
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
      e = await this.a.constValue(next);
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
    const ctx = this.a.newContext({ propFlow: false, record: false });
    ctx.destructuredParams = true;
    ctx.ownUrl = new Set([param]);
    ctx.reshaped = sender;
    return (await this.a.evalExpr(await this.urlOperand(expr), env, ctx, 0)).some((variant) => {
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
    const decl = ts.isIdentifier(receiver) && (await this.a.declsOf(receiver))[0];
    const values = [receiver];
    // `this.x = new XMLHttpRequest()`, which JavaScript takes as the member's declaration.
    const member = ofGlobal && ts.isPropertyAccessExpression(receiver) && (await this.a.declsOf(receiver.name))[0];
    if (member && ts.isBinaryExpression(member)) values.push(member.right);
    if (decl && ts.isVariableDeclaration(decl)) values.push(...[decl.initializer, ...(await this.a.assignmentsOf(decl)).map((write) => write.value)].filter(Boolean));
    for (const value of values) {
      const made = unwrap(ts, value);
      if (!ts.isNewExpression(made)) continue;
      let maker = made.expression;
      if (ofGlobal && ts.isPropertyAccessExpression(maker) && (await this.a.isGlobalObject(maker.expression))) maker = maker.name;
      if (ts.isIdentifier(maker) && maker.text === "XMLHttpRequest") return url;
    }
    return null;
  }

  // Whether an inner call makes the enclosing client's request rather than
  // another one to the same URL. A client that reads its method from an init
  // makes it with any init the analysis can read, changed or new (methodChange
  // reads what that does to the callers), unless the call is a preflight. Any
  // other client makes it with no init, or setting the client's own method.
  async sameRequestInit(call, spec, verb, owner, decl, param) {
    const ts = this.ts;
    const fn = param.parent;
    const ownFn = this.a.clientFunction(decl);
    const ownInit = (owner.kind === "call" || owner.kind === "method") && ownFn === fn && owner.initArg !== null ? fn.parameters[owner.initArg] || null : null;
    const init = this.initArgument(call, spec, verb);
    const bare = init && unwrap(ts, init);
    const passesInit = Boolean(bare) && !isUndefinedValue(ts, bare);
    const options = owner.kind === "options" && ownFn === fn;
    const read = options && passesInit ? await this.memberOf(this.a.leftOfOrEmpty(bare) || bare, param) : null;
    // Written, assigned or handed on first, what the function takes from its object may name another method than the
    // caller's.
    const untouched = async () =>
      (ts.isIdentifier(param.name) || !this.a.assignmentTo(fn, this.a.parameterNames(param))) &&
      !(await this.a.givenInitEscape(fn, param, await this.requestInits(fn), read ? read.key : null));
    let own = ownInit;
    if (options && owner.methodProperty !== null) own = param;
    if (owner.kind === "instance" && this.a.urlPath(owner, param) !== "") own = param;
    if (own) {
      const made = await this.initUseOfCall(call, { spec, verb }, own, owner);
      // A write through a name a parameter pattern binds is not followed to the callers.
      if (made) return !(options && !ts.isIdentifier(param.name) && !(await untouched())) && !(await this.isPreflight(call, made, own, owner));
    }
    // What the client's caller gives, handed on as the init: each call of the client is read by it.
    if (read && spec.defaultMethod === owner.defaultMethod) {
      const from = await this.initFrom(read);
      if (from && (from.property ?? null) === owner.methodProperty && (await untouched())) return true;
    }
    const m = await this.forwardMethod(call, { spec, verb }, fn, param);
    if (m.refuse) return false;
    if (m.initParam) return m.initParam === ownInit;
    if (spec.kind === "instance" || spec.kind === "options") return !ownInit && m.fixed === owner.defaultMethod;
    if (!passesInit) return true;
    return !ownInit && m.fixed === owner.defaultMethod;
  }

  // The init argument of each request that `fn` makes.
  async requestInits(fn) {
    const inits = new Set();
    for (const call of this.a.fileFacts(fn.getSourceFile()).calls) {
      if (call.pos < fn.pos || call.end > fn.end) continue;
      const known = await this.requestIn(call);
      if (known && known.spec !== UNRESOLVED) inits.add(this.initArgument(known.call, known.spec, known.verb));
    }
    return inits;
  }

  async methodOf(initExpr, spec, src, call, env = new Map(), property = "method") {
    const found = await this.readMethod(initExpr, spec, env, 0, property);
    let why = found.why;
    if (found.write) {
      why = this.isInClient(found.write.at, spec) ? this.whyChanged(found.write, spec) : this.a.whyWritten(found.write, src.sf);
    } else if (!why) {
      const change = await this.methodChange(spec, await this.callerOf(initExpr, env, found));
      if (!change) return { method: found.method, source: found.source };
      why = this.whyChanged(change, spec);
    }
    this.a.addLimitation(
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
    if (depth > this.a.req.limits.max_eval_depth) return why("the init is nested too deeply");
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
      const decl = (await this.a.declsOf(bare))[0];
      const bound = decl && ts.isParameter(decl) ? env.get(decl) : undefined;
      const branched = Boolean(decl) && this.a.isConstDeclaration(decl) && Boolean(decl.initializer) && Boolean(choicesOf(ts, unwrap(ts, decl.initializer)));
      if (bound) {
        return bound.expr ? await this.readMethod(bound.expr, spec, bound.env, depth + 1, property) : why(`init \`${bare.text}\` is not an object literal`);
      }
      if (branched) return await this.readMethod(decl.initializer, spec, env, depth + 1, property);
    }
    const found = await this.a.objectLiteralOf(initExpr, env, 0);
    if (!found) return why(`init argument \`${truncate(initExpr.getText(), 60)}\` is not an object literal`);
    const except = (write) => this.writtenByClient(write, spec);
    const prop = await this.a.propertyValue(found.object, property, found.env, 0, spec.defaultMethod, except);
    if (prop.write) return { write: prop.write };
    if (prop.ambiguous) return why(`a ${prop.cause} in the init object may set the method`);
    if (prop.value === null) return fallback;
    const ctx = this.a.newContext({ propFlow: false, record: false });
    const variants = (await this.a.evalExpr(prop.value, found.env, ctx, 0)).map((v) => compress(v.parts));
    const texts = new Set();
    for (const parts of variants) {
      const written = parts.find((part) => part.write);
      if (written) {
        const { member, file, line } = this.a.writtenAt(written.write);
        return why(`method \`${truncate(prop.value.getText(), 60)}\` reads a member that the program writes elsewhere: \`${member}\`, written at ${this.a.repoPath(file)}:${line}`);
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
    const found = await this.a.objectLiteralOf(expr, env, 0);
    if (!found) return false;
    const prop = await this.a.literalProperty(found.object, name, found.env);
    const except = async (write) => (at && (await this.standsAfter(write, at))) || (await this.a.memberWrites.unmade(write, name, [found.object], lacks));
    return prop.value === null && !prop.ambiguous && !(await this.a.memberWrites.findWrite([found.object], name, { except }));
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
      const write = await this.a.memberWrites.findWrite(uses.holders, uses.property, { ...given, except, handed: uses.handed });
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
    if (!choices) return isUndefinedValue(this.ts, e) || (this.ts.isIdentifier(e) && (await this.a.declsOf(e))[0] === k);
    // The left of `||` and `??` is taken only where it is there.
    const taken = choices.length === 2 && choices[0].when.length === 0 ? choices.slice(1) : choices;
    for (const { value, falsy } of taken) if (falsy || (await this.mayGiveNone(value, k))) return true;
    return false;
  }

  // `caller` as an inner client has it, handed `arg` by the client of the init `k`: the method that one names, and no
  // member it lacks but where it hands the init on as it is.
  async callerPassed(arg, k, caller, spelled) {
    const id = arg && unwrap(this.ts, arg);
    const same = Boolean(id) && this.ts.isIdentifier(id) && (await this.a.declsOf(id))[0] === k && (await this.a.assignmentsOf(k)).length === 0;
    let lacks = async () => !arg;
    const notGiven = (name, at) => async (write) => (at && (await this.standsAfter(write, at))) || (await this.a.memberWrites.unmade(write, name, [k], caller.lacks));
    if (same) lacks = async (name, at) => (await caller.lacks(name, at)) && !(await this.a.memberWrites.findWrite([k], name, { except: notGiven(name, at) }));
    const given = same ? caller.given : Boolean(arg) && (caller.given || !(await this.mayGiveNone(arg, k)));
    return { given, has: typeof spelled === "string", spelled, stated: caller.stated, lacks };
  }

  // Whether `caller` never gets what is reached only `where` reachedWhen says: it gives an init, names a method, lacks
  // a member or spells a method that a test there turns away. `holders`: the objects whose writes may give a member.
  async passedOver(where, caller, { holders, property }) {
    if ((where.absent && caller.given) || (where.fill && caller.has)) return true;
    if (await this.a.memberWrites.lacksOne(where.needs || [], holders, caller.lacks, where.at)) return true;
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
      (read) => ({ ...read, sets: [this.unreadSet(this.clientInits(spec, spec.kind === "options" ? spec.optionsArg : null)[0].k)] }),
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
    // An `options` client with no `method_property` reads no method of its caller's: only a second sender changes it.
    const unnamed = spec.kind === "options" && spec.methodProperty === null;
    const property = spec.kind === "options" ? (spec.methodProperty ?? "method") : "method";
    const uses = { property, holders: [], sets: [], inner: [], handed: [] };
    const use = (made) => {
      uses.holders.push(...made.holders);
      uses.sets.push(...made.sets);
    };
    const outer = this.makerArgs;
    try {
      if (unnamed) {
        for (const { fn, k, args } of this.clientInits(spec, spec.optionsArg)) {
          this.makerArgs = args;
          uses.sets.push(...(await this.a.secondSenders.setsOf(fn, k, spec, property)));
        }
        return uses;
      }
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
        for (const call of this.a.fileFacts(fn.getSourceFile()).calls) {
          if (call.pos < fn.pos || call.end > fn.end) continue;
          await this.watchSent(call, fn, k, spec, uses);
          requested ||= await this.requestsItsUrl(call, k, fn, spec);
          await applyCall(call);
        }
        if (!requested && !spec.helper && (spec.kind === "call" || spec.kind === "method")) use(await this.otherSends(fn, k, spec, property, absent, applyCall));
        uses.sets.push(...(await this.a.secondSenders.setsOf(fn, k, spec, property)));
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
    for (const path of await this.a.memberWrites.pathsOf(sent)) {
      const { base } = path;
      const { node, parent } = parentThroughTransparent(ts, base);
      const kept = base.pos >= fn.pos && base.end <= fn.end && this.a.isConstDeclaration(parent) && parent.initializer === node;
      const held = kept ? this.writtenOut(base, path.keys) : null;
      if (!held) continue;
      const isInit = async (node) => ts.isIdentifier(node) && (await this.a.declsOf(node))[0] === k;
      if (ts.isObjectLiteralExpression(held)) {
        const spread = [];
        for (const p of held.properties) if (ts.isSpreadAssignment(p)) spread.push(await isInit(unwrap(ts, p.expression)));
        if (!spread.includes(true)) continue;
        uses.holders.push(held);
      } else if (!(await isInit(held))) continue;
      paths.push(path);
    }
    // `send(req)`: a function handed the object may write on what is in it.
    if (paths.length > 0) uses.handed.push(...(await this.a.memberWrites.handedWrites(sent, uses.property, paths)));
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
    const sent = await this.a.requestUrl(known.call, known.spec, known.verb);
    return Boolean(sent) && (await this.namesParam(sent.expr, url));
  }

  async namesParam(node, param) {
    return (await this.a.mentionedParams(node, new Set([param]), new Set(), new Set(), true)).size > 0;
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
    for (const call of this.a.fileFacts(fn.getSourceFile()).calls) {
      if (call.pos < fn.pos || call.end > fn.end) continue;
      let takesUrl = false;
      for (const arg of call.arguments) takesUrl ||= await mentionsUrl(arg);
      const callee = unwrap(ts, call.expression);
      const member = ts.isPropertyAccessExpression(callee) ? callee.name.text : null;
      if (!takesUrl || (member !== null && unwrap(ts, callee.expression).getText() === "console")) continue;
      first ||= call;
      if (await this.a.helperOf(call)) {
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
    for (const call of this.a.fileFacts(fn.getSourceFile()).calls) {
      if (call.pos < fn.pos || call.end > fn.end) continue;
      if ((await this.a.helperOf(call)) || (await this.requestIn(call)) || (await this.packageRequest(call))) found += 1;
    }
    return found > 1;
  }

  // What `call`, in the client `spec` whose init is `k`, does to its method: { made, as initCopy answers; known, the
  // request it is read as, null where only what its helper sends is known }. null where it says nothing.
  async requestUse(call, k, spec, takes) {
    let known = await this.requestIn(call);
    // Where a helper that passes a request on makes another, it is read whole, whatever stands around the URL.
    const url = (spec.kind === "call" || spec.kind === "method") && k.parent.parameters[spec.urlArg];
    const helper = url && known && known.spec !== UNRESOLVED ? await this.a.helperOf(call) : null;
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
      const may = await this.a.spreadMayDefine(from, property, this.makerArgs, 0);
      const own = may.write?.at;
      if (!may || (own && own.getSourceFile() === k.getSourceFile() && own.pos >= k.parent.pos && own.end <= k.parent.end)) continue;
      const method = may.write ? null : await this.spreadMethod(from, property);
      sets.push({ ...this.setAt(expr, method, false), may: method === null });
    }
    return { holders: [], sets };
  }

  async sendsOwnUrl(known, k, spec) {
    const url = await this.a.requestUrl(known.call, known.spec, known.verb);
    return Boolean(url) && (await this.carriesUrl(url.expr, url.env, k.parent.parameters[spec.urlArg], spec.basePath));
  }

  // Whether a call requests the URL the client `spec` is given, after its base path or a prefix no text gives, with at
  // most a query added; with `behind`, after any path, and then the texts before it or false.
  async requestsOwnUrl(call, known, param, spec, behind = false) {
    const url = await this.a.requestUrl(call, known.spec, known.verb);
    if (!url) return false;
    const ctx = this.a.newContext({ propFlow: false, record: false });
    ctx.destructuredParams = true;
    ctx.ownUrl = new Set([param]);
    // `new URL(url, origin)` requests the URL it is handed.
    const variants = await this.a.evalExpr(await this.urlOperand(url.expr), url.env, ctx, 0);
    const texts = new Set();
    const own = (variant) => {
      const parts = compress(variant.parts);
      const at = parts.findIndex((part) => part.param && part.param === param && (part.propPath || []).join(".") === this.a.urlPath(spec, param));
      if (at < 0 || (at < parts.length - 1 && !addsNoPath(parts[at + 1]))) return false;
      const text = parts.slice(0, at).map((part) => part.text || "").join("");
      texts.add(text);
      if (behind) return !/[?#]/.test(text);
      return text === "" || (known.spec.basePath || "") + text === spec.basePath || this.isOrigin(text);
    };
    const every = variants.length > 0 && variants.every(own);
    return behind ? every && texts : every;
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
    if (this.a.givesNothing(e)) return { holders: [], sets: [this.droppedAt(e, true)] };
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
    if (ts.isCallExpression(e) && this.a.isObjectAssign(e)) {
      return this.copiedInit(this.assignItems(e), k, names.property, depth, new Set(), fresh);
    }
    if (ts.isIdentifier(e)) {
      const d = (await this.a.declsOf(await this.a.handedOn(e)))[0];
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
      param = from && ts.isIdentifier(from) ? (await this.a.declsOf(from))[0] : null;
      if (!this.makerArgs.has(param)) return holder.initializer || null;
    }
    if ((await this.a.assignmentsOf(param)).length > 0) return null;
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
    const assigned = await this.a.assignmentsOf(d);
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
    for (const w of this.a.fileFacts(object.getSourceFile()).memberWrites) {
      if ((w.member !== null && w.member !== names.named) || !(await this.a.memberWrites.holdersOf(w.object)).includes(object)) continue;
      if (w.member === null && !(await this.a.writeMayName(w.at, names.named))) continue;
      // What a key that cannot be read removes is one member or another; what it writes may be anything.
      if (w.member === null && !this.a.memberWrites.removes(w.at)) return null;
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
    for (const other of this.a.fileFacts(fn.getSourceFile()).calls) {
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
    const fn = this.a.enclosingFunction(call);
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
        const d = name && ts.isIdentifier(name) ? (await this.a.declsOf(name))[0] : null;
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
    for (const id of named) if ((await this.a.declsOf(id))[0] === d) out.push(id);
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

  // What an init must be for `node` of the client function `fn` to be reached, read from conditionsAbove: { absent }
  // (only when the caller gives none), { fill } (only when it names no method), { needs } (only when it gives these
  // members) and { tests } of its method.
  async reachedWhen(node, fn, k, property) {
    const above = this.a.conditionsAbove(node, fn);
    const out = await this.givenWhen(above.filter((test) => test.condition).map((test) => [test.condition, test.holds]), k, property);
    out.at = node;
    out.tests.push(...above.filter((test) => test.clause).map((test) => this.a.clauseTest(test.clause, k)));
    return out;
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
      const d = ts.isIdentifier(e) ? (await this.a.declsOf(e))[0] : null;
      if (d && (await this.a.assignmentsOf(d)).some((write) => !write.pattern || ts.isBindingElement(d))) return null;
      const held = await this.methodAt(d && ts.isBindingElement(d) ? d : e, k, property, caller);
      return held === undefined && given ? seen(given) : held;
    }
    // Another member of the init: nothing where the caller lacks it and no write gives it.
    const name = await this.memberReadBy(e);
    const taken = name === null || name === property ? undefined : await this.givenMethod(e, k, name);
    if (taken !== undefined) {
      // A destructured member that is assigned again is another value.
      const d = ts.isIdentifier(e) ? (await this.a.declsOf(e))[0] : null;
      if (d && (await this.a.assignmentsOf(d)).some((write) => !write.pattern || ts.isBindingElement(d))) return null;
      if (!(await this.lacksGiven(name, k, caller, e))) return null;
      return taken ? seen(taken) : undefined;
    }
    const copied = ts.isPropertyAccessExpression(e) ? await this.copiedMember(e) : null;
    if (copied) return seen(copied);
    if (ts.isStringLiteralLike(e)) return e.text;
    if (ts.isPropertyAccessExpression(e)) {
      const key = await this.a.constantKey(e);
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
      const d = (await this.a.declsOf(object))[0];
      const rest = d && (await this.restTaken(d, object, name));
      const from = rest?.holder && !rest.takes ? rest.holder : d && this.a.isConstDeclaration(d) && ts.isIdentifier(d.name) ? d : null;
      if (!from?.initializer) return null;
      holders.push(d);
      object = unwrap(ts, from.initializer);
    }
    // A spread, or a key nobody can read, may give the member again.
    if (!ts.isObjectLiteralExpression(object) || object.properties.some((p) => !p.name || nameText(ts, p.name) === null)) return null;
    const prop = object.properties.findLast((p) => nameText(ts, p.name) === name);
    if (!prop || (await this.a.memberWrites.findWrite([...holders, object], name))) return null;
    return ts.isPropertyAssignment(prop) ? prop.initializer : ts.isShorthandPropertyAssignment(prop) ? prop.name : null;
  }

  // The member that `e` reads, as a property access or an element of a binding pattern; null for anything else.
  async memberReadBy(e) {
    const ts = this.ts;
    if (ts.isPropertyAccessExpression(e)) return e.name.text;
    const d = ts.isIdentifier(e) ? (await this.a.declsOf(e))[0] : null;
    if (d && ts.isVariableDeclaration(d)) return (await this.takenByAssignment(d, e))?.key ?? null;
    return d && ts.isBindingElement(d) ? nameText(ts, d.propertyName || d.name) : null;
  }

  // Whether the init `k` of `caller` has no member `name` where `at` reads it, and the client gives it none by then.
  async lacksGiven(name, k, caller, at) {
    return this.a.memberWrites.lacksOne([name], [k], caller.lacks, at);
  }

  // Whether `write` stands after `at`, both in the function that takes a client's init itself, so that a read at `at`
  // never sees it. A write or a read in another function may run at any time.
  async standsAfter(write, at) {
    const fn = this.a.enclosingFunction(at);
    const own = this.allClientInits().find((each) => each.fn === fn);
    return Boolean(own) && isWithin(write.at, fn) && (await this.precedes(write, at, own.k)) === false;
  }

  allClientInits() {
    this.everyClientInit ||= [...new Set(this.a.clientByDecl.values())].flatMap((spec) => this.clientInits(spec));
    return this.everyClientInit;
  }

  // The initializer of the const `id` names; null where it names no const variable of its own.
  async constValueOf(id) {
    const d = (await this.a.declsOf(id))[0];
    return d && this.a.isConstDeclaration(d) && this.ts.isIdentifier(d.name) && d.initializer ? d.initializer : null;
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
    const joined = await this.a.logical(e, truth);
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
    if (caller.given && ts.isIdentifier(e) && (await this.a.declsOf(e))[0] === k && (await this.a.assignmentsOf(k)).length === 0) return true;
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
    const held = ts.isIdentifier(list) ? await this.a.heldValue(list) : list;
    const array = held && unwrap(ts, held);
    if (!array || !ts.isArrayLiteralExpression(array) || !array.elements.every((x) => ts.isStringLiteralLike(x))) return null;
    if (ts.isIdentifier(list) && (await this.isChangedList(list))) return null;
    return array.elements.map((x) => x.text);
  }

  // Whether the array `id` names has its elements written, under any name of it in the files that write them.
  async isChangedList(id) {
    const ts = this.ts;
    const d = (await this.a.declsOf(id))[0];
    if (!d || !ts.isIdentifier(d.name)) return false;
    const writers = ["push", "pop", "shift", "unshift", "splice", "sort", "reverse", "fill", "copyWithin"];
    const uses = [];
    for (const sf of new Set([d.getSourceFile(), id.getSourceFile()])) {
      walkNodes(ts, sf, (node) => {
        const at = ts.isPropertyAccessExpression(node) || ts.isElementAccessExpression(node) ? unwrap(ts, node.expression) : null;
        if (!at || !ts.isIdentifier(at)) return;
        const changes = this.a.isWriteTarget(node) || (ts.isPropertyAccessExpression(node) && writers.includes(node.name.text) && ts.isCallExpression(node.parent) && node.parent.expression === node);
        if (changes) uses.push(at);
      });
    }
    for (const use of uses) if ((await this.a.declsOf(use))[0] === d) return true;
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
    const assigned = this.ts.isIdentifier(k.name) ? await this.a.assignmentsOf(k) : [];
    const every = [];
    await this.a.memberWrites.findWrite([k], property, { every });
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
    if (this.a.enclosingFunction(node) !== fn) return null;
    // An assignment stores after its right side is read.
    if (node.end > at.pos) {
      for (let p = node; p !== fn; p = p.parent) if (ts.isIterationStatement(p, false) && isWithin(at, p)) return null;
      return false;
    }
    for (let p = node; p !== fn && !isWithin(at, p); p = p.parent) {
      const up = p.parent;
      // The other side of the `if` or `? :` that `at` stands on, or a branch that returns with what it wrote.
      if ((ts.isIfStatement(up) || ts.isConditionalExpression(up)) && isWithin(at, up)) return false;
      if (ts.isStatement(p) && this.a.leaves(p, false)) return false;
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
    const shared = this.a.conditionsAbove(at, k.parent);
    const own = this.a.conditionsAbove(write.at, k.parent).filter((test) => !shared.some((other) => other.condition === test.condition && other.clause === test.clause && other.holds === test.holds && (test.condition || test.clause)));
    const where = await this.givenWhen(own.filter((test) => test.condition).map((test) => [test.condition, test.holds]), k, property);
    where.at = write.at;
    if (await this.passedOver(where, caller, { holders: [k], property })) return false;
    let runs = true;
    for (const test of own) {
      const read = test.clause ? this.a.clauseTest(test.clause, k) : { ...test, k };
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
    const seen = (x) => (this.a.givesNothing(unwrap(ts, x)) ? undefined : this.methodSeen(x, k, property, caller));
    if (whole) {
      if (!value) return null;
      const next = await this.methodGiven(value, k, property, caller);
      // `init ||= {…}` assigns only a caller that gives no init, which holds no method.
      return at.operatorToken.kind === K.EqualsToken || next === held || next === undefined ? next ?? (at.operatorToken.kind === K.EqualsToken ? undefined : held) : null;
    }
    if (this.a.memberWrites.removes(at)) return undefined;
    if (ts.isCallExpression(at)) {
      if (calledMember(ts, at) === "Reflect.set" && at.arguments[2]) return seen(at.arguments[2]);
      if (!this.a.isObjectAssign(at)) return null;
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
    if (this.a.givesNothing(e)) return undefined;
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
        const key = ts.isSpreadAssignment(p) ? UNKNOWN_KEY : await this.a.propertyName(p);
        if (key === property) {
          const value = this.entryValue(p);
          if (!value) out = null;
          else out = this.a.givesNothing(unwrap(ts, value)) ? undefined : await this.methodSeen(value, k, property, caller);
        } else if (key === UNKNOWN_KEY) {
          const next = ts.isSpreadAssignment(p) ? await given(p.expression) : null;
          if (next !== undefined) out = next;
        }
      }
      return out;
    }
    if (ts.isCallExpression(e)) {
      if (this.a.isObjectAssign(e)) return this.overlaid(undefined, e.arguments, given);
      // A helper with one return reads its own parameter as the client reads the init.
      const helper = await this.oneReturn(e);
      for (const [i, arg] of helper ? e.arguments.entries() : []) {
        const param = helper.fn.parameters[i];
        if (!param || !(await this.initCopy(arg, k, property))) continue;
        return this.methodGiven(helper.returned, param, property, { ...caller, spelled: await given(arg) }, depth + 1);
      }
      return null;
    }
    const d = ts.isIdentifier(e) ? (await this.a.declsOf(e))[0] : null;
    const holders = await this.a.memberWrites.holdersOf(e);
    // A copy, or a rest of the init, has writes of its own.
    const own = d && d !== k && holders.filter((holder) => holder !== k);
    if (own && own.length > 0 && (await this.a.memberWrites.findWrite(own, property))) return null;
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
          const d = (await this.a.declsOf(e))[0];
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

  // { fn, returned } of the helper a call makes, when the program has it and it has one return; else null.
  async oneReturn(call) {
    const helper = await this.a.helperOf(call);
    return helper && helper.returns.length === 1 ? { fn: helper.fn, returned: helper.returns[0] } : null;
  }

  // What the assignments to the parameter or variable `d` put in it, as initCopy answers; `copies` says whether any
  // of them is made from `k`.
  async assignedInit(d, k, property, depth = 0, seen = new Set()) {
    const ts = this.ts;
    const K = ts.SyntaxKind;
    const out = { copies: false, always: false, holders: [], sets: [] };
    for (const id of await this.a.writingNames(d)) {
      const c = parentThroughTransparent(ts, id);
      const n = c && c.parent;
      const assigns = n && ts.isBinaryExpression(n) && n.left === c.node && [K.EqualsToken, K.BarBarEqualsToken, K.QuestionQuestionEqualsToken, K.AmpersandAmpersandEqualsToken].includes(n.operatorToken.kind);
      // `[init] = [{ ...o }]` gives it a value as `init = { ...o }` does.
      const source = assigns ? null : this.a.patternSource(id);
      const value = assigns ? n.right : source && this.assignedElement(id);
      if (!value) continue;
      const assignment = assigns ? n : source.parent;
      if (this.outOfInitSteps()) break;
      const links = this.handedLinks(value, depth);
      const made = await this.initCopy(value, k, property, links, seen);
      const sets = (made || (await this.otherInit(value, k, property, links, seen))).sets;
      // `init = init || {…}` is what a caller that gives no init gets, as an assignment under `if (!init)` is.
      const where = this.a.fillOf(id).fill ? { absent: true, fill: false, needs: [] } : await this.reachedWhen(assignment, k.parent, k, property);
      out.sets.push(...this.within({ holders: [], sets }, where).sets);
      if (!made) continue;
      out.copies = true;
      out.always ||= k.parent !== d && (await this.runsWhenGiven(assignment, d, k));
      out.holders.push(...made.holders);
    }
    return out;
  }

  // { fn, k } of each declaration of `spec` that takes the init its request's method is read from, as `k`, the
  // parameter at `at` where it is given.
  clientInits(spec, at = null) {
    const ts = this.ts;
    if (spec.helper) {
      const k = spec.helper.parameters[spec.initArg];
      return k ? [{ fn: spec.helper, k, args: new Map() }] : [];
    }
    if (at === null) {
      at = spec.initArg;
      if (spec.kind === "instance") at = 0;
      else if (spec.kind === "options") at = spec.methodProperty === null ? null : spec.optionsArg;
    }
    const out = [];
    if (at === null) return out;
    for (const [decl, each] of this.a.clientByDecl) {
      if (each !== spec) continue;
      const fns = spec.kind === "instance" ? this.a.instanceMembers(decl).filter((m) => m.name === INSTANCE_REQUEST).map((m) => m.fn) : [this.a.clientFunction(decl)];
      const args = this.a.madeClients.get(decl)?.args || new Map();
      const home = this.a.repoPath(decl.getSourceFile().fileName) === spec.module;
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
    const url = await this.a.requestUrl(call, spec, verb);
    if (!url) return false;
    const ctx = this.a.newContext({ propFlow: false, record: false });
    const variants = await this.a.evalExpr(url.expr, url.env, ctx, 0);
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
    const d = this.ts.isIdentifier(e) ? (await this.a.declsOf(e))[0] : null;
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
      if (this.a.isObjectAssign(e)) return true;
      // A helper that gives what it is passed, or a copy of it, from every return.
      const helper = await this.a.helperOf(e);
      if (!helper || (ts.isBlock(ts.bodyOf(helper.fn)) && !this.a.leaves(ts.bodyOf(helper.fn)))) return false;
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
    const d = (await this.a.declsOf(e))[0];
    if (d === k) return true;
    if (d && this.restOf(d)) return true;
    if (!d || !ts.isVariableDeclaration(d) || !ts.isIdentifier(d.name) || !d.initializer) return false;
    for (const value of [d.initializer, ...(await this.a.assignmentsOf(d)).map((write) => write.value)]) if (!value || !(await truthy(value))) return false;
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
        if (falsy || !(await this.a.memberWrites.holdersOf(value)).includes(k) || (await this.mayBeOther(value, k, depth + 1))) return true;
      }
      return false;
    }
    const d = ts.isIdentifier(e) ? (await this.a.declsOf(e))[0] : null;
    if (!d) {
      const held = ts.isPropertyAccessExpression(e) || ts.isElementAccessExpression(e) ? await this.a.heldValue(e) : null;
      return Boolean(held) && (await this.mayBeOther(held, k, depth + 1));
    }
    if (d === k || !ts.isVariableDeclaration(d) || !ts.isIdentifier(d.name)) return false;
    const writes = await this.a.assignmentsOf(d);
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
    const writes = await this.a.writingNames(d);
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
      const d = (await this.a.declsOf(id))[0];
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
    if (ts.isCallExpression(e) && this.a.isObjectAssign(e)) return this.copiedInit(this.assignItems(e), k, property, depth, seen);
    if (ts.isCallExpression(e)) {
      // A helper that makes a copy of the init it is passed.
      const helper = await this.a.helperOf(e);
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
      const d = (await this.a.declsOf(await this.a.handedOn(e)))[0];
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
        return made && { holders: [...made.holders, ...(await this.a.memberWrites.holdersOf(e))], sets: made.sets };
      }
    }
    if (!(await this.a.memberWrites.holdersOf(e)).includes(k)) return null;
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
    if (this.ts.isBlock(body) && !this.a.leaves(body)) {
      const dropped = { holders: [], sets: [{ ...this.droppedAt(call, true), may: true }] };
      out.sets.push(...this.within(dropped, await this.givenWhen(this.a.leavingIfs(body).map((s) => [s.expression, !this.a.leaves(s.thenStatement)]), k, property)).sets);
    }
    return out;
  }

  // initCopy of what a helper returns from its parameter `k`: in a literal or an `Object.assign`, a spread of another
  // parameter is a spread of what it holds in `call`.
  async helperCopy(helper, call, k, property, depth, seen) {
    const ts = this.ts;
    const returned = unwrap(ts, helper.returned);
    let items = null;
    if (ts.isObjectLiteralExpression(returned)) items = this.initItems(returned);
    else if (ts.isCallExpression(returned) && this.a.isObjectAssign(returned)) items = this.assignItems(returned);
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
      const d = (await this.a.declsOf(unwrap(ts, value)))[0];
      const at = d && d !== k ? fn.parameters.indexOf(d) : -1;
      if (at < 0 || at >= below) break;
      if ((await this.a.assignmentsOf(d)).length > 0 || (await this.a.memberWrites.findWrite([d], property))) break;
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
      const key = await this.a.propertyName(item.prop);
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
    if (this.a.givesNothing(e)) return out;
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
        const key = await this.a.propertyName(item.prop);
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
    const may = await this.a.spreadMayDefine(e, named, this.makerArgs, 0);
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
    const d = ts.isIdentifier(value) ? (await this.a.declsOf(value))[0] : null;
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
    if (helper) return this.spreadMethod(helper.returned, property, this.a.bindParams(helper.fn, e.arguments, env), depth + 1);
    const found = await this.a.objectLiteralOf(e, env, 0);
    const prop = found && (await this.a.literalProperty(found.object, property, found.env));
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
    const d = ts.isIdentifier(e) ? (await this.a.declsOf(e))[0] : null;
    const variable = d && (ts.isVariableDeclaration(d) || ts.isBindingElement(d)) && ts.isIdentifier(d.name);
    // A variable a pattern assignment gives the caller's method is read as a destructured one is.
    const taken = variable ? await given(e) : undefined;
    let writes = variable ? await this.a.assignmentsOf(d) : [];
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

  // The declaration `let { … } = from` that the variable `d`, read at `use`, is first given its value as: one
  // destructuring assignment of an object pattern, on every run of the block that declares it, before `use` and before
  // every other write. { from, key, fallback } for a property, which may be assigned again as a declared one may;
  // { holder, takes } as restOf answers for a `...rest` that nothing assigns again; else null.
  async takenByAssignment(d, use, property = "method") {
    const ts = this.ts;
    if (!ts.isVariableDeclaration(d) || d.initializer) return null;
    const writes = await this.a.assignmentsOf(d);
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
      if (this.a.memberWrites.removes(w.at)) made = [this.droppedAt(w.at)];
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
    return { at, file: this.a.pathOf(at), value, fill };
  }

  // The method a literal that is no copy of the init names, as a set; null when it names none.
  async literalMethod(expr, property) {
    const literal = unwrap(this.ts, expr);
    if (!this.ts.isObjectLiteralExpression(literal)) return null;
    const prop = await this.a.literalProperty(literal, property);
    return prop.value && !prop.ambiguous ? this.setAt(literal, await this.methodText(prop.value), false) : null;
  }

  // { holder, takes } of a `...rest` element of an object pattern: the parameter or variable the pattern takes apart,
  // and the element that takes `property` out of the rest, or has a key that cannot be read, if any. Else null.
  restOf(element, property = "method", unassigned = false) {
    const ts = this.ts;
    if (!ts.isBindingElement(element) || !element.dotDotDotToken || !ts.isObjectBindingPattern(element.parent)) return null;
    const holder = element.parent.parent;
    if (!ts.isParameter(holder) && !(ts.isVariableDeclaration(holder) && (unassigned || this.a.isConstDeclaration(holder)))) return null;
    const takes = element.parent.elements.find((x) => x !== element && [null, property].includes(nameText(ts, x.propertyName || x.name)));
    return { holder, takes: takes || null };
  }

  // restOf the variable `d` that `use` reads, also for a `let` rest that nothing assigns again, and for the rest one
  // pattern assignment takes.
  async restTaken(d, use, property) {
    if (!this.ts.isBindingElement(d)) return this.takenByAssignment(d, use, property);
    return this.restOf(d, property, (await this.a.assignmentsOf(d)).length === 0);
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
      return this.a.calleeName(e)?.text === property && (await mayHold(e.expression)) ? null : undefined;
    }
    const d = ts.isIdentifier(e) ? (await this.a.declsOf(e))[0] : null;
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
    if ((await this.a.memberWrites.holdersOf(expr)).includes(k)) return !(await this.mayBeOther(expr, k));
    const id = unwrap(ts, expr);
    const d = ts.isIdentifier(id) ? (await this.a.declsOf(id))[0] : null;
    const rest = d && this.restOf(d, property);
    if (rest) return !rest.takes && (rest.holder === k || Boolean(rest.holder.initializer && (await this.isInit(rest.holder.initializer, k, property, depth + 1))));
    const made = d && this.a.isConstDeclaration(d) && ts.isIdentifier(d.name) && d.initializer ? unwrap(ts, d.initializer) : id;
    if (!ts.isObjectLiteralExpression(made) || !made.properties.some((p) => ts.isSpreadAssignment(p))) return false;
    for (const p of made.properties) {
      if (ts.isSpreadAssignment(p)) {
        if (!(await this.isInit(p.expression, k, property, depth + 1))) return false;
      } else if ([property, UNKNOWN_KEY].includes(await this.a.propertyName(p))) return false;
    }
    // A write of the method on the copy is not one of the init, so any tells them apart. Another member counts where
    // the copy may have it by the time `expr` reads it.
    const except = property === "method" ? null : async (write) => (await this.standsAfter(write, expr)) || (await this.asksFor(write, property));
    return !(await this.a.memberWrites.findWrite([made], property, { except }));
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
      const d = (await this.a.declsOf(e))[0];
      return d && this.a.isConstDeclaration(d) && ts.isIdentifier(d.name) && d.initializer ? kept(d.initializer) : undefined;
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
    const isParam = async (x) => (ts.isIdentifier(x) && (await this.a.declsOf(x))[0] === param ? null : undefined);
    const inside = await this.keptMethod(helper.returned, isParam, depth + 1);
    return inside === undefined ? undefined : passed || inside || param.initializer || null;
  }

  // keptMethod of a write `o.m = value` that reads `o.m`.
  async writtenMethodKept({ at, value }) {
    const ts = this.ts;
    if (!value || ts.isCallExpression(at)) return undefined;
    const isMember = async (e) => {
      const access = ts.isPropertyAccessExpression(e) || ts.isElementAccessExpression(e);
      const same = access && this.a.calleeName(e)?.text === this.a.writtenMember(at) && unwrap(ts, e.expression).getText() === unwrap(ts, at.expression).getText();
      return same ? null : undefined;
    };
    return this.keptMethod(value, isMember);
  }

  // Whether `node` is written inside a declaration of the client `spec`.
  isInClient(node, spec) {
    for (let p = node.parent; p; p = p.parent) if (this.a.clientByDecl.get(p) === spec) return true;
    return false;
  }

  whyChanged(change, spec) {
    const { member, file, line } = this.a.writtenAt(change);
    let what = `the init ${change.may ? "may be changed" : "is changed"} inside ${spec.label}`;
    if (change.unsent) what = `what ${spec.label} requests its URL with cannot be read`;
    if (change.sender) what = `${spec.label} may send its URL another way`;
    if (change.dropped) what = `${spec.label} ${change.may ? "may not" : "does not"} pass the ${change.whole ? "init" : "init's method"} on`;
    return `${what}, \`${member}\` at ${this.a.repoPath(file)}:${line}`;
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
    const found = await this.a.objectLiteralOf(bare, new Map(), 0);
    if (found) return this.methodOfForwardInit(found, spec, fn, p);
    return { refuse: `passes ${codeSpan(truncate(init.getText(), 60))} as the init of ${spec.label}, so the method of its calls is not known` };
  }

  // The method of an `options` client made of a function that reads its URL from the object `p` and hands it to the
  // client `spec` by `call`: { method } it sends by default, `property` of the object its method comes from, `nested`
  // where that property holds the init. Null where neither says what is sent.
  async objectMethod(call, { spec, verb }, p) {
    const ts = this.ts;
    if (verb === UNREAD_MEMBER) return null;
    if (spec.kind === "instance") return { method: INSTANCE_VERBS.get(verb) };
    const sent = { method: spec.defaultMethod };
    if ((spec.wrapper && spec.wrapper.fixed) || spec.initArg === null) return sent;
    if (call.arguments.slice(0, spec.initArg + 1).some((a) => ts.isSpreadElement(a))) return null;
    const init = call.arguments[spec.initArg];
    const bare = init && unwrap(ts, init);
    if (!bare || isUndefinedValue(ts, bare)) return sent;
    const given = await this.memberOf(this.a.leftOfOrEmpty(bare) || bare, p);
    if (given) {
      const from = await this.initFrom(given);
      return from && { ...sent, ...from };
    }
    const found = await this.a.objectLiteralOf(bare, new Map(), 0);
    if (!found || (ts.isIdentifier(bare) && !(await this.onlyGiven(bare, init)))) return null;
    let method = null;
    let from = {};
    for (const prop of found.object.properties) {
      if (ts.isSpreadAssignment(prop)) {
        const spread = unwrap(ts, prop.expression);
        const copied = await this.memberOf(this.a.leftOfOrEmpty(spread) || spread, p);
        if (!copied) {
          if (await this.a.spreadMayDefine(prop.expression, "method", found.env, 0)) return null;
          continue;
        }
        const next = await this.initFrom(copied);
        if (!next || (next.property && from.property && next.property !== from.property)) return null;
        if (next.property) from = next;
        continue;
      }
      const name = nameText(ts, prop.name);
      if (name === null || name === "__proto__") return null;
      if (name !== "method") continue;
      const value = ts.isShorthandPropertyAssignment(prop) ? prop.name : ts.isPropertyAssignment(prop) ? prop.initializer : null;
      if (!value) return null;
      const member = await this.methodMember(value, p);
      if (member) {
        method = member.method;
        from = { property: member.key };
        continue;
      }
      method = await this.methodText(value);
      if (!HTTP_METHODS.has(method)) return null;
      from = {};
    }
    return { method: method ?? sent.method, ...from };
  }

  // Where the method comes from when `read`, as memberOf gives it, is the init or spread into it.
  async initFrom({ key, takes, fallback }) {
    if (key === null) return takes.includes("method") ? {} : { property: "method" };
    if (fallback && !(await this.methodlessLiteral(fallback))) return null;
    return { property: key, nested: true };
  }

  // What `expr` reads of the object the parameter `p` is: { key, fallback } a member, as `p.key` or a name a pattern
  // binds, `fallback` the pattern's default; { key: null, takes } the object, or the rest a pattern leaves without
  // the members `takes`. Null for anything else.
  async memberOf(expr, p) {
    const ts = this.ts;
    const declared = async (node) => (ts.isIdentifier(node) ? (await this.a.declsOf(node))[0] : null);
    const e = unwrap(ts, expr);
    if (ts.isPropertyAccessExpression(e)) {
      return (await declared(unwrap(ts, e.expression))) === p ? { key: e.name.text, fallback: null } : null;
    }
    const d = await declared(e);
    if (d === p) return { key: null, takes: [] };
    if (!d || !ts.isBindingElement(d) || !ts.isObjectBindingPattern(d.parent)) return null;
    const holder = d.parent.parent;
    if (holder !== p) {
      const taken = ts.isVariableDeclaration(holder) && this.a.isConstDeclaration(holder) && holder.initializer;
      if (!taken || (await declared(unwrap(ts, taken))) !== p) return null;
    }
    if (d.dotDotDotToken) {
      return { key: null, takes: d.parent.elements.filter((x) => x !== d).map((x) => nameText(ts, x.propertyName || x.name)) };
    }
    const key = nameText(ts, d.propertyName || d.name);
    return key === null ? null : { key, fallback: d.initializer || null };
  }

  // { key, method } where `value` is a member of the object `p` given as the method, recased or with a constant for
  // where it is not there, `method` that constant or null; else null.
  async methodMember(value, p) {
    const ts = this.ts;
    const e = unwrap(ts, value);
    const callee = ts.isCallExpression(e) && e.arguments.length === 0 && unwrap(ts, e.expression);
    if (callee && ts.isPropertyAccessExpression(callee) && /^to(Upper|Lower)Case$/.test(callee.name.text)) {
      return this.methodMember(callee.expression, p);
    }
    const op = ts.isBinaryExpression(e) ? e.operatorToken.kind : null;
    if (op === ts.SyntaxKind.QuestionQuestionToken || op === ts.SyntaxKind.BarBarToken) {
      const other = await this.methodText(e.right);
      const left = HTTP_METHODS.has(other) ? await this.methodMember(e.left, p) : null;
      return left && { key: left.key, method: left.method ?? other };
    }
    const read = await this.memberOf(e, p);
    if (!read || read.key === null) return null;
    if (!read.fallback) return { key: read.key, method: null };
    const method = await this.methodText(read.fallback);
    return HTTP_METHODS.has(method) ? { key: read.key, method } : null;
  }

  // Whether the const object `name` is is only given as `init` and has members other than `method` read or written.
  async onlyGiven(name, init) {
    const ts = this.ts;
    const decl = (await this.a.declsOf(name))[0];
    if (!decl || !ts.isVariableDeclaration(decl) || !this.a.isConstDeclaration(decl)) return false;
    for (const use of await this.a.valueUses(decl)) {
      const { node, parent } = parentThroughTransparent(ts, use);
      if (node === init) continue;
      if (!ts.isPropertyAccessExpression(parent) || parent.expression !== node || parent.name.text === "method") return false;
    }
    return true;
  }

  async forwardOptionsMethod(call, spec, fn, p) {
    const ts = this.ts;
    const arg = call.arguments[spec.optionsArg];
    if (call.arguments.slice(0, spec.optionsArg + 1).some((a) => ts.isSpreadElement(a))) {
      return { refuse: `spreads its arguments into ${spec.label}, so the method of its calls is not known` };
    }
    const found = arg && (await this.a.objectLiteralOf(arg, new Map(), 0));
    if (!found) return { refuse: `passes ${codeSpan(truncate(arg ? arg.getText() : "nothing", 60))} as the options of ${spec.label}, so the method of its calls is not known` };
    if (spec.methodProperty !== null) return this.methodOfForwardInit(found, spec, fn, p, spec.methodProperty);
    const set = await this.a.propertyValue(found.object, "method", found.env, 0, spec.defaultMethod);
    if (set.write) return { refuse: `${this.a.whyWritten(set.write, fn.getSourceFile())} in the options of ${spec.label}, so the method of its calls is not known` };
    if (set.value === null && !set.ambiguous) return { fixed: spec.defaultMethod };
    return { refuse: `passes method in the options of ${spec.label}, which an options client reads only with method_property, so the method of its calls is not known` };
  }

  async methodOfForwardInit({ object, env }, spec, fn, p, property = "method") {
    const ts = this.ts;
    const unknown = (why) => ({ refuse: `${why}, so the method of its calls is not known` });
    const spreads = [];
    for (const prop of object.properties) {
      if (!ts.isSpreadAssignment(prop)) continue;
      const param = await this.initParam(this.a.leftOfOrEmpty(unwrap(ts, prop.expression)) || prop.expression, fn, p);
      if (param) spreads.push({ prop, param });
    }
    if (spreads.length > 1) return unknown(`spreads two of its parameters into the init of ${spec.label}`);
    if (spreads.length === 1) {
      if (property !== "method") return unknown(`spreads one of its parameters into the options of ${spec.label}, which reads its method from ${codeSpan(property)}`);
      for (const prop of object.properties) {
        if (prop === spreads[0].prop) continue;
        if (ts.isSpreadAssignment(prop)) {
          if (await this.a.spreadMayDefine(prop.expression, "method", env, 0)) return unknown(`another spread in the init of ${spec.label} may set the method`);
          continue;
        }
        const key = await this.a.propertyName(prop, env);
        if (key === UNKNOWN_KEY || key === "method") return unknown(`the init it passes on to ${spec.label} sets the method beside its own init`);
      }
      return { initParam: spreads[0].param, method: spec.defaultMethod };
    }
    const prop = await this.a.propertyValue(object, property, env, 0, spec.defaultMethod);
    if (prop.write) return unknown(`${this.a.whyWritten(prop.write, fn.getSourceFile())} in the init of ${spec.label}`);
    if (prop.ambiguous) return unknown(`a ${prop.cause} in the init of ${spec.label} may set the method`);
    if (prop.value === null) return { fixed: spec.defaultMethod };
    const ctx = this.a.newContext({ propFlow: false, record: false });
    const texts = new Set();
    for (const v of await this.a.evalExpr(prop.value, env, ctx, 0)) {
      const parts = compress(v.parts);
      texts.add(parts.length === 1 && parts[0].text !== undefined ? parts[0].text.toUpperCase() : null);
    }
    const [method] = texts;
    if (texts.size !== 1 || method === null || !HTTP_METHODS.has(method)) {
      return unknown(`the method ${codeSpan(truncate(prop.value.getText(), 60))} in the init of ${spec.label} is not one constant`);
    }
    return { fixed: method };
  }

  // The parameter of `fn` other than its URL parameter `p` that `expr` names, or whose rest it is: the init without
  // members other than `method`, as in `const { skipAuth, ...rest } = init || {}`.
  async initParam(expr, fn, p) {
    const ts = this.ts;
    const e = unwrap(ts, expr);
    if (!ts.isIdentifier(e)) return null;
    const d = (await this.a.declsOf(e))[0];
    const rest = d && this.restOf(d);
    if (rest) {
      if (rest.takes) return null;
      if (ts.isParameter(rest.holder)) return rest.holder.parent === fn && rest.holder !== p ? rest.holder : null;
      const given = rest.holder.initializer && unwrap(ts, rest.holder.initializer);
      return given ? this.initParam(this.a.leftOfOrEmpty(given) || given, fn, p) : null;
    }
    const ok = d && ts.isParameter(d) && d.parent === fn && d !== p && ts.isIdentifier(d.name) && !d.dotDotDotToken;
    return ok ? d : null;
  }

  // An object literal that sets no method, not even through a spread. A write of the parameter or argument it is
  // given as is for the checks of that name.
  async methodlessLiteral(expr) {
    const e = unwrap(this.ts, expr);
    if (!this.ts.isObjectLiteralExpression(e)) return false;
    const prop = await this.a.literalProperty(e, "method");
    return prop.value === null && !prop.ambiguous;
  }

  // What the `baseURL` of each configured instance of the repository names (see serverOf), in the order of the
  // clients; null for any other client and where it is not read.
  async instanceServers() {
    const found = [];
    for (const spec of this.a.req.clients) {
      found.push(spec.kind === "instance" && spec.module !== null ? await this.instanceServer(spec) : null);
    }
    return found;
  }

  async instanceServer(spec) {
    const ts = this.ts;
    const [decl, ...more] = this.a.declarationsOf(spec);
    const made = decl && (ts.isExportAssignment(decl) ? decl.expression : decl.initializer);
    const call = made && unwrap(ts, made);
    if (more.length > 0 || !call || !ts.isCallExpression(call) || !call.arguments[0]) return null;
    const options = await this.a.constValue(call.arguments[0]);
    const value = ts.isObjectLiteralExpression(options) && this.writtenProperty(options, "baseURL");
    const server = value ? await this.serverOf(value) : null;
    if (!server) return null;
    const path = server.path.replace(/\/+$/, "");
    if (path !== "" && !/^\/(?!\/)[^?#]*$/.test(path)) return null;
    return { path, variables: [...new Set(server.variables)], hosts: [...new Set(server.hosts)] };
  }

  writtenProperty(literal, name) {
    const ts = this.ts;
    const property = literal.properties.find((p) => nameText(ts, p.name) === name);
    if (property && ts.isShorthandPropertyAssignment(property)) return property.name;
    return property && ts.isPropertyAssignment(property) ? property.initializer : null;
  }

  // The server the URL text `expr` names and the path after it: { path, variables, hosts }, `variables` the
  // environment variables the address comes from, each taken to hold an origin, and `hosts` those written out, ""
  // for the page's own. Null for anything else.
  async serverOf(expr, met = new Set()) {
    const ts = this.ts;
    const e = await this.a.constValue(expr);
    if (met.has(e)) return null;
    const on = new Set(met).add(e);
    if (ts.isStringLiteralLike(e)) return writtenServer(e.text);
    if (ts.isPropertyAccessExpression(e) || ts.isElementAccessExpression(e)) return this.serverOfMember(e, on);
    if (ts.isTemplateExpression(e) || this.a.isSum(e)) return this.serverOfPieces(this.a.joinedPieces(e), on);
    if (ts.isConditionalExpression(e)) {
      const first = await this.serverOf(e.whenTrue, on);
      const second = first && (await this.serverOf(e.whenFalse, on));
      return second && first.path.replace(/\/+$/, "") === second.path.replace(/\/+$/, "") ? joinedServers(first, second, second.path) : null;
    }
    const operator = ts.isBinaryExpression(e) ? e.operatorToken.kind : null;
    if (operator === ts.SyntaxKind.QuestionQuestionToken || operator === ts.SyntaxKind.BarBarToken) {
      // The left holds an origin where it is set, so the fallback names the path.
      const set = await this.serverOf(e.left, on);
      const other = set && set.path === "" ? await this.serverOf(e.right, on) : null;
      return other && joinedServers(set, other, other.path);
    }
    const callee = ts.isCallExpression(e) ? unwrap(ts, e.expression) : null;
    const [pattern, replacement] = callee ? e.arguments : [];
    // `.replace(/\/$/, "")` takes trailing slashes away.
    const strips = replacement && ts.isPropertyAccessExpression(callee) && callee.name.text === "replace" &&
      ts.isRegularExpressionLiteral(pattern) && /^\/\\\/\+?\$\/g?$/.test(pattern.text) && ts.isStringLiteralLike(replacement) && replacement.text === "";
    return strips ? this.serverOf(callee.expression, on) : null;
  }

  // serverOf of `process.env.X`, `import.meta.env.X`, the page's origin and a property of a const object.
  async serverOfMember(access, on) {
    const ts = this.ts;
    const key = ts.isPropertyAccessExpression(access) ? access.name : unwrap(ts, access.argumentExpression);
    if (!ts.isPropertyAccessExpression(access) && !ts.isStringLiteralLike(key)) return null;
    const object = unwrap(ts, access.expression);
    if (ts.isPropertyAccessExpression(object) && object.name.text === "env") {
      const root = unwrap(ts, object.expression);
      if (ts.isMetaProperty(root) || (ts.isIdentifier(root) && root.text === "process" && (await this.a.isUnshadowed(root)))) {
        return { path: "", variables: [key.text], hosts: [] };
      }
    }
    if (key.text === "origin" && PAGE_LOCATIONS.has(object.getText().replace(/\?/g, ""))) return { path: "", variables: [], hosts: [""] };
    const held = await this.a.constValue(object);
    const value = ts.isObjectLiteralExpression(held) && this.writtenProperty(held, key.text);
    return value ? this.serverOf(value, on) : null;
  }

  // serverOf of the pieces of a template or a sum: a server, then constant text.
  async serverOfPieces(pieces, on) {
    const ts = this.ts;
    const [first, ...rest] = pieces.filter((piece) => piece.text !== "");
    const server = first && (first.expr ? await this.serverOf(first.expr, on) : writtenServer(first.text));
    if (!server) return null;
    let { path } = server;
    for (const piece of rest) {
      const value = piece.expr && (await this.a.constValue(piece.expr));
      if (value && !ts.isStringLiteralLike(value)) return null;
      path += value ? value.text : piece.text;
    }
    return { ...server, path };
  }
}

// serverOf of a string: a URL with a server written out, a path, or "".
function writtenServer(text) {
  const written = WRITTEN_SERVER_RE.exec(text);
  if (written) return { path: written[2] || "", variables: [], hosts: [written[1]] };
  return text === "" || /^\/(?!\/)[^?#]*$/.test(text) ? { path: text, variables: [], hosts: [""] } : null;
}

function joinedServers(first, second, path) {
  return { path, variables: [...first.variables, ...second.variables], hosts: [...first.hosts, ...second.hosts] };
}

module.exports = { InitReading };
