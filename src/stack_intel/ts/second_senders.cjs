"use strict";
// Where a client's URL goes into something that sends it besides the requests the scan reads as the client's: each with
// the method it is written to send, null where that cannot be told. Only what is seen to send counts; any other use of
// the URL says nothing, so an answer is only ever made stricter.

const { calledMember, nameText, unwrap, walkNodes } = require("./common.cjs");

const SENDING_VERBS = new Set(["post", "patch", "postForm", "patchForm"]);
// Collections have these too, so their receiver has to be seen to send.
const STORE_VERBS = new Set(["put", "delete", "putForm"]);
const SENDER_WORDS = new Set(["http", "https", "api", "client", "sdk", "axios", "request"]);
const PACKAGE = /^(?!@\/)[^./~#]/;
const JQUERY_METHODS = new Map([["post", "POST"], ["get", "GET"], ["getJSON", "GET"], ["ajax", null]]);
const URL_KEYS = ["url", "uri", "endpoint", "path"];
const LOG_NAMES = new Set(["trace", "debug", "info", "log", "warn", "error"]);
const PREFLIGHTS = new Set(["HEAD", "OPTIONS"]);
const INSTALLED = /[\\/]node_modules[\\/]/;

// A frame is one function the URL is followed into: the client's, or one of the program it hands the URL to. `url` and
// `init` are its parameters that hold the two, `urlAt` and `initAt` their places in its arguments.
class SecondSenders {
  constructor(analyzer) {
    this.a = analyzer;
    this.ts = analyzer.ts;
  }

  // The sets, as initCopy answers, of the second senders in the function `fn` of the client `spec` whose init is `k`.
  async setsOf(fn, k, spec, property) {
    const named = spec.kind === "call" || spec.kind === "method";
    const url = named ? fn.parameters[spec.urlArg] : k;
    if (!url) return [];
    const client = { k, spec, property };
    const frame = { url, init: k, urlAt: named ? spec.urlArg : fn.parameters.indexOf(k), initAt: named ? (spec.initArg ?? -1) : fn.parameters.indexOf(k), inner: false };
    const sets = [];
    for (const node of this.sites(fn)) {
      const found = await this.sentBy(node, frame, client, new Set());
      if (found.length === 0) continue;
      const where = await this.a.reachedWhen(node, fn, k, property);
      sets.push(...this.a.within({ holders: [], sets: found }, where).sets);
    }
    return sets;
  }

  sites(fn) {
    const ts = this.ts;
    const out = [];
    walkNodes(ts, ts.bodyOf(fn), (n) => {
      if (ts.isCallExpression(n) || ts.isNewExpression(n) || (ts.isBinaryExpression(n) && n.operatorToken.kind === ts.SyntaxKind.EqualsToken)) out.push(n);
      return true;
    });
    return out;
  }

  // The sets of what `node` of a frame sends; `seen`: the parameters already followed into.
  async sentBy(node, frame, client, seen) {
    const out = [];
    if (this.ts.isBinaryExpression(node)) await this.writtenBeside(node, frame, client, out);
    else if (this.ts.isNewExpression(node)) await this.handedObjects(node, frame, client, out);
    else {
      const helper = !(await this.a.knownClientCall(node)) && (await this.a.helperOf(node));
      const own = helper && this.isOwn(helper.fn) ? helper.fn : null;
      if (own) await this.throughHelper(node, own, frame, client, seen, out);
      else await this.outsideCall(node, frame, client, out);
      await this.handedFunctions(node, frame, client, seen, out);
      await this.requestBeside(node, own, frame, client, out);
    }
    return out;
  }

  // A function of the program. What is installed is a package's, read by how it is called.
  isOwn(fn) {
    const sf = fn.getSourceFile();
    return !sf.isDeclarationFile && !INSTALLED.test(sf.fileName);
  }

  // The request `call` is read as, else null.
  async requestOf(call) {
    const known = await this.a.requestIn(call);
    return known && typeof known.spec === "object" ? known : this.a.packageRequest(call);
  }

  send(out, at, method) {
    if (!PREFLIGHTS.has(method)) out.push({ ...this.a.setAt(at, method, false), sender: true });
  }

  // Whether the frame's URL goes into `expr` as what is sent to, also reshaped or at the end of a longer path.
  async takesUrl(expr, frame, client, env = new Map()) {
    return Boolean(expr) && (await this.a.namesParam(expr, frame.url)) && (await this.a.carriesUrl(expr, env, frame.url, client.spec.basePath, true));
  }

  // A function of the program that is handed the URL is read as the client is.
  async throughHelper(call, fn, frame, client, seen, out) {
    const ts = this.ts;
    const args = call.arguments;
    if (args.length === 1 && ts.isSpreadElement(args[0])) {
      // `send(...arguments)` and `send(...args)` hand on what the frame was given, in its places.
      const spread = unwrap(ts, args[0].expression);
      const whole = ts.isIdentifier(spread) && (spread.text === "arguments" || (frame.url.dotDotDotToken && (await this.a.declsOf(spread))[0] === frame.url));
      if (whole) await this.followInto(fn, frame.urlAt, frame.initAt, client, seen, out);
      return;
    }
    for (const [at, arg] of args.entries()) {
      if (await this.takesUrl(arg, frame, client)) await this.followInto(fn, at, await this.initPlace(args, at, frame, client), client, seen, out);
    }
  }

  // The place among `args` of the one made of the frame's init, rather than `urlAt` where one object holds both.
  async initPlace(args, urlAt, frame, client) {
    if (!frame.init) return -1;
    let held = -1;
    for (const [at, arg] of args.entries()) {
      if (!(await this.takesInit(arg, frame, client))) continue;
      if (at !== urlAt) return at;
      held = at;
    }
    return held;
  }

  async followInto(fn, urlAt, initAt, client, seen, out) {
    const url = fn.parameters[urlAt];
    if (!url || !this.ts.bodyOf(fn) || seen.has(url)) return;
    seen.add(url);
    const frame = { url, init: fn.parameters[initAt] || null, urlAt, initAt, inner: true };
    for (const node of this.sites(fn)) out.push(...(await this.sentBy(node, frame, client, seen)));
  }

  // `withRetry(postJson, url, init)`: a function of the program handed on beside the URL may be what requests it.
  async handedFunctions(call, frame, client, seen, out) {
    const fns = [];
    const rest = [];
    for (const arg of call.arguments) {
      const fn = await this.namedFunction(arg);
      if (fn) fns.push(fn);
      else rest.push(arg);
    }
    if (fns.length === 0) return;
    let urlAt = -1;
    for (const [at, arg] of rest.entries()) if (urlAt < 0 && (await this.takesUrl(arg, frame, client))) urlAt = at;
    if (urlAt < 0) return;
    // Taken to be called with the other arguments, in their order.
    const initAt = await this.initPlace(rest, urlAt, frame, client);
    for (const fn of fns) await this.followInto(fn, urlAt, initAt, client, seen, out);
  }

  async namedFunction(arg) {
    const ts = this.ts;
    const e = unwrap(ts, arg);
    if (!ts.isIdentifier(e) && !ts.isPropertyAccessExpression(e)) return null;
    const decl = (await this.a.declsOf(this.a.calleeName(e)))[0];
    const fn = this.a.functionOfDecl(decl);
    return fn && this.isOwn(fn) ? fn : null;
  }

  // A call of nothing the program declares: what it sends is known only by how it is written.
  async outsideCall(call, frame, client, out) {
    const ts = this.ts;
    // A request the client makes itself is judged where its init is read.
    if (!frame.inner && (await this.requestOf(call))) return;
    const callee = unwrap(ts, call.expression);
    const name = this.a.calleeName(callee)?.text;
    const [first, second] = call.arguments;
    const opened = await this.a.xhrUrl(call);
    if (opened) {
      const method = (await this.takesUrl(opened, frame, client)) ? await this.methodAsWritten(first, frame, client) : undefined;
      if (method !== undefined) this.send(out, call, method);
      return;
    }
    if (calledMember(ts, call) === "Object.assign" && (await this.isRestElement(first, frame))) {
      for (const source of call.arguments.slice(1)) {
        const method = await this.methodIn(source, frame, client);
        if (method !== undefined) this.send(out, call, method);
      }
      return;
    }
    const receiver = ts.isPropertyAccessExpression(callee) || ts.isElementAccessExpression(callee) ? callee.expression : null;
    if (receiver) {
      if (name === "sendBeacon") {
        if (await this.takesUrl(first, frame, client)) this.send(out, call, "POST");
        return;
      }
      if (await this.isJQuery(receiver)) {
        await this.jquery(call, name, frame, client, out);
        return;
      }
      const verb = SENDING_VERBS.has(name) || (STORE_VERBS.has(name) && (await this.isSender(receiver)));
      if (verb && (await this.takesUrl(first, frame, client))) {
        this.send(out, call, name.replace(/Form$/, "").toUpperCase());
        return;
      }
    }
    if (this.isLog(callee, name)) return;
    if (second && (await this.takesUrl(first, frame, client))) {
      const method = await this.methodIn(second, frame, client);
      if (method !== undefined) this.send(out, call, method);
    }
    await this.handedObjects(call, frame, client, out);
  }

  isLog(callee, name) {
    const ts = this.ts;
    const receiver = (ts.isPropertyAccessExpression(callee) || ts.isElementAccessExpression(callee)) && unwrap(ts, callee.expression);
    return LOG_NAMES.has(name) || Boolean(receiver && ts.isIdentifier(receiver) && receiver.text === "console");
  }

  // The method `expr` writes: undefined where it is the caller's, or a helper's to choose; null where neither that nor
  // the text tells it.
  async methodAsWritten(expr, frame, client) {
    const e = await this.a.constValue(expr);
    if (this.ts.isStringLiteralLike(e)) return e.text.toUpperCase();
    if (await this.takesInit(expr, frame, client)) return undefined;
    return frame.inner && (await this.chosenOutside(expr, frame)) ? undefined : null;
  }

  // Whether `expr` comes of a parameter of a helper's other than the one for its init.
  async chosenOutside(expr, frame) {
    const params = await this.a.mentionedParams(expr, null);
    params.delete(frame.init);
    return params.size > 0;
  }

  // Whether the frame's init, whole or its method, goes into `expr`, also through what holds a part of it. A client of
  // `...args` has its init among them.
  async takesInit(expr, frame, client, met = new Set()) {
    const ts = this.ts;
    const rest = frame.url.dotDotDotToken ? frame.url : null;
    if (!frame.init && !rest) return false;
    const ids = [];
    walkNodes(ts, expr, (n) => {
      if (ts.isIdentifier(n)) ids.push(n);
      return true;
    });
    for (const id of ids) {
      const decl = (await this.a.declsOf(id))[0];
      if (!decl) continue;
      let root = decl;
      while (ts.isBindingElement(root)) root = root.parent.parent;
      // A name taken apart holds the method only if it is the method's, or what is left.
      if (root !== decl && !decl.dotDotDotToken && nameText(ts, decl.propertyName || decl.name) !== client.property) continue;
      if (root === frame.init || root === rest) {
        if (root !== decl || this.isWholeOrMethod(id, root === rest, frame, client)) return true;
      } else if (ts.isVariableDeclaration(root) && !met.has(root) && !root.getSourceFile().isDeclarationFile) {
        met.add(root);
        const values = [root.initializer, ...(root === decl ? (await this.a.assignmentsOf(root)).map((write) => write.value) : [])];
        for (const value of values) if (value && (await this.takesInit(value, frame, client, met))) return true;
      }
    }
    return false;
  }

  // Whether the use `node` of the init leaves it whole or reads its method, not another of its members. With `rest`,
  // `node` holds all the arguments.
  isWholeOrMethod(node, rest, frame, client) {
    const ts = this.ts;
    let at = node;
    while (ts.isParenthesizedExpression(at.parent) || ts.isNonNullExpression(at.parent) || ts.isAsExpression(at.parent)) at = at.parent;
    const up = at.parent;
    if (ts.isPropertyAccessExpression(up) && up.expression === at) return !rest && up.name.text === client.property;
    if (!ts.isElementAccessExpression(up) || up.expression !== at) return true;
    const key = unwrap(ts, up.argumentExpression);
    if (rest) return !ts.isNumericLiteral(key) || (Number(key.text) !== frame.urlAt && this.isWholeOrMethod(up, false, frame, client));
    return !ts.isStringLiteralLike(key) || key.text === client.property;
  }

  // `methodAsWritten` of the method the object `expr` spells; undefined where it spells none for certain.
  async methodIn(expr, frame, client) {
    const literal = expr && (await this.a.constValue(expr));
    if (!literal || !this.ts.isObjectLiteralExpression(literal)) return undefined;
    const found = await this.a.literalProperty(literal, client.property);
    return found.value && !found.ambiguous ? this.methodAsWritten(found.value, frame, client) : undefined;
  }

  // An object handed out that holds the URL and a method, as `{ url, method }` for a queue or a worker.
  async handedObjects(node, frame, client, out) {
    const ts = this.ts;
    const name = this.a.calleeName(unwrap(ts, node.expression))?.text;
    // What an error holds is not sent, and a text made of an object is a key or a message.
    if (name?.endsWith("Error") || ts.isThrowStatement(node.parent) || (ts.isCallExpression(node) && calledMember(ts, node) === "JSON.stringify")) return;
    for (const arg of node.arguments || []) {
      const literal = await this.a.constValue(arg);
      if (!ts.isObjectLiteralExpression(literal)) continue;
      const members = new Map();
      for (const p of literal.properties) {
        if (ts.isPropertyAssignment(p)) members.set(nameText(ts, p.name), p.initializer);
        else if (ts.isShorthandPropertyAssignment(p)) members.set(p.name.text, p.name);
      }
      const url = URL_KEYS.map((key) => members.get(key)).find(Boolean);
      if (!members.has("method") || !(await this.takesUrl(url, frame, client))) continue;
      const method = await this.methodAsWritten(members.get("method"), frame, client);
      if (method !== undefined) this.send(out, node, method);
    }
  }

  async isJQuery(receiver) {
    const e = unwrap(this.ts, receiver);
    if (!this.ts.isIdentifier(e)) return false;
    if (e.text === "$" || e.text === "jQuery") return true;
    const own = await this.a.rawDeclOf(e);
    return Boolean(own) && this.a.packageTaken(own)?.from === "jquery";
  }

  // `$.post(url, …)`, `$.ajax(settings)` and `$.ajax(url, settings)`.
  async jquery(call, name, frame, client, out) {
    const ts = this.ts;
    const [first, second] = call.arguments;
    // `takesUrl` reads the `url` of settings handed as one object.
    if (!JQUERY_METHODS.has(name) || !(await this.takesUrl(first, frame, client))) return;
    const settings = await this.a.constValue(name === "ajax" && second ? second : first);
    let method = JQUERY_METHODS.get(name);
    if (ts.isObjectLiteralExpression(settings)) {
      const named = settings.properties.findLastIndex((p) => p.name && ["method", "type"].includes(nameText(ts, p.name)));
      // What is spread after may give the method, or change it.
      if (settings.properties.findLastIndex((p) => ts.isSpreadAssignment(p)) > named) return;
      const member = settings.properties[named];
      if (member) method = await this.methodAsWritten(member.initializer || member.name, frame, client);
      else method ??= "GET";
    } else if (name === "ajax") {
      // Settings held by anything else say what is sent; `$.ajax(url)` alone is a GET.
      if (second || (await this.takesInit(settings, frame, client))) return;
      method = "GET";
    }
    if (method !== undefined) this.send(out, call, method);
  }

  // Whether `receiver` is seen to send: by its name, or as what a package gives.
  async isSender(receiver) {
    const ts = this.ts;
    const e = unwrap(ts, receiver);
    const name = this.a.calleeName(ts.isCallExpression(e) ? unwrap(ts, e.expression) : e)?.text;
    if (!name) return false;
    const words = name.split(/[_$]+|(?<=[a-z\d])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])/).filter(Boolean).map((word) => word.toLowerCase());
    while (words.length > 1 && ["service", "instance"].includes(words.at(-1))) words.pop();
    if (SENDER_WORDS.has(words.at(-1))) return true;
    const from = ts.isIdentifier(e) ? await this.packageOf(e) : null;
    return from !== null && !/cache/i.test(`${name} ${from}`);
  }

  // The package that `id` is, imported whole, or an instance of, as `new Client()` and `got.create()`; else null.
  async packageOf(id) {
    const ts = this.ts;
    const decl = await this.a.rawDeclOf(id);
    let taken = this.a.packageTaken(decl);
    if (taken) return ["default", "*"].includes(taken.exported) && PACKAGE.test(taken.from) ? taken.from : null;
    if (!decl || !ts.isVariableDeclaration(decl) || !decl.initializer) return null;
    const made = unwrap(ts, decl.initializer);
    const callee = ts.isCallExpression(made) && unwrap(ts, made.expression);
    let maker = ts.isNewExpression(made) ? unwrap(ts, made.expression) : null;
    if (callee && ts.isPropertyAccessExpression(callee) && callee.name.text === "create") maker = callee.expression;
    while (maker && ts.isPropertyAccessExpression(maker)) maker = unwrap(ts, maker.expression);
    if (!maker || !ts.isIdentifier(maker)) return null;
    taken = this.a.packageTaken(await this.a.rawDeclOf(maker));
    return taken && PACKAGE.test(taken.from) ? taken.from : null;
  }

  async isRestElement(expr, frame) {
    const ts = this.ts;
    const e = expr && unwrap(ts, expr);
    if (!frame.url.dotDotDotToken || !e || !ts.isElementAccessExpression(e)) return false;
    const at = unwrap(ts, e.argumentExpression);
    const holder = unwrap(ts, e.expression);
    return ts.isNumericLiteral(at) && Number(at.text) !== frame.urlAt && ts.isIdentifier(holder) && (await this.a.declsOf(holder))[0] === frame.url;
  }

  // `form.action = url`, and a method written on what a rest parameter holds before it is spread on.
  async writtenBeside(node, frame, client, out) {
    const ts = this.ts;
    const left = unwrap(ts, node.left);
    const member = ts.isPropertyAccessExpression(left) ? left.name.text : null;
    if (member === "action" && (await this.isForm(left.expression))) {
      if (await this.takesUrl(node.right, frame, client)) this.send(out, node, null);
      return;
    }
    if (member === client.property && (await this.isRestElement(left.expression, frame))) {
      const method = await this.methodAsWritten(node.right, frame, client);
      if (method !== undefined) this.send(out, node, method);
    } else if (await this.isRestElement(left, frame)) {
      const method = await this.methodIn(node.right, frame, client);
      if (method !== undefined) this.send(out, node, method);
    }
  }

  // A form, by a name that says so, as `document.forms[0]`, or as it is typed or made.
  async isForm(expr) {
    const ts = this.ts;
    if (/\bHTMLFormElement\b/.test(expr.getText())) return true;
    const isFormName = (name) => /^forms?(?![a-z])|Forms?(?![a-z])|_forms?(?![a-z])/.test(name);
    let e = unwrap(ts, expr);
    while (ts.isPropertyAccessExpression(e) || ts.isElementAccessExpression(e) || ts.isCallExpression(e)) {
      if (ts.isPropertyAccessExpression(e) && isFormName(e.name.text)) return true;
      e = unwrap(ts, e.expression);
    }
    if (!ts.isIdentifier(e)) return false;
    if (isFormName(e.text)) return true;
    const decl = (await this.a.declsOf(e))[0];
    if (decl?.type && /\bHTMLFormElement\b/.test(decl.type.getText())) return true;
    if (!decl || !ts.isVariableDeclaration(decl)) return false;
    for (const value of [decl.initializer, ...(await this.a.assignmentsOf(decl)).map((write) => write.value)]) {
      const made = value && unwrap(ts, value);
      if (made && ts.isCallExpression(made) && calledMember(ts, made) === "document.createElement" && made.arguments[0]?.text === "form") return true;
    }
    return false;
  }

  // A request of the URL that says nothing to the reading of the client's init: one that a function handed the URL makes
  // with a method of its own, and one made with an init from somewhere that may set the method, as `options("DELETE")`.
  async requestBeside(call, own, frame, client, out) {
    const ts = this.ts;
    const known = await this.requestOf(call);
    // A verb of nothing the program declares is counted by `outsideCall`.
    if (!known || (known.verb && known.verb !== "request")) return;
    const init = this.a.initArgument(known.call, known.spec, known.verb);
    const bare = init && unwrap(ts, init);
    const elsewhere = Boolean(bare) && (await this.isFromElsewhere(bare, frame, client));
    // In the client itself, any other request is judged where the client's init is read.
    if (!elsewhere && (!frame.inner || own)) return;
    const sent = await this.a.requestUrl(known.call, known.spec, known.verb);
    if (!sent || !(await this.takesUrl(sent.expr, frame, client, sent.env))) return;
    if (elsewhere) {
      if (!(await this.a.spreadMayDefine(bare, client.property, new Map(), 0))) return;
      if (!frame.inner && (await this.a.initUseOfCall(known.call, known, client.k, client.spec))) return;
      out.push({ ...this.a.setAt(call, null, false), may: true });
    } else {
      // One the helper makes of anything but a text is judged where the client's own init is read.
      const method = await this.methodIn(bare, frame, client);
      if (typeof method === "string") this.send(out, call, method);
    }
  }

  // Whether `init` is what a call gives, or a member of what no function holds, as `window.defaults`, and neither the
  // caller's init nor its method goes into it.
  async isFromElsewhere(init, frame, client) {
    const ts = this.ts;
    let e = await this.a.constValue(init);
    if (ts.isAwaitExpression(e)) e = unwrap(ts, e.expression);
    if (!ts.isCallExpression(e)) {
      if (!ts.isPropertyAccessExpression(e) && !ts.isElementAccessExpression(e)) return false;
      while (ts.isPropertyAccessExpression(e) || ts.isElementAccessExpression(e)) e = unwrap(ts, e.expression);
      if (!ts.isIdentifier(e)) return false;
      const decl = (await this.a.declsOf(e))[0];
      if (decl && this.a.enclosingFunction(decl)) return false;
    }
    if (await this.takesInit(init, frame, client)) return false;
    return !frame.inner || !(await this.chosenOutside(init, frame));
  }
}

module.exports = { SecondSenders };
