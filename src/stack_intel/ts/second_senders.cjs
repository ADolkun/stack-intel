"use strict";
// Where a client's URL goes into a sender that is spelled out, besides the requests the scan reads as the client's, with
// the method written there. Nothing is inferred: any other use of the URL leaves the answer as it is, and so does a
// sender that a condition on the method may keep a caller from, where that condition is not read.

const { calledMember, nameText, unwrap, walkNodes } = require("./common.cjs");

const VERBS = new Set(["get", "post", "put", "patch", "delete", "postForm", "putForm", "patchForm"]);
// The packages whose verb members are read as senders, besides Angular's `HttpClient`.
const HTTP_LIBRARIES = new Set(["axios", "redaxios", "ky", "got", "superagent", "ofetch", "umi-request"]);
// What makes an instance of one, as `axios.create()` and `ky.extend()`.
const MAKERS = new Set(["create", "extend"]);
const JQUERY_METHODS = new Map([["post", "POST"], ["get", "GET"], ["getJSON", "GET"], ["ajax", null]]);
const URL_KEYS = ["url", "uri", "endpoint", "path"];
const LOG_NAMES = new Set(["trace", "debug", "info", "log", "warn", "error"]);
const METHODS = new Set(["GET", "POST", "PUT", "PATCH", "DELETE"]);
const EXTENDS = new Set(["$.extend", "jQuery.extend"]);
const INSTALLED = /[\\/]node_modules[\\/]/;

// A frame is one function the URL is followed into: the client's, or one of the program it hands the URL to. `url` is
// its parameter that holds it, `urlAt` that one's place in its arguments, `inits` the parameters that may hold the
// init: the client's own, and in a helper every other one.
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
    const client = { spec, property, taken: new Map() };
    const frame = { url, urlAt: named ? spec.urlArg : fn.parameters.indexOf(k), inner: false, inits: [k] };
    const sets = [];
    for (const node of this.sites(fn)) {
      const found = await this.sentBy(node, frame, client, new Set());
      if (found.length === 0) continue;
      const where = await this.a.initReading.reachedWhen(node, fn, k, property);
      for (const test of where.tests) test.mustRead = await this.readsMethod(test.condition || test.on, frame, property);
      sets.push(...this.a.initReading.within({ holders: [], sets: found }, where).sets);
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
    if (this.ts.isBinaryExpression(node)) await this.formAction(node, frame, client, out);
    else if (this.ts.isNewExpression(node)) await this.handedObjects(node, frame, client, out);
    else {
      const helper = !(await this.a.knownClientCall(node)) && (await this.a.helperOf(node));
      if (helper && this.isOwn(helper.fn)) await this.throughHelper(node, helper.fn, frame, client, seen, out);
      else await this.outsideCall(node, frame, client, out);
      await this.handedFunctions(node, frame, client, seen, out);
    }
    return out;
  }

  // A function of the program. What is installed is a package's, read by how it is called.
  isOwn(fn) {
    const sf = fn.getSourceFile();
    return !sf.isDeclarationFile && !INSTALLED.test(sf.fileName);
  }

  send(out, at, method) {
    out.push({ ...this.a.initReading.setAt(at, method, false), sender: true });
  }

  // Whether the frame's URL goes into `expr` as what is sent to, also reshaped or at the end of a longer path.
  async takesUrl(expr, frame, client) {
    if (!expr || !(await this.a.initReading.namesParam(expr, frame.url))) return false;
    // A const reads the same wherever it is named, and a chain of rewrites is slow to read.
    const e = unwrap(this.ts, expr);
    const decl = this.ts.isIdentifier(e) && (await this.a.declsOf(e))[0];
    const key = decl && this.a.isConstDeclaration(decl) ? decl : e;
    let found = client.taken.get(key);
    if (!found) client.taken.set(key, (found = new Map()));
    if (!found.has(frame.url)) found.set(frame.url, await this.a.initReading.carriesUrl(e, new Map(), frame.url, client.spec.basePath, true));
    return found.get(frame.url);
  }

  // A function of the program that is handed the URL is read as the client is.
  async throughHelper(call, fn, frame, client, seen, out) {
    const ts = this.ts;
    const args = call.arguments;
    if (args.length === 1 && ts.isSpreadElement(args[0])) {
      // `send(...arguments)` and `send(...args)` hand on what the frame was given, in its places.
      const spread = unwrap(ts, args[0].expression);
      const whole = ts.isIdentifier(spread) && (spread.text === "arguments" || (frame.url.dotDotDotToken && (await this.a.declsOf(spread))[0] === frame.url));
      if (whole) await this.followInto(fn, frame.urlAt, client, seen, out);
      return;
    }
    for (const [at, arg] of args.entries()) if (await this.takesUrl(arg, frame, client)) await this.followInto(fn, at, client, seen, out);
  }

  async followInto(fn, urlAt, client, seen, out) {
    const url = fn.parameters[urlAt];
    if (!url || !this.ts.bodyOf(fn) || seen.has(url)) return;
    seen.add(url);
    const frame = { url, urlAt, inner: true, inits: fn.parameters.filter((p) => p !== url) };
    for (const node of this.sites(fn)) {
      // No caller's method is followed into a helper, so what a condition on it picks is not counted.
      if (!(await this.pickedByMethod(node, fn, frame, client.property))) out.push(...(await this.sentBy(node, frame, client, seen)));
    }
  }

  async pickedByMethod(node, fn, frame, property) {
    for (const { condition, clause } of this.a.conditionsAbove(node, fn)) {
      const tested = clause ? clause.parent.parent.expression : condition;
      if (tested && (await this.readsMethod(tested, frame, property))) return true;
    }
    return false;
  }

  // Whether `node`, of a condition, reads the method: a member or a name of it, also through a variable that holds what
  // was read, or, in the condition itself, a call handed the init whole.
  async readsMethod(node, frame, property, inCondition = true, met = new Set()) {
    const ts = this.ts;
    if ((ts.isPropertyAccessExpression(node) || ts.isElementAccessExpression(node)) && this.a.calleeName(node)?.text === property) return true;
    if (ts.isIdentifier(node)) {
      if (node.text === property) return true;
      const decl = (await this.a.declsOf(node))[0];
      if (!decl || met.has(decl)) return false;
      met.add(decl);
      if (ts.isBindingElement(decl)) return nameText(ts, decl.propertyName || decl.name) === property;
      return ts.isVariableDeclaration(decl) && Boolean(decl.initializer) && (await this.readsMethod(decl.initializer, frame, property, false, met));
    }
    if (inCondition && ts.isCallExpression(node) && (await this.initAmong(node.arguments, frame, property))) return true;
    const children = [];
    if (ts.isPropertyAssignment(node)) children.push(node.initializer);
    // What another member is read of is not itself tested, as the answer `r` of `r.status`.
    else if (ts.isPropertyAccessExpression(node) && ts.isIdentifier(node.expression) && !["toUpperCase", "toLowerCase"].includes(node.name.text)) return node.expression.text === property;
    else ts.forEachChild(node, (child) => void children.push(child));
    for (const child of children) if (await this.readsMethod(child, frame, property, inCondition, met)) return true;
    return false;
  }

  // Whether the init, or a copy of it, is one of `args`.
  async initAmong(args, frame, property) {
    for (const arg of args) {
      const given = this.ts.isSpreadElement(arg) ? arg.expression : arg;
      for (const init of frame.inits) if (await this.a.initReading.isInit(given, init, property)) return true;
    }
    return false;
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
    // Taken to be called with the other arguments, in their order.
    for (const [at, arg] of rest.entries()) {
      if (!(await this.takesUrl(arg, frame, client))) continue;
      for (const fn of fns) await this.followInto(fn, at, client, seen, out);
      return;
    }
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
    const callee = unwrap(ts, call.expression);
    const name = this.a.calleeName(callee)?.text;
    const [first, second] = call.arguments;
    const opened = await this.a.initReading.xhrUrl(call, true);
    if (opened) {
      const method = (await this.takesUrl(opened, frame, client)) ? await this.methodAsWritten(first) : undefined;
      if (method !== undefined) this.send(out, call, method);
      return;
    }
    const receiver = ts.isPropertyAccessExpression(callee) || ts.isElementAccessExpression(callee) ? callee.expression : null;
    if (receiver) {
      if (name === "sendBeacon" && this.a.calleeName(unwrap(ts, receiver))?.text === "navigator") {
        if (await this.takesUrl(first, frame, client)) this.send(out, call, "POST");
        return;
      }
      if (await this.isJQuery(receiver)) {
        await this.jquery(call, name, frame, client, out);
        return;
      }
      if (VERBS.has(name) && (await this.takesUrl(first, frame, client)) && (await this.isHttpLibrary(receiver))) {
        this.send(out, call, name.replace(/Form$/, "").toUpperCase());
        return;
      }
    }
    // A request the client makes itself is judged where its init is read.
    if (!frame.inner && ((await this.a.initReading.requestIn(call)) || (await this.a.initReading.packageRequest(call)))) return;
    if (this.isLog(callee, name)) return;
    // A method written beside the init is a default that the caller's may replace.
    if (second && !(await this.initAmong(call.arguments, frame, client.property)) && (await this.takesUrl(first, frame, client))) {
      const method = await this.methodIn(second, client.property, frame);
      if (method !== undefined) this.send(out, call, method);
    }
    await this.handedObjects(call, frame, client, out);
  }

  isLog(callee, name) {
    const ts = this.ts;
    const receiver = (ts.isPropertyAccessExpression(callee) || ts.isElementAccessExpression(callee)) && unwrap(ts, callee.expression);
    return LOG_NAMES.has(name) || Boolean(receiver && ts.isIdentifier(receiver) && receiver.text === "console");
  }

  // The method `expr` spells; else undefined.
  async methodAsWritten(expr) {
    const e = await this.a.constValue(expr);
    const text = this.ts.isStringLiteralLike(e) ? e.text.toUpperCase() : undefined;
    return METHODS.has(text) ? text : undefined;
  }

  // The object literal `expr` is or names; else null. A name whose `keys` are written, or that is assigned onto after it
  // is made, spells none: what it holds when sent is not what stands there.
  async objectSpelled(expr, keys, frame) {
    const ts = this.ts;
    const literal = await this.a.constValue(expr);
    if (!ts.isObjectLiteralExpression(literal)) return null;
    const name = unwrap(ts, expr);
    if (!ts.isIdentifier(name)) return literal;
    const decl = (await this.a.declsOf(name))[0];
    for (const key of keys) if (await this.a.memberWrites.findWrite([decl, literal], key)) return null;
    for (const call of this.a.fileFacts(decl.getSourceFile()).calls) {
      const [onto, ...rest] = call.arguments;
      if (!onto || !ts.isIdentifier(onto) || (await this.a.declsOf(onto))[0] !== decl) continue;
      if (EXTENDS.has(calledMember(ts, call)) || (await this.initAmong(rest, frame, keys[0]))) return null;
    }
    return literal;
  }

  // The method the object `expr` spells under `property`, with nothing spread over it; else undefined.
  async methodIn(expr, property, frame) {
    const literal = await this.objectSpelled(expr, [property], frame);
    if (!literal) return undefined;
    const found = await this.a.literalProperty(literal, property);
    return found.value && !found.ambiguous ? this.methodAsWritten(found.value) : undefined;
  }

  // An object handed out that holds the URL and a method, as `{ url, method: "PUT" }` for a queue or a worker.
  async handedObjects(node, frame, client, out) {
    const ts = this.ts;
    const name = this.a.calleeName(unwrap(ts, node.expression))?.text;
    // What an error holds is not sent, a text made of an object is a key or a message, and what `Object.assign` or a
    // call handed the init makes may take another method.
    const made = ts.isCallExpression(node) && calledMember(ts, node);
    if (name?.endsWith("Error") || ts.isThrowStatement(node.parent) || made === "JSON.stringify" || made === "Object.assign") return;
    if (await this.initAmong(node.arguments || [], frame, "method")) return;
    for (const arg of node.arguments || []) {
      const literal = await this.objectSpelled(arg, ["method"], frame);
      if (!literal) continue;
      const method = await this.methodIn(literal, "method", frame);
      if (method === undefined) continue;
      let url = null;
      for (const key of URL_KEYS) url ||= (await this.a.literalProperty(literal, key)).value;
      if (await this.takesUrl(url, frame, client)) this.send(out, node, method);
    }
  }

  async isJQuery(receiver) {
    let e = unwrap(this.ts, receiver);
    if (this.ts.isPropertyAccessExpression(e) && (await this.a.isGlobalObject(e.expression))) e = e.name;
    if (!this.ts.isIdentifier(e)) return false;
    if (e.text === "$" || e.text === "jQuery") return true;
    const own = await this.a.rawDeclOf(e);
    return Boolean(own) && this.a.packageTaken(own)?.from === "jquery";
  }

  // `$.post(url, …)`, and settings that write their `method` or `type`, as of `$.ajax(url, settings)`.
  async jquery(call, name, frame, client, out) {
    const ts = this.ts;
    const [first, second] = call.arguments;
    // `takesUrl` reads the `url` of settings handed as one object.
    if (!JQUERY_METHODS.has(name) || !(await this.takesUrl(first, frame, client))) return;
    let method = JQUERY_METHODS.get(name);
    const settings = await this.objectSpelled(name === "ajax" && second ? second : first, ["method", "type"], frame);
    if (settings) {
      const named = settings.properties.findLastIndex((p) => p.name && ["method", "type"].includes(nameText(ts, p.name)));
      // What is spread after may give the method, or change it.
      if (settings.properties.findLastIndex((p) => ts.isSpreadAssignment(p)) > named) return;
      const member = settings.properties[named];
      if (member) method = await this.methodAsWritten(member.initializer || member.name);
    }
    if (method) this.send(out, call, method);
  }

  // Whether `expr` is one of HTTP_LIBRARIES as imported from its package, an instance made from one, or an Angular
  // `HttpClient`.
  async isHttpLibrary(expr, met = new Set()) {
    const ts = this.ts;
    const e = unwrap(ts, expr);
    if (ts.isCallExpression(e)) return this.makesHttpClient(e, met);
    const name = this.a.calleeName(e);
    if (!name) return false;
    if (ts.isIdentifier(e) && HTTP_LIBRARIES.has(this.a.packageTaken(await this.a.rawDeclOf(e))?.from)) return true;
    const decl = (await this.a.declsOf(name))[0];
    if (!decl || met.has(decl)) return false;
    met.add(decl);
    if (decl.type?.typeName && (await this.isAngularClient(decl.type.typeName))) return true;
    let value = decl.initializer;
    if (ts.isBinaryExpression(decl)) value = decl.right;
    else if (ts.isExportAssignment(decl)) value = decl.expression;
    return Boolean(value) && (await this.isHttpLibrary(value, met));
  }

  // `axios.create()`, umi's `extend()` and Angular's `inject(HttpClient)`.
  async makesHttpClient(call, met) {
    const ts = this.ts;
    const callee = unwrap(ts, call.expression);
    if (ts.isPropertyAccessExpression(callee)) return MAKERS.has(callee.name.text) && (await this.isHttpLibrary(callee.expression, met));
    if (!ts.isIdentifier(callee)) return false;
    const taken = this.a.packageTaken(await this.a.rawDeclOf(callee));
    if (taken?.from === "umi-request") return taken.exported === "extend";
    const [token] = call.arguments;
    return taken?.from === "@angular/core" && taken.exported === "inject" && Boolean(token) && (await this.isAngularClient(unwrap(ts, token)));
  }

  async isAngularClient(name) {
    if (!this.ts.isIdentifier(name)) return false;
    const taken = this.a.packageTaken(await this.a.rawDeclOf(name));
    return taken?.from === "@angular/common/http" && taken.exported === "HttpClient";
  }

  // `form.action = url`, on what is declared as a form, which sends a `GET` or a `POST`.
  async formAction(node, frame, client, out) {
    const ts = this.ts;
    const left = unwrap(ts, node.left);
    if (!ts.isPropertyAccessExpression(left) || left.name.text !== "action" || !(await this.isForm(left.expression))) return;
    if (await this.takesUrl(node.right, frame, client)) this.send(out, node, null);
  }

  // Whether `expr` is one of `document.forms`, or is typed or made as a form.
  async isForm(expr) {
    const ts = this.ts;
    const saysSo = (value) => {
      const e = unwrap(ts, value);
      if (/\bHTMLFormElement\b/.test(value.getText()) || /^(?:window\.)?document\.forms\b/.test(e.getText())) return true;
      return ts.isCallExpression(e) && /^(?:window\.)?document\.createElement$/.test(e.expression.getText()) && e.arguments[0]?.text === "form";
    };
    if (saysSo(expr)) return true;
    const name = this.a.calleeName(unwrap(ts, expr));
    const decl = name && (await this.a.declsOf(name))[0];
    if (!decl) return false;
    if (decl.type && /\bHTMLFormElement\b/.test(decl.type.getText())) return true;
    const values = [ts.isBinaryExpression(decl) ? decl.right : decl.initializer];
    if (ts.isVariableDeclaration(decl)) values.push(...(await this.a.assignmentsOf(decl)).map((write) => write.value));
    return values.some((value) => value && saysSo(value));
  }
}

module.exports = { SecondSenders };
