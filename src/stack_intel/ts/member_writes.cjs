"use strict";
// Which members of an object something writes after the object is made, anywhere in the program. An object stands for
// itself as a "holder": its literal; else the parameter, the rest element or the variable that holds a value the
// analysis cannot see; the source file, for a CommonJS module's exports; what a package gives, where the package's
// types are not installed; or the place of an argument that no parameter of its function names, which `arguments[n]` or
// a rest parameter reads.

const { calledMember, givesValue, isFreeze, isTransparent, memberNameText, nameText, unwrapValue: unwrap, valuesOf, walkNodes } = require("./common.cjs");

// Names besides the program's own: what a load of a module gives, `arguments[n]`, and every default export's.
const WHOLE = Symbol("a loaded module");
const ARGUMENTS = Symbol("an element of arguments");
const DEFAULT = "default";

// Stands in a list of holders for those a circle of values has beyond what was read of it: any object may be one.
const UNREAD = Object.freeze({ unread: true });
// A circle is closed in two or three rounds. A loop that follows a link through nested literals takes two for each
// level, so this is far above what a person writes.
const MAX_CIRCLE_ROUNDS = 256;

// What Origins follows: a key path this long and helper calls this deep, past which `a = a.next` only repeats itself,
// and this many paths under one value. A walker that calls itself on many members has that many to the power of the
// path's length; what is past the limit is not traced back, so a write there leaves the value as it was set.
const ANY = "*";
const MAX_PATH = 8;
const MAX_CALLS = 3;
const MAX_PATHS = 64;
// Array methods that give an element, those that give another array of the same elements, and those that hand each
// element to their callback, by the position of the parameter that gets it.
const ELEMENT_OF = new Set(["at", "find", "findLast", "get", "pop", "shift"]);
const ARRAY_OF = new Set(["concat", "filter", "flat", "reverse", "slice", "sort", "splice", "toReversed", "toSorted"]);
const CALLBACK_AT = new Map([...["every", "filter", "find", "findIndex", "findLast", "findLastIndex", "flatMap", "forEach", "map", "some"].map((m) => [m, 0]), ["reduce", 1], ["reduceRight", 1]]);
const STORES = new Set(["add", "push", "set", "unshift"]);

function asSites(writes) {
  return writes.map((write, order) => ({ write, order, holders: null }));
}

// Entries filed under the key of a leaf. A leaf is grouped by how it is written, which costs next to nothing, and its
// scope is looked up only once a key written that way is asked for: a bundle has leaves by the hundred thousand.
class ByKey {
  constructor(writes) {
    this.writes = writes;
    this.unread = new Map(); // spelling -> [leaf, entry]
    this.filed = new Map(); // key -> entries
  }

  // `from`: a leaf, or what is a key as it stands (a name, an object literal).
  add(from, entry) {
    if (typeof from !== "object" || this.writes.ts.isObjectLiteralExpression(from)) return fileUnder(this.filed, from, entry);
    const spelling = this.writes.spellingOf(from);
    if (spelling !== null) fileUnder(this.unread, spelling, [from, entry]);
  }

  get(key) {
    const spelling = typeof key === "object" && key.kind === undefined ? key.name : key;
    for (const [leaf, entry] of this.unread.get(spelling) || []) {
      const found = this.writes.nameOf(leaf);
      if (found !== null) fileUnder(this.filed, found, entry);
    }
    this.unread.delete(spelling);
    return this.filed.get(key) || [];
  }
}

function fileUnder(map, key, entry) {
  if (!map.has(key)) map.set(key, []);
  map.get(key).push(entry);
}

// One walk of holdersOf: the expressions whose lists are not whole yet, by their place on its stack, what each has so
// far, and the reads of one that met such a list (`circles`).
function newWalk() {
  return { open: new Map(), stack: [], found: new Map(), low: 0, circles: 0, waiting: new Set() };
}

// Where a holder is written: its file and position, or the package it stands for.
function byPlace(x, y) {
  const at = (h) => (h.getSourceFile ? [h.getSourceFile().fileName, h.pos ?? h.slot.pos, h.position ?? h.end] : [h.package ?? "", 0, 0]);
  const [a, b] = [at(x), at(y)];
  return a[0] < b[0] ? -1 : a[0] > b[0] ? 1 : a[1] - b[1] || a[2] - b[2];
}

// Whether a list of holders may hold `holder`.
function listHolds(holders, holder) {
  return holders.includes(holder) || holders.includes(UNREAD);
}

// The expressions `expr` may take its object from: valuesOf, either side of `x ||= y` and `x ??= y`, and the right of
// `x &&= y`, as with `&&`.
function objectSources(ts, expr) {
  const K = ts.SyntaxKind;
  return valuesOf(ts, expr).flatMap((e) => {
    const op = ts.isBinaryExpression(e) && e.operatorToken.kind;
    const sides = op === K.BarBarEqualsToken || op === K.QuestionQuestionEqualsToken ? [e.left, e.right] : op === K.AmpersandAmpersandEqualsToken ? [e.right] : null;
    return sides ? sides.flatMap((side) => objectSources(ts, side)) : [e];
  });
}

// The object literals the object of a write may be, followed back through whatever may give it: assignments,
// arguments, returns, throws, and what holds it in a literal or an array. holdersOf proves what a value is; here a
// literal too many only leaves a value UNKNOWN, and one missed reports what the program does not send.
//
// A state is a value `node`, or where `decl` a declaration, the keys `path` under it that lead to the object written,
// and the helper call whose arguments its function's parameters take.
class Origins {
  constructor(writes) {
    this.writes = writes;
    this.a = writes.a;
    this.ts = writes.ts;
    this.found = new Map(); // state -> what it may be, once it is whole
    this.ids = new Map(); // node -> a number that stands for it
    this.paths = new Map(); // node -> the states of it, MAX_PATHS at most
    this.callees = new Map(); // source file -> ByKey: its calls by what they call
    this.givers = new Map(); // parameter -> what gives it its values
    this.callers = new Map(); // tied files -> name -> by function, the calls made under it and the callbacks it is given to
    this.assigned = new Map(); // member name -> by object literal, what is written to the literal's member
    this.thisWrites = new Map(); // member name -> by class, what `this.name = …` gives there
    this.held = new Map(); // tied files -> by function, the calls of an element that may run it
    this.reading = false; // whether the calls of elements are being read
    this.pushed = null; // array name -> the calls that add to it
    this.added = new WeakMap(); // declaration -> addedTo of it
    this.members = new WeakMap(); // object literal -> membersByName of it
  }

  // The object literals and functions `expr` may be: a set that expressions which lead to the same values share.
  // States that lead to each other are closed as one group, by Tarjan's algorithm, and each state's set is kept: a
  // chain of parameters is walked once, not once for each write.
  async mayBe(expr) {
    const walk = { frames: [], group: [], open: new Map() };
    const root = { node: expr, path: [], call: null };
    const key = this.stateKey(root);
    let done = this.found.get(key);
    if (done) return done;
    await this.openState(walk, root, key);
    while (walk.frames.length > 0) {
      const frame = walk.frames[walk.frames.length - 1];
      const next = frame.next.pop();
      if (next) await this.followState(walk, frame, next);
      else done = this.closeState(walk, frame);
    }
    return done.out;
  }

  stateKey({ node, path, call, decl }) {
    let calls = "";
    for (let c = call; c; c = c.outer) calls += `,${this.id(c.at)}`;
    return `${decl ? "d" : ""}${this.id(node)}:${JSON.stringify(path)}${calls}`;
  }

  async openState(walk, state, key) {
    const frame = { key, at: walk.open.size, low: walk.open.size, out: null, shared: false, next: [] };
    walk.open.set(key, frame);
    walk.group.push(frame);
    walk.frames.push(frame);
    if (state.path.length <= MAX_PATH) frame.next = await (state.decl ? this.ofDecl(state.node, state.path, state.call) : this.statesBefore(state));
  }

  async followState(walk, frame, next) {
    if (next.found) return this.join(frame, new Set([next.found]));
    const key = this.stateKey(next);
    const known = this.found.get(key);
    if (known) return this.join(frame, known);
    const open = walk.open.get(key);
    if (!open) return this.admits(next.node, key) ? this.openState(walk, next, key) : undefined;
    // One already closed, while calls of elements are being read, has its set; an open one is of this group.
    if (open.closed) return this.join(frame, open.out);
    frame.low = Math.min(frame.low, open.at);
  }

  admits(node, key) {
    let keys = this.paths.get(node);
    if (!keys) this.paths.set(node, (keys = new Set()));
    if (!keys.has(key) && keys.size >= MAX_PATHS) return false;
    keys.add(key);
    return true;
  }

  // Adds `found` to the set of `frame`, which takes it as it is where it has none of its own: thousands of writes on
  // an entry of one object then share its set.
  join(frame, found) {
    if (!found || found === frame.out || found.size === 0) return;
    if (!frame.out) [frame.out, frame.shared] = [found, true];
    else {
      if (frame.shared) [frame.out, frame.shared] = [new Set(frame.out), false];
      for (const each of found) frame.out.add(each);
    }
  }

  // Closes `frame`, and with the first state of a group the whole group, which shares one set.
  closeState(walk, frame) {
    walk.frames.pop();
    if (frame.low === frame.at) {
      const group = walk.group.splice(walk.group.lastIndexOf(frame));
      for (const each of group) if (each !== frame) this.join(frame, each.out);
      frame.out ||= new Set();
      for (const each of group) {
        Object.assign(each, { out: frame.out, shared: true, closed: true });
        this.found.set(each.key, frame.out);
      }
    }
    const parent = walk.frames[walk.frames.length - 1];
    if (parent) {
      parent.low = Math.min(parent.low, frame.low);
      this.join(parent, frame.out);
    }
    return frame;
  }

  id(node) {
    if (!this.ids.has(node)) this.ids.set(node, this.ids.size);
    return this.ids.get(node);
  }

  // The states one step back from this one.
  async statesBefore({ node, path, call }) {
    const ts = this.ts;
    const e = unwrap(ts, node);
    const branches = objectSources(ts, e);
    if (branches.length > 1 || branches[0] !== e) return branches.map((each) => ({ node: each, path, call }));
    if (ts.isObjectLiteralExpression(e)) {
      if (path.length === 0) return this.madeAnew(e, call) ? [] : [{ found: e }];
      return [...(await this.inLiteral(e, path, call)), ...(await this.assignedInto(e, path, call))];
    }
    if (ts.isArrayLiteralExpression(e)) return path.length === 0 ? [] : this.inArray(e, path, call);
    if (ts.isFunctionLike(e)) return path.length === 0 ? [{ found: e }] : [];
    if (ts.isIdentifier(e)) return this.ofName(e, path, call);
    if (e.kind === ts.SyntaxKind.ThisKeyword) return this.ofThis(e, path, call);
    if (ts.isPropertyAccessExpression(e) || ts.isElementAccessExpression(e)) return (await this.keysRead(e)).map((key) => ({ node: e.expression, path: [key, ...path], call }));
    if (ts.isCallExpression(e)) return this.ofCall(e, path, call);
    if (ts.isNewExpression(e)) return path.length === 0 ? [] : this.ofClasses(await this.writes.classChain(e.expression), path, call);
    return ts.isAwaitExpression(e) ? [{ node: e.expression, path, call }] : [];
  }

  // The keys `access` may read by.
  async keysRead(access) {
    const name = this.a.calleeName(access);
    return name ? [name.text] : (await this.writes.keysPicked(access.argumentExpression)) || [ANY];
  }

  // Whether `literal` is written in a helper that `call` runs: each run makes a new one, and a write on what one call
  // gave is not on what another gives.
  madeAnew(literal, call) {
    const within = (fn) => literal.getSourceFile() === fn.getSourceFile() && literal.pos >= fn.pos && literal.end <= fn.end;
    for (let c = call; c; c = c.outer) if (within(c.fn)) return true;
    return false;
  }

  // Read from the last member back, to the first that certainly gives the key: it replaces every one before it.
  async inLiteral(literal, [key, ...path], call) {
    const ts = this.ts;
    const out = [];
    for (const p of this.membersNamed(literal, key)) {
      if (ts.isSpreadAssignment(p)) out.push({ node: p.expression, path: [key, ...path], call });
      else if (ts.isPropertyAssignment(p)) out.push({ node: p.initializer, path, call });
      else if (ts.isShorthandPropertyAssignment(p)) out.push({ node: p.name, path, call });
      else if (ts.isMethodDeclaration(p) && path.length === 0) out.push({ found: p });
      else if (ts.isGetAccessor(p) && p.body) out.push(...this.a.returnsOf(p).map((each) => ({ node: each, path, call })));
      if (key !== ANY && (ts.isSpreadAssignment(p) ? await this.surelyHas(p.expression, key, call) : p.name && nameText(ts, p.name) === key)) break;
    }
    return out;
  }

  // The members of `literal` that may give `key`, last first: those of that name, each spread and unreadable name.
  membersNamed(literal, key) {
    if (key === ANY) {
      const all = [...literal.properties];
      all.reverse();
      return all;
    }
    let found = this.members.get(literal);
    if (!found) {
      this.members.set(literal, (found = { named: new Map(), other: [] }));
      literal.properties.forEach((p, at) => {
        const name = p.name && nameText(this.ts, p.name);
        if (name === null || name === undefined) found.other.push(at);
        else fileUnder(found.named, name, at);
      });
    }
    return [...(found.named.get(key) || []), ...found.other].sort((x, y) => y - x).map((at) => literal.properties[at]);
  }

  // Whether every value `expr` may be has member `key` for certain: an object written out, the constant or argument
  // that holds one, or `Object.assign` of one.
  async surelyHas(expr, key, call, seen = new Set()) {
    const ts = this.ts;
    const e = unwrap(ts, expr);
    // `on && {…}` gives nothing where `on` is false.
    if (seen.has(e) || (ts.isBinaryExpression(e) && e.operatorToken.kind === ts.SyntaxKind.AmpersandAmpersandToken)) return false;
    seen.add(e);
    const allHave = async (values) => {
      for (const value of values) if (!(await this.surelyHas(value, key, call, seen))) return false;
      return values.length > 0;
    };
    const branches = objectSources(ts, e);
    if (branches.length > 1 || branches[0] !== e) return allHave(branches);
    const oneHas = async (values, under) => {
      for (const value of values) if (await this.surelyHas(value, key, under, seen)) return true;
      return false;
    };
    if (ts.isObjectLiteralExpression(e)) {
      const named = e.properties.some((p) => p.name && nameText(ts, p.name) === key);
      return named || (await oneHas(e.properties.filter((p) => ts.isSpreadAssignment(p)).map((p) => p.expression), call));
    }
    if (ts.isCallExpression(e)) return calledMember(ts, e) === "Object.assign" && (await oneHas(e.arguments, call));
    const [d] = ts.isIdentifier(e) ? await this.a.declsOf(e) : [];
    if (!d) return false;
    if (ts.isExportAssignment(d)) return oneHas([d.expression], null);
    if (this.a.isConstDeclaration(d)) return Boolean(d.initializer) && ts.isIdentifier(d.name) && (await oneHas([d.initializer], null));
    for (let c = call; ts.isParameter(d) && c; c = c.outer) {
      const argument = c.fn === d.parent && c.at.arguments[this.writes.positional(c.fn).indexOf(d)];
      if (argument) return oneHas([argument], c.outer);
    }
    return false;
  }

  // What `o.key = …` puts into the literal's member, under whatever name the write has for the literal.
  async assignedInto(literal, [key, ...path], call) {
    if (key === ANY) return [];
    let named = this.assigned.get(key);
    if (!named) {
      const sites = asSites(this.writes.sitesNamed(key).filter((write) => write.value));
      this.assigned.set(key, (named = { sites, filed: this.writes.byLeaf(sites) }));
    }
    const onCalls = await this.writes.tiedOnCalls(named.sites, literal);
    return (await this.writes.sitesOn(named.filed, literal, onCalls)).map((write) => ({ node: write.value, path, call }));
  }

  inArray(array, [key, ...path], call) {
    const ts = this.ts;
    const index = /^\d+$/.test(key);
    if (!index && key !== ANY) return [];
    const spread = array.elements.some((each) => ts.isSpreadElement(each));
    const at = index && !spread ? [array.elements[Number(key)]].filter(Boolean) : [...array.elements];
    return at.map((each) => (ts.isSpreadElement(each) ? { node: each.expression, path: [key, ...path], call } : { node: each, path, call }));
  }

  async ofName(id, path, call) {
    if (id.text === "exports" && this.a.isCommonJsName(id)) return this.proven(id, path);
    const [d] = await this.a.declsOf(id);
    return d ? [{ node: d, path, call, decl: true }] : this.proven(id, path);
  }

  // What holdersOf gives for a value not followed here, such as a CommonJS module's exports.
  async proven(expr, path) {
    const out = [];
    for (const holder of await this.writes.holdersOf(expr)) {
      if (holder === UNREAD || holder.package || !this.ts.isObjectLiteralExpression(holder)) continue;
      out.push(...(path.length === 0 ? [{ found: holder }] : await this.inLiteral(holder, path, null)));
    }
    return out;
  }

  async ofDecl(d, path, call) {
    const ts = this.ts;
    if (d.getSourceFile().isDeclarationFile) return [];
    if (ts.isVariableDeclaration(d)) return ts.isIdentifier(d.name) ? this.ofVariable(d, path, call) : [];
    if (ts.isBindingElement(d)) return this.ofBinding(d, path, call);
    if (ts.isParameter(d)) return this.ofParameter(d, path, call);
    if (ts.isExportAssignment(d)) return [{ node: d.expression, path, call: null }];
    if (ts.isBinaryExpression(d)) return [{ node: d.right, path, call: null }];
    if (ts.isPropertyAssignment(d)) return [{ node: d.initializer, path, call: null }];
    if (ts.isShorthandPropertyAssignment(d)) return [{ node: d.name, path, call: null }];
    if (ts.isSourceFile(d)) return this.ofModule(d, path);
    if (ts.isFunctionDeclaration(d)) return path.length === 0 ? [{ found: d }] : [];
    return ts.isClassDeclaration(d) && path.length > 0 ? this.ofClasses([d], path, call) : [];
  }

  // What a module exports under the first key of `path`, as read through its namespace or a load of it.
  async ofModule(sf, [key, ...path]) {
    if (key === undefined) return [];
    const out = [];
    for (const holder of await this.writes.exportsOf(sf)) {
      if (holder !== UNREAD && this.ts.isObjectLiteralExpression(holder)) out.push(...(await this.inLiteral(holder, [key, ...path], null)));
    }
    const symbol = await this.a.checker.getSymbolAtLocation(sf);
    const module = symbol && (await this.a.asModule(symbol));
    const target = module && (await this.a.resolveAlias(await this.a.listedExport(module, key)));
    const [d] = target ? await target.declarationNodes() : [];
    if (d && d !== sf) out.push({ node: d, path, call: null, decl: true });
    return out;
  }

  async ofVariable(d, path, call) {
    const ts = this.ts;
    const out = [];
    const give = (node, under = path) => out.push({ node, path: under, call });
    if (d.initializer) give(d.initializer);
    const loop = d.parent.parent;
    if (loop && ts.isForOfStatement(loop) && loop.initializer === d.parent) give(loop.expression, [ANY, ...path]);
    for (const thrown of this.thrownTo(d)) give(thrown);
    for (const assigned of await this.a.assignmentsOf(d)) if (assigned.value) give(assigned.value);
    if (path.length > 0) for (const added of await this.addedTo(d)) give(added, path.slice(1));
    return out;
  }

  // What the `try` of the clause that declares `d` throws.
  thrownTo(d) {
    const ts = this.ts;
    const out = [];
    if (!ts.isCatchClause(d.parent)) return out;
    walkNodes(ts, d.parent.parent.tryBlock, (n) => {
      if (ts.isThrowStatement(n) && n.expression) out.push(n.expression);
      return true;
    });
    return out;
  }

  // What `push`, `unshift`, `add` and `set` put into the array or collection `d` declares.
  async addedTo(d) {
    let out = this.added.get(d);
    if (out) return out;
    if (this.pushed === null) this.pushed = this.readStores();
    out = [];
    let stores = this.pushed.get(d.name.text) || [];
    // What a function declares is named in its own file only.
    if (this.ts.findAncestor(d, this.ts.isFunctionLike)) stores = stores.filter((store) => store.call.getSourceFile() === d.getSourceFile());
    await this.a.checker.prefetchSymbols(stores.map((store) => store.target));
    for (const { target, call, method } of stores) {
      if ((await this.a.declsOf(target))[0] === d) out.push(...call.arguments.slice(method === "set" ? 1 : 0));
    }
    this.added.set(d, out);
    return out;
  }

  readStores() {
    const ts = this.ts;
    const out = new Map();
    for (const call of this.allCalls()) {
      const callee = unwrap(ts, call.expression);
      if (!ts.isPropertyAccessExpression(callee) || !STORES.has(callee.name.text)) continue;
      const target = this.a.calleeName(callee.expression);
      if (target && ts.isIdentifier(target)) fileUnder(out, target.text, { target, call, method: callee.name.text });
    }
    return out;
  }

  *allCalls() {
    for (const src of this.a.readByPath) if (!src.isTest) yield* this.a.fileFacts(src.sf).calls;
  }

  // A pattern's name: the value taken apart, under the keys that lead to it.
  async ofBinding(element, path, call) {
    const ts = this.ts;
    let keys = [];
    let d = element;
    const out = [];
    for (; ts.isBindingElement(d); d = d.parent.parent) {
      if (d.initializer) out.push({ node: d.initializer, path: [...keys, ...path], call });
      const array = ts.isArrayBindingPattern(d.parent);
      // A rest is a new object or array of the same members.
      if (d.dotDotDotToken) {
        if (keys.length + path.length === 0) return out;
        if (array) [keys, path] = keys.length > 0 ? [[ANY, ...keys.slice(1)], path] : [keys, [ANY, ...path.slice(1)]];
        continue;
      }
      const name = d.propertyName || d.name;
      keys.unshift(array ? String(d.parent.elements.indexOf(d)) : nameText(ts, name) ?? ANY);
    }
    const under = [...keys, ...path];
    if (ts.isParameter(d)) return [...out, ...(await this.ofParameter(d, under, call))];
    for (const node of [...(d.initializer ? [d.initializer] : []), ...this.thrownTo(d)]) out.push({ node, path: under, call });
    const loop = d.parent.parent;
    if (loop && ts.isForOfStatement(loop) && loop.initializer === d.parent) out.push({ node: loop.expression, path: [ANY, ...under], call });
    return out;
  }

  async ofParameter(param, path, call) {
    const ts = this.ts;
    const fn = param.parent;
    const at = this.writes.positional(fn).indexOf(param);
    const out = param.initializer ? [{ node: param.initializer, path, call }] : [];
    if (at < 0) return out;
    const rest = Boolean(param.dotDotDotToken);
    if (rest && path.length === 0) return out;
    // Argument `index` of `from`, as the parameter gets it; of a rest, the one its key picks, or any from there on.
    const give = (from, index, outer) => {
      const list = from.arguments || [];
      const start = rest && /^\d+$/.test(path[0]) ? index + Number(path[0]) : index;
      for (const argument of rest && path[0] === ANY ? list.slice(index) : list.slice(start, start + 1)) {
        out.push({ node: ts.isSpreadElement(argument) ? argument.expression : argument, path: rest ? path.slice(1) : path, call: outer });
      }
    };
    for (let c = call; c; c = c.outer) {
      if (c.fn !== fn) continue;
      give(c.at, at, c.outer);
      return out;
    }
    for (const giver of await this.giversOf(param, at)) {
      if (giver.over) out.push({ node: giver.over, path: [ANY, ...path], call: null });
      else give(giver.call, at + (giver.shift || 0), null);
    }
    // The names the states read next are asked for together.
    await this.writes.prefetch(out.map(({ node }) => ({ object: node })));
    return out;
  }

  // What gives `param`, at position `at`, its values: { call, shift } that runs its function, `shift` arguments in,
  // or { over }, the array whose elements a callback's parameter gets.
  async giversOf(param, at) {
    let out = this.givers.get(param);
    if (out) return out;
    const ts = this.ts;
    const fn = param.parent;
    out = [];
    let site = fn;
    while (isTransparent(ts, site.parent)) site = site.parent;
    const parent = site.parent;
    if (parent && ts.isCallExpression(parent)) {
      if (parent.expression === site) out.push({ call: parent });
      else out.push(...this.callbackOf(parent, site).filter((callback) => callback.at === at));
    }
    const files = await this.writes.tiedTo(fn.getSourceFile());
    for (const name of await this.namesOf(fn)) {
      for (const giver of (await this.callersUnder(name, files)).get(fn) || []) {
        if (giver.over ? giver.at === at : !giver.call.arguments?.slice(0, at + giver.shift).some((a) => ts.isSpreadElement(a))) out.push(giver);
      }
    }
    for (const call of (await this.heldCalls(files)).get(fn) || []) out.push({ call });
    this.givers.set(param, out);
    return out;
  }

  // By function, the calls made under `name` that run it and the callbacks it is given to as `name`. A name says which
  // calls to ask; what each names says which function it is. Each call is asked once, however many share the name.
  async callersUnder(name, files) {
    let byName = this.callers.get(files);
    if (!byName) this.callers.set(files, (byName = new Map()));
    let out = byName.get(name);
    if (out) return out;
    out = new Map();
    const named = this.callsNamed(name).filter(({ call }) => files.has(call.getSourceFile()));
    await this.a.checker.prefetchSymbols(named.map(({ callee }) => this.a.calleeName(callee)).filter(Boolean));
    for (const { call, callee, shift } of named) {
      for (const fn of await this.functionsAs(callee)) fileUnder(out, fn, { call, shift });
    }
    const handed = this.writes.argumentsNamed(name).filter(({ call }) => files.has(call.getSourceFile()));
    const passed = handed.map(({ call, index }) => ({ argument: call.arguments[index], callbacks: this.callbackOf(call, call.arguments[index]) }));
    const callbacks = passed.filter((each) => each.callbacks.length > 0);
    await this.a.checker.prefetchSymbols(callbacks.map(({ argument }) => this.a.calleeName(argument)).filter(Boolean));
    for (const each of callbacks) {
      for (const fn of await this.functionsAs(each.argument)) for (const callback of each.callbacks) fileUnder(out, fn, callback);
    }
    byName.set(name, out);
    return out;
  }

  // The functions `expr` names, through the constants and members that hold one under another name.
  async functionsAs(expr) {
    const ts = this.ts;
    const out = [];
    const seen = new Set();
    for (let e = unwrap(ts, expr); e && !seen.has(e); ) {
      seen.add(e);
      out.push(...(await this.writes.functionsCalled(e)));
      const name = this.a.calleeName(e);
      const [d] = name ? await this.a.declsOf(name) : [];
      const held = d && (ts.isVariableDeclaration(d) || ts.isPropertyAssignment(d)) ? d.initializer : null;
      e = held && unwrap(ts, held);
    }
    return out;
  }

  callbackOf(call, argument) {
    const callee = unwrap(this.ts, call.expression);
    if (call.arguments[0] !== argument || !this.ts.isPropertyAccessExpression(callee)) return [];
    const at = CALLBACK_AT.get(callee.name.text);
    return at === undefined ? [] : [{ over: callee.expression, at }];
  }

  // The keys the calls of `fn` may name it by.
  async namesOf(fn) {
    const ts = this.ts;
    if (ts.isConstructorDeclaration(fn)) return fn.parent.name ? (await this.writes.reachOf(fn.parent)).names : [];
    if (ts.isMethodDeclaration(fn)) {
      const name = memberNameText(ts, fn.name);
      return name === null ? [] : [name];
    }
    if (ts.isFunctionDeclaration(fn)) return fn.name ? (await this.writes.reachOf(fn)).names : [];
    const p = fn.parent;
    if (ts.isVariableDeclaration(p) && ts.isIdentifier(p.name)) return (await this.writes.reachOf(p)).names;
    if (ts.isPropertyAssignment(p) || ts.isPropertyDeclaration(p)) {
      const name = memberNameText(ts, p.name);
      return name === null ? [] : [name];
    }
    return [];
  }

  callsNamed(name) {
    return this.writes.entriesNamed(this.callees, name, (sf, filed) => {
      const facts = this.a.fileFacts(sf);
      const add = (callee, call, shift) => {
        for (const leaf of this.writes.leavesOf(callee)) filed.add(leaf, { call, callee, shift });
      };
      for (const call of [...facts.calls, ...facts.constructions]) {
        const callee = unwrap(this.ts, call.expression);
        add(callee, call, 0);
        // `f.call(thisArg, x)` hands `x` to the first parameter of `f`.
        if (this.ts.isPropertyAccessExpression(callee) && callee.name.text === "call") add(callee.expression, call, 1);
      }
    });
  }

  // The calls of an element of a collection by each function they may run: `for (const hook of hooks) hook(o)` names
  // none of them.
  async heldCalls(files) {
    if (this.reading) return new Map();
    let held = this.held.get(files);
    if (held === undefined) {
      this.reading = true;
      held = new Map();
      for (const sf of files) {
        for (const call of this.a.fileFacts(sf).calls) {
          if (!this.callsElement(call)) continue;
          for (const fn of await this.mayBe(call.expression)) if (this.ts.isFunctionLike(fn)) fileUnder(held, fn, call);
        }
      }
      this.held.set(files, held);
      this.reading = false;
      // Kept until here so that each call reads what the others share once; read without these calls, none is whole.
      this.found.clear();
      this.givers.clear();
      this.paths.clear();
    }
    return held;
  }

  // Whether what `call` calls is picked from a collection by a key, or is the name of a loop variable or of an array
  // callback's parameter.
  callsElement(call) {
    const ts = this.ts;
    const callee = unwrap(ts, call.expression);
    if (ts.isElementAccessExpression(callee)) return !this.a.calleeName(callee);
    if (!ts.isIdentifier(callee)) return false;
    const declares = (list) => list.some((d) => ts.isIdentifier(d.name) && d.name.text === callee.text);
    for (let n = call.parent; n; n = n.parent) {
      if (ts.isForOfStatement(n) && ts.isVariableDeclarationList(n.initializer) && declares([...n.initializer.declarations])) return true;
      if (ts.isFunctionLike(n) && declares([...n.parameters])) return ts.isCallExpression(n.parent) && this.callbackOf(n.parent, n).length > 0;
    }
    return false;
  }

  async ofThis(node, path, call) {
    const [literal] = this.writes.literalOfThis(node);
    if (literal) return [{ node: literal, path, call }];
    const cls = this.a.thisContainer(node)?.parent;
    if (path.length === 0 || !cls || !this.ts.isClassLike(cls)) return [];
    const { subclasses } = await this.a.classIndex();
    const extended = cls.heritageClauses?.find((clause) => clause.token === this.ts.SyntaxKind.ExtendsKeyword)?.types[0]?.expression;
    const family = new Set([cls]);
    for (const each of family) for (const sub of subclasses.get(each) || []) family.add(sub);
    const bases = (extended && (await this.writes.classChain(extended))) || [];
    return this.ofClasses([...family, ...bases], path, call);
  }

  // What the fields of `classes` hold under the first key of `path`: their first values, constructor parameters that
  // declare one and each `this.key = …`.
  ofClasses(classes, [key, ...path], call) {
    const ts = this.ts;
    const out = [];
    const writes = this.writtenOnThis(key);
    for (const cls of classes || []) {
      for (const member of cls.members) {
        if (ts.isPropertyDeclaration(member) && member.initializer && (key === ANY || memberNameText(ts, member.name) === key)) out.push({ node: member.initializer, path, call });
        if (!ts.isConstructorDeclaration(member)) continue;
        for (const p of member.parameters) if (p.modifiers && nameText(ts, p.name) === key) out.push({ node: p, path, call, decl: true });
      }
      for (const node of writes.get(cls) || []) out.push({ node, path, call });
    }
    return out;
  }

  writtenOnThis(key) {
    let found = this.thisWrites.get(key);
    if (found) return found;
    this.thisWrites.set(key, (found = new Map()));
    for (const write of this.writes.sitesNamed(key)) {
      const object = unwrap(this.ts, write.object);
      if (write.value && object.kind === this.ts.SyntaxKind.ThisKeyword) fileUnder(found, this.a.thisContainer(object)?.parent, write.value);
    }
    return found;
  }

  // What a call gives: what a helper returns, or what the built-in methods of objects and arrays hand back.
  async ofCall(e, path, call) {
    const ts = this.ts;
    const callee = unwrap(ts, e.expression);
    const helper = ts.isFunctionLike(callee) ? callee : await this.a.helperNamed(e);
    if (helper) return this.returned(helper, e, path, call);
    // `make(a)(b)` runs what `make` returns.
    const factory = ts.isCallExpression(callee) && (await this.a.helperNamed(callee));
    if (factory) {
      const outer = { at: callee, fn: factory, outer: call };
      const made = this.a.returnsOf(factory).map((each) => unwrap(ts, each)).filter((each) => ts.isFunctionLike(each));
      return made.flatMap((fn) => this.returned(fn, e, path, outer));
    }
    if (this.writes.isLoad(e)) {
      const module = await this.a.moduleOf(e, 0);
      return module ? this.ofModule((await module.declarationNodes())[0], path) : [];
    }
    return this.ofBuiltin(e, path, call);
  }

  // The states of what `fn`, run by `at`, returns: its parameters take that call's arguments.
  returned(fn, at, path, call) {
    let depth = 0;
    for (let c = call; c; c = c.outer) depth += 1;
    const into = depth < MAX_CALLS ? { at, fn, outer: call } : null;
    return this.a.returnsOf(fn).map((each) => ({ node: each, path, call: into }));
  }

  // The arguments of `Object.assign` from the last back, to the first that certainly gives the key: its target alone
  // where no key is read.
  async assignArguments(e, path, call) {
    if (path.length === 0) return e.arguments.slice(0, 1);
    const out = [];
    for (let i = e.arguments.length - 1; i >= 0; i--) {
      const argument = e.arguments[i];
      out.push(argument);
      if (path[0] !== ANY && (await this.surelyHas(argument, path[0], call))) break;
    }
    return out;
  }

  async ofBuiltin(e, path, call) {
    const ts = this.ts;
    const [first] = e.arguments;
    const from = (node, under) => ({ node, path: under, call });
    const member = calledMember(ts, e);
    if (member === "Object.values") return first && path.length > 0 ? [from(first, [ANY, ...path.slice(1)])] : [];
    // `entries[i][1]` is a member of the object.
    if (member === "Object.entries") return first && path.length > 1 ? [from(first, [ANY, ...path.slice(2)])] : [];
    // `Object.assign` gives its target, which holds what the sources hold.
    if (member === "Object.assign") return (await this.assignArguments(e, path, call)).map((each) => from(each, path));
    if (member === "Array.from") return first && path.length > 0 ? [from(first, path)] : [];
    const callee = unwrap(ts, e.expression);
    if (!ts.isPropertyAccessExpression(callee)) return [];
    const name = callee.name.text;
    if (ELEMENT_OF.has(name)) return [from(callee.expression, [ANY, ...path])];
    if (path.length === 0) return [];
    if (ARRAY_OF.has(name)) return [from(callee.expression, path), ...(name === "concat" ? e.arguments.map((each) => from(each, path)) : [])];
    if ((name === "map" || name === "flatMap") && first && ts.isFunctionLike(first)) return this.a.returnsOf(first).map((each) => from(each, path.slice(1)));
    return [];
  }
}

class MemberWrites {
  constructor(analyzer) {
    this.a = analyzer;
    this.ts = analyzer.ts;
    this.origins = new Origins(this);
    this.sites = null; // member name, or null for a key the syntax does not give -> its writes, outside test files
    this.byName = new Map(); // member name -> Map of holder -> writes
    this.settled = new WeakMap(); // expression -> holdersOf, once it is whole
    this.selfHeld = new Set(); // what takes its other reading (orElse) because a circle left its list empty
    this.handed = new Map(); // holder -> the parameters calls hand it to
    this.imports = null; // source file -> the files that import or load it
    this.ties = null; // source file -> the files tied to it
    this.onCalls = new Map(); // sites -> tied files -> those of the sites that write on what a call gives
    this.args = new Map(); // source file -> ByKey: the arguments of its calls that may pass what a name holds
    this.defaults = new Map(); // source file -> ByKey: its parameters that default to what a name holds
    this.order = null; // the source files outside tests, by path
    this.bindings = new ByKey(this); // key -> what gives the value going by it another key
    this.indexed = new Set(); // the source files whose bindings are in it
    this.locals = new Map(); // scope -> name -> the key of the variable it declares
    this.modules = new Map(); // source file -> whether its top level is its own
    this.reaches = new Map(); // holder -> the keys it goes by and where
    this.unreadable = null; // ByKey: the writes under an unreadable key, by the object they are made on
    this.unreadableByHolder = new Map(); // holder -> its writes under an unreadable key
    this.packages = new Map(); // package and member -> the holder standing for them
    this.slots = new Map(); // function -> position -> the holder standing for the argument there
    this.picks = new Map(); // object or mark -> keys -> the mark standing for an entry of it picked by one of them
    this.entriesFound = new Map(); // expression -> the marks of the entries it may be, where no circle was met for them
    this.entryMarks = new Map(); // holder -> the marks of the entries it may be
    this.pickedArguments = null; // mark -> the arguments that hand an entry of it to a call
    this.pickedUnreadable = null; // mark -> the writes under an unreadable key on an entry of it
    this.pickedKeys = []; // the keys of the picks that names are declared to hold, not yet asked about
    this.answers = new WeakMap(); // node -> Map of question -> answer
    this.stillLacked = new WeakMap(); // an object's `lacks` -> write -> whether it gives no such object what it lacks
    this.open = new WeakMap(); // node -> Map of question being read about it -> whether it was met again
    this.unsure = new Map(); // node -> the questions answered "no" on one still being read
    this.unsureOrder = []; // those [node, question], in the order they were answered
    this.collecting = false; // the writes of a member sourcesOf reads are being looked up
    this.fieldInners = null; // the object literals further inside what class fields hold
    this.takenOn = new WeakMap(); // a file or function -> takenOnIn of it
    this.marks = new WeakMap(); // holder -> a number that stands for it
    this.marked = 0;
    this.taken = new Map(); // a member's name, or null for one the syntax does not give -> takenThrough of it
    this.takingReads = new Map(); // the same -> readsTaking of it
    this.unknownWrites = new Map(); // a member's name -> whether it is written on an object that is not known
    this.onParameters = new Map(); // a member's name, or null -> onMembersOfParameters of its writes
    this.thisArguments = new WeakMap(); // class -> an argument's text -> the calls in it that pass that
    this.reaching = new WeakMap(); // holder -> writesReaching of it, by path and name
    this.handedOnBy = new WeakMap(); // parameter -> handedOn of it
    this.callsIn = new WeakMap(); // function -> the calls in it
    this.instances = new WeakMap(); // a `const` holding `new` -> member name -> instanceValues of it
    this.depth = 0;
    this.cuts = 0;
  }

  // The first write that may change member `name` of one of `holders`, or null: { object, at, file, name }. `has`: the
  // object gives the member itself, so a write that only fills a missing one leaves it. `stated`: the method the reader
  // takes the member for, as a string or the expression the object gives it, so a write of that method leaves it too.
  // `lacks`: whether the object is made without a member, so a fill that also asks for it does not happen. `except`:
  // whether the reader knows a write never happens. `every`: collects each write instead of answering with the first.
  // `handed`: the writes handedWrites finds for the expression the holders were read from.
  //
  // One walk over a set: the holders, the parameters calls hand them to, and what is copied onto them. Whether a write
  // counts is decided here alone, whichever way it was found.
  async findWrite(holders, name, { has = false, stated = null, lacks = null, except = null, every = null, handed = [] } = {}) {
    if ((holders.length === 0 && handed.length === 0) || (this.sitesNamed(name).length === 0 && this.sitesNamed(null).length === 0)) return null;
    const ts = this.ts;
    const queue = [];
    const met = [new Set(), new Set()]; // as the object asked about, and as one whose members are copied onto it
    const add = (holder, via, copied) => {
      const seen = met[copied ? 1 : 0];
      if (seen.has(holder)) return;
      seen.add(holder);
      queue.push({ holder, via, copied });
    };
    // Adds what `source` copies, or false where that may be anything.
    const copy = async (source, via) => {
      const sources = await this.sourcesOf(source);
      if (sources === null) return false;
      for (const s of sources) add(s, via, true);
      return true;
    };
    for (const holder of holders) add(holder, null, false);
    // A method is read as the default where nothing gives one, so removing it from an object without it changes nothing.
    const spares = (w) => !has && stated !== null && this.removes(w.at);
    const hit = async (w, via) => {
      const found = { ...(via || w), name };
      if (except && (await except(found))) return null;
      if (!every) return found;
      every.push(found);
      return null;
    };
    // A write of the member.
    const judgeNamed = async (w, via) => {
      if (spares(w) || (!via && lacks && stated !== null && (await this.lacksOne(await this.a.needsOf(w), holders, lacks, w.at)))) return null;
      return every || (await this.differs(w, via ? false : has, stated)) ? hit(w, via) : null;
    };
    // A write under a key the syntax does not give, or a copy of another object's members.
    const judgeUnnamed = async (w, via, holder) => {
      if (spares(w)) return null;
      const sources = this.copiedBy(w.at);
      if (sources === null) {
        // A package's own members are replaced only under a key that is read and names one: any other such write
        // adds a member, or wraps.
        const named = await this.evaluated(w.at, name, () => this.a.writeNames(w.at, name));
        return named || (named === null && !holder?.package) ? hit(w, via) : null;
      }
      let found = null;
      if (holder?.package) return null;
      for (const source of sources) if (!(await copy(source, via || w)) && (found = await hit(w, via))) return found;
      return null;
    };
    let next = 0;
    const judgeQueued = async () => {
      for (; next < queue.length; next += 1) {
        const { holder, via, copied } = queue[next];
        let found = null;
        const unread = holder === UNREAD;
        // No write changes a member of a literal that is frozen where it is made.
        const frozen = !unread && this.isFrozen(holder);
        const written = await this.written(name);
        // A write on an object that was not read may be on this one, and any write may be on one that was not read here.
        const named = unread ? this.sitesNamed(name) : [...(await written.withTraced(holder)), ...(written.get(UNREAD) || []), ...this.markedWrites(holder, written)];
        for (const w of frozen ? [] : named) if ((found = await judgeNamed(w, via))) return found;
        for (const w of frozen ? [] : await this.unreadableOn(holder)) if ((found = await judgeUnnamed(w, via, holder))) return found;
        if (copied && !unread) {
          for (const p of holder.properties) {
            if (ts.isSpreadAssignment(p)) {
              if (!(await copy(p.expression, via)) && (found = await hit(via, via))) return found;
            } else if (p.name && (await this.evaluated(p.name, name, () => this.a.keyMayBe(p, name))) && (found = await hit(via, via))) return found;
          }
        }
        for (const param of frozen || unread ? [] : await this.handedTo(holder)) add(param, via, false);
      }
      return null;
    };
    let found = await judgeQueued();
    if (found) return found;
    if (holders.length === 0 || !holders.every((holder) => holder !== UNREAD && this.isFrozen(holder))) {
      for (const w of handed) if ((found = await (w.member === null ? judgeUnnamed(w, null, null) : judgeNamed(w, null)))) return found;
    }
    // What a copy among those gives is walked like any other.
    return judgeQueued();
  }

  // Whether an object made without one of `needs` stays so: no write that can be made on it gives the member, or none
  // by the time `at` reads it.
  async lacksOne(needs, holders, lacks, at = null) {
    for (const need of needs) {
      const except = async (write) => (at && (await this.a.standsAfter(write, at))) || (await this.unmade(write, need, holders, lacks));
      if ((await lacks(need, at)) && !(await this.findWrite(holders, need, { except }))) return true;
    }
    return false;
  }

  // Whether `write` gives member `name` to no object that is made without it: it takes the member away, or stands
  // where the member is there already or another one is that such an object never has.
  async unmade(write, name, holders, lacks) {
    if (this.removes(write.at) || (await this.a.asksFor(write, name))) return true;
    // Kept, or a chain of writes that need each other's members is walked once for each path through it.
    let known = this.stillLacked.get(lacks);
    if (!known) this.stillLacked.set(lacks, (known = new WeakMap()));
    if (known.has(write.at)) return known.get(write.at);
    const before = this.a.askedAgain;
    const answer = await this.a.asking(write.at, "unmade", false, async () => this.lacksOne(await this.a.needsOf(write), holders, lacks));
    // An answer that rests on a question left undecided holds only for the question that began it.
    if (this.a.askedAgain === before) known.set(write.at, answer);
    return answer;
  }

  // Whether the write at `at` only takes a member away.
  removes(at) {
    if (this.ts.isCallExpression(at)) return calledMember(this.ts, at) === "Reflect.deleteProperty";
    let c = at;
    while (c.parent && isTransparent(this.ts, c.parent)) c = c.parent;
    return Boolean(c.parent) && this.ts.isDeleteExpression(c.parent);
  }

  isFrozen(node) {
    let c = node;
    while (isTransparent(this.ts, c.parent)) c = c.parent;
    return isFreeze(this.ts, c.parent) && c.parent.arguments[0] === c;
  }

  // Whether the named write `w` may give its member another value than the reader takes it for.
  async differs(w, has, stated) {
    if (has && (w.whereUndefined || (w.fill && (has !== "falsy" || w.nullish)))) return false;
    // A member read as it stands may be the method sent, where the member is called so.
    if (stated === null) return !(has === true && w.member === "method" && (await this.a.writtenMethodKept(w)) !== undefined);
    // A method is compared in capitals, so upper-casing it changes at most a missing one.
    const kept = await this.a.writtenMethodKept(w);
    if (kept !== undefined && (has === true || kept === null)) return false;
    const given = kept || w.fill || w.value;
    if (!given) return true;
    return this.evaluated(w, stated, async () => {
      const method = typeof stated === "string" ? stated : await this.a.methodText(stated);
      return method === null || (await this.a.methodText(given)) !== method;
    });
  }

  // The answer of `read`, which asks the evaluator about `node` and so may come back here. A write met again while it
  // is read is taken to change nothing. A "no" that rests on that holds while the question that began the reading is
  // open, so that no write is read twice for it, unless the one met turns out to say "yes": every "no" given since
  // then is dropped. Every answer is then the least the program supports, whoever asked first and in what order.
  async evaluated(node, question, read) {
    const known = this.answers.get(node)?.get(question);
    if (known !== undefined) return known;
    if (this.unsure.get(node)?.has(question)) {
      this.cuts += 1;
      return false;
    }
    let open = this.open.get(node);
    if (!open) this.open.set(node, (open = new Map()));
    if (open.has(question)) {
      open.set(question, true);
      this.cuts += 1;
      return false;
    }
    const cuts = this.cuts;
    const mark = this.unsureOrder.length;
    open.set(question, false);
    this.depth += 1;
    let answer;
    let met;
    try {
      answer = await read();
    } finally {
      met = open.get(question);
      open.delete(question);
      this.depth -= 1;
      if (answer === undefined) this.forget(0);
    }
    if (answer && met) this.forget(mark);
    if (answer || this.cuts === cuts) this.settle(node, question, answer);
    else {
      if (!this.unsure.has(node)) this.unsure.set(node, new Set());
      this.unsure.get(node).add(question);
      this.unsureOrder.push([node, question]);
    }
    // With nothing left being read, no "no" rests on an answer still to come.
    if (this.depth === 0) {
      for (const [each, asked] of this.unsureOrder) this.settle(each, asked, false);
      this.forget(0);
    }
    return answer;
  }

  settle(node, question, value) {
    if (!this.answers.has(node)) this.answers.set(node, new Map());
    this.answers.get(node).set(question, value);
  }

  // Drops the answers given since the `from`th that were not yet certain.
  forget(from) {
    for (const [node, question] of this.unsureOrder.splice(from)) this.unsure.get(node).delete(question);
  }

  // The sources an `Object.assign` or `defineProperties` copies members from, null for any other write.
  copiedBy(at) {
    if (!this.ts.isCallExpression(at)) return null;
    const method = calledMember(this.ts, at);
    if (method === "Object.assign") return at.arguments.slice(1);
    return method === "Object.defineProperties" ? [at.arguments[1]] : null;
  }

  // The object literals a copied value may be, none for a value that has no member; null when it may be anything else.
  // A member the program writes may hold what its object was made with and whatever any write gives it, so both are
  // followed, value by value: taken once each, values that take from each other end with the same list from either side.
  // `bases`: the answers for the objects whose members are read on the way.
  async sourcesOf(expr, bases = new Map()) {
    const ts = this.ts;
    const out = new Set();
    const seen = new Set();
    const read = new Set(); // readKey of the members already expanded
    const queue = [expr];
    for (const each of queue) {
      const e = unwrap(ts, each);
      if (seen.has(e) || this.a.givesNothing(e)) continue;
      seen.add(e);
      const branches = objectSources(ts, e);
      if (branches.length > 1 || branches[0] !== e) {
        queue.push(...branches);
        continue;
      }
      // The variable the name reads, through any import; a namespace's member is one too.
      const named = ts.isPropertyAccessExpression(e) ? e.name : e;
      if (ts.isIdentifier(named)) {
        const [d] = await this.a.declsOf(named);
        if (d && ts.isVariableDeclaration(d) && (await this.a.isRewritten(d.name, d))) return null;
      }
      const held = await this.holdersOf(e);
      if (!held.every((h) => ts.isObjectLiteralExpression(h))) return null;
      if (held.length > 0 && (await this.insideAField(held))) return null;
      // What a field's holders give is all it holds only where an instance's class is read.
      if ((await this.isField(e)) && !(await this.isInstanceMember(e))) return null;
      // A member that starts empty holds what is written to it, one of an instance what its class gives it, and a call
      // what its function returns.
      const call = ts.isCallExpression(e) && (await this.a.helperNamed(e)) !== null;
      if (held.length === 0 && (this.collecting || !(call || (await this.startsEmpty(e)) || (await this.isInstanceMember(e))))) return null;
      for (const holder of held) out.add(holder);
      const member = await this.readKey(e);
      if (read.has(member)) continue;
      read.add(member);
      // Looking up a member's writes reads what `Object.assign` copies, which would look up those of every member copied,
      // in every order. A member met there that the program writes is not read.
      if (this.collecting) {
        const written = ts.isPropertyAccessExpression(e) ? e.name.text : null;
        if (written !== null && this.sitesNamed(written).length > 0) return null;
        continue;
      }
      const later = await this.writtenTo(e, bases);
      if (later === null) return null;
      queue.push(...later);
    }
    return [...out];
  }

  // What the value `e` may hold besides what holdersOf finds: for a member read, what a write gives the member, and
  // where the object is itself written, the member each object written to it has. null where one of those is not seen.
  async writtenTo(e, bases) {
    const ts = this.ts;
    let base = null;
    let name = null;
    const out = [];
    if (ts.isPropertyAccessExpression(e)) [base, name] = [e.expression, e.name.text];
    else if (ts.isElementAccessExpression(e) && ts.isStringLiteralLike(unwrap(ts, e.argumentExpression))) {
      [base, name] = [e.expression, unwrap(ts, e.argumentExpression).text];
    } else if (ts.isIdentifier(e)) {
      const [d] = await this.a.declsOf(e);
      if (d && ts.isVariableDeclaration(d) && ts.isIdentifier(d.name)) return d.initializer ? [d.initializer] : [];
      if (!d || !ts.isBindingElement(d) || !ts.isObjectBindingPattern(d.parent) || d.dotDotDotToken) return [];
      const holder = d.parent.parent;
      if (!ts.isVariableDeclaration(holder) || !holder.initializer) return [];
      [base, name] = [holder.initializer, nameText(ts, d.propertyName || d.name)];
      if (d.initializer) out.push(d.initializer);
    } else if (ts.isAwaitExpression(e)) return [e.expression];
    else if (ts.isCallExpression(e)) {
      // holdersOf gives only what the function did not make, and no write made on that.
      const helper = await this.a.helperNamed(e);
      return helper ? this.a.returnsOf(helper) : [];
    }
    if (name === null) return out;
    const first = new Set(await this.holdersOf(base));
    // An object known only as what a member or a type declares it to be, such as `this.defaults` in a class, may be
    // written through any name. A module's namespace is not written.
    if (first.size === 0) return (await this.isNamespace(base)) || !(await this.isWritten(name, base)) ? out : null;
    // An object read from a member may have been put there later: its `name` is then none of those holdersOf found.
    const from = await this.readKey(unwrap(ts, base));
    if (!bases.has(from)) {
      bases.set(from, null);
      bases.set(from, await this.sourcesOf(base, bases));
    }
    const all = bases.get(from);
    if (all === null && [...first].every((holder) => this.isLiteral(holder))) return null;
    // A variable or a parameter that stands for what is not read may be another name of any object written.
    if ([...first].some((holder) => !this.isLiteral(holder))) {
      const given = await this.instanceValues(base, name);
      if (given === null && (await this.isWritten(name, base))) return null;
      out.push(...(given || []));
    }
    const objects = new Set([...first, ...(all || [])]);
    const spreads = new Set();
    for (const object of objects) {
      if (!this.isLiteral(object)) continue;
      // What stands before the last member written out by this name cannot give it another value.
      const own = object.properties.findLastIndex((p) => !ts.isSpreadAssignment(p) && p.name && nameText(ts, p.name) === name);
      for (const p of object.properties.slice(Math.max(own, 0))) {
        if (ts.isSpreadAssignment(p)) {
          const key = await this.readKey(unwrap(ts, p.expression));
          if (spreads.has(key)) continue;
          spreads.add(key);
          const spread = await this.sourcesOf(p.expression, bases);
          if (spread === null) return null;
          for (const source of spread) objects.add(source);
          continue;
        }
        const key = p.name && nameText(ts, p.name);
        if (key === null) return null;
        if (key !== name) continue;
        if (ts.isPropertyAssignment(p)) out.push(p.initializer);
        else if (ts.isShorthandPropertyAssignment(p)) out.push(p.name);
        else return null;
      }
    }
    const writes = [];
    const handed = await this.handedWrites(base, name);
    this.collecting = true;
    try {
      await this.findWrite([...objects], name, { every: writes, handed });
    } finally {
      this.collecting = false;
    }
    for (const write of writes) {
      if (this.removes(write.at)) continue;
      const value = write.value || write.fill;
      if (!value) return null;
      out.push(value);
    }
    return out;
  }

  // Whether one of `held` is inside what a class field holds. No rule follows every write through the field to it,
  // under whatever name it is read; a `#private` literal is proven by its text, apart from here.
  async insideAField(held) {
    if (this.fieldInners === null) await this.readFieldInners();
    return held.some((holder) => this.fieldInners.has(holder));
  }

  async readFieldInners() {
    const ts = this.ts;
    this.fieldInners = new Set();
    const values = [];
    for (const src of this.a.readByPath) {
      if (src.isTest) continue;
      const { bindings, memberWrites } = this.a.fileFacts(src.sf);
      for (const binding of bindings) if (ts.isPropertyDeclaration(binding)) values.push(binding.initializer);
      for (const write of memberWrites) {
        const object = unwrap(ts, write.object);
        const value = write.value || write.fill;
        if (value && object.kind === ts.SyntaxKind.ThisKeyword && ts.isClassLike(this.a.thisContainer(object)?.parent)) values.push(value);
      }
    }
    // `inner`: a field holds another object around what `value` gives.
    const queue = values.map((value) => ({ value, inner: false }));
    const walked = [new Set(), new Set()]; // what was entered, not inner and inner
    const enter = (node, inner) => !walked[Number(inner)].has(node) && Boolean(walked[Number(inner)].add(node));
    const give = (value, inner) => queue.push({ value, inner });
    for (const { value, inner } of queue) {
      for (const e of objectSources(ts, unwrap(ts, value))) {
        if (ts.isArrayLiteralExpression(e)) {
          for (const element of e.elements) give(ts.isSpreadElement(element) ? element.expression : element, true);
          continue;
        }
        if (ts.isCallExpression(e)) {
          // `Object.assign` gives its copy the members' own objects, as a spread does.
          if (this.a.isObjectAssign(e)) for (const argument of e.arguments) give(argument, inner);
          const helper = await this.a.helperNamed(e);
          if (helper && enter(helper, inner)) for (const returned of this.a.returnsOf(helper)) give(returned, inner);
          continue;
        }
        if (ts.isIdentifier(e) && enter(e, inner)) {
          const [d] = await this.a.declsOf(e);
          if (d && this.a.isConstDeclaration(d) && d.initializer && ts.isIdentifier(d.name)) give(d.initializer, inner);
        }
        for (const holder of await this.holdersOf(e)) {
          if (!this.isLiteral(holder)) continue;
          if (inner) this.fieldInners.add(holder);
          if (!enter(holder, inner)) continue;
          for (const p of holder.properties) {
            if (ts.isSpreadAssignment(p)) give(p.expression, inner);
            else if (ts.isPropertyAssignment(p)) give(p.initializer, true);
            else if (ts.isShorthandPropertyAssignment(p)) give(p.name, true);
          }
        }
      }
    }
  }

  async isInstanceMember(e) {
    return this.ts.isPropertyAccessExpression(e) && (await this.instanceValues(e.expression, e.name.text)) !== null;
  }

  async isField(e) {
    const [d] = this.ts.isPropertyAccessExpression(e) ? await this.a.declsOf(e.name) : [];
    return Boolean(d) && this.ts.isPropertyDeclaration(d);
  }

  // { holder, made } where `base` is a `const` holding `new`, through other `const` names; else null.
  async madeBy(base) {
    const ts = this.ts;
    let holder = null;
    let made = null;
    const seen = new Set();
    for (let e = unwrap(ts, base); !made; e = unwrap(ts, made || holder.initializer)) {
      if (ts.isNewExpression(e)) made = e;
      else {
        const id = ts.isPropertyAccessExpression(e) && (await this.isNamespace(e.expression)) ? e.name : e;
        if (!ts.isIdentifier(id) || seen.has(id)) return null;
        seen.add(id);
        [holder] = await this.a.declsOf(id);
        if (!holder || !this.a.isConstDeclaration(holder) || !holder.initializer) return null;
      }
    }
    return holder ? { holder, made } : null;
  }

  // What a first value and `this.name = …` give the member of `base`, where that is a `const` holding `new` of a class
  // of the program: it is then that instance and no other value, and the member holds only what the class and the writes
  // on the instance give it. null where something else may set it.
  async instanceValues(base, name) {
    const found = await this.madeBy(base);
    if (found === null) return null;
    const { holder, made } = found;
    let kept = this.instances.get(holder);
    if (!kept) this.instances.set(holder, (kept = new Map()));
    if (kept.has(name)) return kept.get(name);
    const values = await this.readInstance(holder, made, name);
    // An answer given while a question is open may not be the last one.
    if (this.depth === 0) kept.set(name, values);
    return values;
  }

  async readInstance(holder, made, name) {
    const ts = this.ts;
    const chain = await this.classChain(made.expression);
    if (chain === null) return null;
    const { prototypes } = await this.a.classIndex();
    if (chain.some((cls) => prototypes.has(cls) || this.a.thisUse(cls).escape || !this.givesByAssignment(cls, name))) return null;
    // The member is read only where every use of it is understood: each read that takes a member of that name further
    // gives a known object, and one of the instance keeps it in sight. A computed key or a rest on the instance does
    // not, and no pattern says which object it reads.
    const isHolder = (each) => each === holder || (each.entry !== undefined && each.members.has(holder));
    for (const { from, read } of this.readsTaking(name)) {
      const object = from && unwrap(ts, from);
      const around = object?.kind === ts.SyntaxKind.ThisKeyword ? this.a.thisContainer(object)?.parent : null;
      const cls = around && ts.isClassLike(around) ? around : null;
      const own = cls !== null && chain.includes(cls);
      // Another class's `this`, or another `const` holding `new`, is another instance.
      const other = object && !cls ? await this.madeBy(object) : null;
      if ((cls && !own) || (other && other.holder !== holder)) continue;
      if (!read || (await this.holdersOf(read)).length === 0) return null;
      if (await this.keptInSight(read)) continue;
      if (own) return null;
      const targets = await this.targetsOf(from);
      if (targets.length === 0 || targets.some(isHolder)) return null;
    }
    for (const { from } of this.readsTaking(null)) if (from && (await this.targetsOf(from)).some(isHolder)) return null;
    // findWrite reads the writes made on the instance by name; those of `this` it does not tie to the instance.
    const values = chain.flatMap((cls) => cls.members.filter((member) => ts.isPropertyDeclaration(member) && member.initializer && memberNameText(ts, member.name) === name).map((member) => member.initializer));
    for (const write of this.sitesNamed(name)) {
      const object = unwrap(ts, write.object);
      const container = object.kind === ts.SyntaxKind.ThisKeyword && this.a.thisContainer(object);
      if (!container) continue;
      if (!ts.isClassLike(container.parent)) {
        // A function that is no literal's may be called on the instance.
        if ((await this.holdersOf(write.object)).length === 0) return null;
        continue;
      }
      if (!chain.includes(container.parent) || !this.a.isInstanceThisOf(object, container.parent) || this.removes(write.at)) continue;
      const value = write.value || write.fill;
      if (!value) return null;
      values.push(value);
    }
    return values;
  }

  // Whether `node` only reads or writes a member of the value it gives, which the writes under that member tell.
  usedInPlace(node) {
    const ts = this.ts;
    const { node: value, parent } = this.valueUse(node);
    if (!(ts.isPropertyAccessExpression(parent) || ts.isElementAccessExpression(parent)) || parent.expression !== value) return false;
    let used = parent;
    while (isTransparent(ts, used.parent)) used = used.parent;
    return !(ts.isCallExpression(used.parent) && used.parent.expression === used);
  }

  // The outermost expression that gives the value of `node`, and what uses it.
  valueUse(node) {
    const ts = this.ts;
    const K = ts.SyntaxKind;
    const assigns = [K.BarBarEqualsToken, K.QuestionQuestionEqualsToken, K.AmpersandAmpersandEqualsToken];
    while (givesValue(ts, node.parent, node) || (ts.isBinaryExpression(node.parent) && assigns.includes(node.parent.operatorToken.kind))) node = node.parent;
    return { node, parent: node.parent };
  }

  // Whether no write through what `read` takes goes unseen: it is used in place, or given to one variable or to a
  // parameter of a function of the program, each use of which is in place or takes it no further. What that would hand
  // on again, return or keep is not followed.
  async keptInSight(read) {
    if (this.usedInPlace(read)) return true;
    const ts = this.ts;
    const { node, parent } = this.valueUse(read);
    let name = null;
    let scope = null;
    if (ts.isVariableDeclaration(parent) && parent.initializer === node && ts.isIdentifier(parent.name) && !this.a.isExportedDeclaration(parent)) {
      name = parent.name;
      scope = this.a.bindingScope(parent, name.text);
    } else if (ts.isCallExpression(parent) && parent.arguments.includes(node)) {
      const at = parent.arguments.indexOf(node);
      // A spread before it leaves which parameter gets it open.
      if (parent.arguments.slice(0, at).some((argument) => ts.isSpreadElement(argument))) return false;
      scope = (await this.a.helperOf(parent))?.fn;
      const param = scope?.parameters[at];
      if (param && ts.isIdentifier(param.name) && !param.dotDotDotToken) name = param.name;
    }
    if (!name) return false;
    return (this.takenOnIn(scope).get(name.text) || []).every((use) => use === name);
  }

  // The identifiers of `scope` that may take their value further, by text, two of each at most: enough to tell whether
  // any is other than a given one. Read once for all the names asked there.
  takenOnIn(scope) {
    const ts = this.ts;
    let found = this.takenOn.get(scope);
    if (found) return found;
    this.takenOn.set(scope, (found = new Map()));
    walkNodes(ts, scope, (n) => {
      if (!ts.isIdentifier(n) || this.staysPut(n) || this.usedInPlace(n)) return true;
      const uses = found.get(n.text);
      if (!uses) found.set(n.text, [n]);
      else if (uses.length < 2) uses.push(n);
      return true;
    });
    return found;
  }

  // The class `expr` names and those it extends; null where one of them is not a class of the program.
  async classChain(expr) {
    const ts = this.ts;
    const chain = [];
    for (let e = expr; e; ) {
      const key = this.a.calleeName(e);
      const [d] = key ? await this.a.declsOf(key) : [];
      const cls = d && this.a.isConstDeclaration(d) && d.initializer ? unwrap(ts, d.initializer) : d;
      if (!cls || !ts.isClassLike(cls) || chain.includes(cls)) return null;
      chain.push(cls);
      e = cls.heritageClauses?.find((clause) => clause.token === ts.SyntaxKind.ExtendsKeyword)?.types[0]?.expression;
    }
    return chain;
  }

  // Whether an instance member `name` of `cls` gets its values from a first value and `this.name = …` alone: no
  // decorator, accessor, method or parameter property gives it, and the constructor returns no other object.
  givesByAssignment(cls, name) {
    const ts = this.ts;
    const K = ts.SyntaxKind;
    const has = (node, kind) => (node.modifiers || []).some((m) => m.kind === kind);
    if (has(cls, K.Decorator)) return false;
    return cls.members.every((member) => {
      if (ts.isConstructorDeclaration(member)) {
        let returns = false;
        walkNodes(ts, member.body || member, (n) => {
          if (ts.isReturnStatement(n) && n.expression) returns = true;
          return !returns && !ts.isFunctionLike(n);
        });
        const property = (p) => [K.ReadonlyKeyword, K.PublicKeyword, K.PrivateKeyword, K.ProtectedKeyword].some((kind) => has(p, kind));
        return !returns && !member.parameters.some((p) => property(p) && nameText(ts, p.name) === name);
      }
      if (!member.name || has(member, K.StaticKeyword)) return true;
      const own = memberNameText(ts, member.name);
      const field = ts.isPropertyDeclaration(member) && !has(member, K.Decorator) && !has(member, K.AccessorKeyword);
      return own === null ? !(ts.isGetAccessor(member) || ts.isSetAccessor(member) || ts.isPropertyDeclaration(member)) : own !== name || field;
    });
  }

  // Whether `e` reads a member of object literals whose value nothing takes anywhere else: no write then reaches it but
  // one of the member, so what the literals and those writes give the member is all it holds. A read of that name from
  // an object that is not known to be another one counts as taking it.
  async startsEmpty(e) {
    const ts = this.ts;
    let name = null;
    if (ts.isPropertyAccessExpression(e)) name = e.name.text;
    else if (ts.isElementAccessExpression(e)) {
      const key = unwrap(ts, e.argumentExpression);
      if (ts.isStringLiteralLike(key)) name = key.text;
    }
    if (name === null) return false;
    const base = await this.holdersOf(e.expression);
    if (!(base.length > 0 && base.every((holder) => this.isLiteral(holder)))) return false;
    if (!this.unknownWrites.has(name)) this.unknownWrites.set(name, await this.writesUnknown(name));
    if (this.unknownWrites.get(name)) return false;
    if (!this.taken.has(name)) this.taken.set(name, await this.takenThrough(name));
    const byName = this.taken.get(name);
    if (byName === null || base.some((holder) => byName.has(holder))) return false;
    // What a computed key, a rest pattern, `Object.values` or `Object.entries` reads may be any member.
    if (!this.taken.has(null)) this.taken.set(null, await this.takenThrough(null));
    return !base.some((holder) => this.taken.get(null).has(holder));
  }

  // Whether `name` is written on an object that is not known to be a literal, which may be any. A class's own `this`
  // is its instance.
  async writesUnknown(name) {
    const sites = this.sitesNamed(name);
    await this.prefetch(sites);
    for (const { object } of sites) {
      const holders = await this.holdersOf(object);
      if (holders.length > 0 && holders.every((holder) => this.isLiteral(holder))) continue;
      const at = unwrap(this.ts, object);
      const container = at.kind === this.ts.SyntaxKind.ThisKeyword && this.a.thisContainer(at);
      if (!(container && this.ts.isClassLike(container.parent))) return true;
    }
    return false;
  }

  // Each way `e` reads a member of another value, through the variables, patterns and `||`, `??`, `? :` and `&&`
  // that name it: { base, keys }, where `base` is that value's expression, or the parameter a pattern takes apart in
  // its place.
  async pathsOf(e) {
    const ts = this.ts;
    const out = [];
    const seen = new Set();
    const queue = [{ node: e, keys: [] }];
    for (const { node: each, keys } of queue) {
      for (const node of objectSources(ts, each)) {
        if (seen.has(node)) continue;
        seen.add(node);
        if (keys.length > 0) out.push({ base: node, keys });
        if (ts.isPropertyAccessExpression(node)) queue.push({ node: node.expression, keys: [node.name.text, ...keys] });
        else if (ts.isElementAccessExpression(node)) {
          const key = unwrap(ts, node.argumentExpression);
          if (ts.isStringLiteralLike(key) || ts.isNumericLiteral(key)) queue.push({ node: node.expression, keys: [key.text, ...keys] });
        } else if (ts.isIdentifier(node)) {
          let [d] = await this.a.declsOf(node);
          if (d && ts.isVariableDeclaration(d) && ts.isIdentifier(d.name)) {
            if (d.initializer) queue.push({ node: d.initializer, keys });
            continue;
          }
          const taken = [];
          for (; d && ts.isBindingElement(d) && ts.isObjectBindingPattern(d.parent) && !d.dotDotDotToken; d = d.parent.parent) {
            taken.unshift(nameText(ts, d.propertyName || d.name));
          }
          if (!d || taken.length === 0 || taken.includes(null)) continue;
          if (ts.isParameter(d)) out.push({ base: d, keys: [...taken, ...keys] });
          else if (ts.isVariableDeclaration(d) && d.initializer) queue.push({ node: d.initializer, keys: [...taken, ...keys] });
        }
      }
    }
    return out;
  }

  // The writes among `sites` made on a member of a parameter, by the parameter and the keys that lead to the object
  // written: `p.options.method = m` is under `p` and `options`.
  async onMembersOfParameters(sites) {
    const ts = this.ts;
    const found = new Map();
    await this.prefetch(sites);
    for (const write of sites) {
      for (const { base, keys } of await this.pathsOf(write.object)) {
        for (const holder of ts.isParameter(base) ? [base] : await this.holdersOf(base)) {
          if (holder === UNREAD || holder.kind !== ts.SyntaxKind.Parameter) continue;
          let paths = found.get(holder);
          if (!paths) found.set(holder, (paths = new Map()));
          const path = JSON.stringify(keys);
          if (!paths.has(path)) paths.set(path, []);
          paths.get(path).push(write);
        }
      }
    }
    return found;
  }

  // The writes of member `name` of what `object` reads that are made through a parameter: after `f(ctx)`,
  // `p.options.method = m` in `f` is one for `ctx.options`. A parameter gets the object a key is read from, by name or
  // through a spread that copies it, and as far as handedTo goes. These are every such write: findWrite says which of
  // them count.
  async handedWrites(object, name, paths = null) {
    if (this.sitesNamed(name).length === 0 && this.sitesNamed(null).length === 0) return [];
    const ts = this.ts;
    const out = new Set();
    const queue = paths || (await this.pathsOf(object));
    const seen = new Map(); // path -> the values it was followed from
    for (const { base, keys } of queue) {
      const path = JSON.stringify(keys);
      if (!seen.has(path)) seen.set(path, new Set());
      if (seen.get(path).has(base)) continue;
      seen.get(path).add(base);
      // What a function returns, which holdersOf gives only where the function did not make it.
      const helper = ts.isCallExpression(base) ? await this.a.helperNamed(base) : null;
      for (const returned of helper ? this.a.returnsOf(helper) : []) queue.push({ base: unwrap(ts, returned), keys });
      const holders = ts.isParameter(base) ? [base] : await this.holdersOf(base);
      for (const holder of holders.length > 0 ? holders : await this.handedThis(base)) {
        if (holder === UNREAD || holder.package) continue;
        for (const write of await this.writesReaching(holder, path, name)) out.add(write);
        if (this.isLiteral(holder)) {
          for (const p of holder.properties) if (ts.isSpreadAssignment(p)) queue.push({ base: unwrap(ts, p.expression), keys });
        }
      }
    }
    return [...out];
  }

  // `holder` and the parameters that get it, directly or handed on.
  async reachedFrom(holder) {
    const reached = new Set([holder]);
    for (const each of reached) for (const param of await this.handedTo(each)) reached.add(param);
    return [...reached];
  }

  // handedWrites of one holder: the writes of `name` under `path` on the parameters that get it, directly or handed
  // on. Kept, or each reader of an object handed to many functions asks all of them again.
  async writesReaching(holder, path, name) {
    let kept = this.reaching.get(holder);
    if (!kept) this.reaching.set(holder, (kept = new Map()));
    const key = JSON.stringify([path, name]);
    if (kept.has(key)) return kept.get(key);
    const params = (await this.reachedFrom(holder)).filter((each) => each !== UNREAD && each.kind === this.ts.SyntaxKind.Parameter);
    const out = [];
    // Only then are the writes looked through, which in a bundle are many.
    if (params.length > 0) {
      for (const key of [name, null]) if (!this.onParameters.has(key)) this.onParameters.set(key, await this.onMembersOfParameters(this.sitesNamed(key)));
      const keys = JSON.parse(path);
      for (const each of params) {
        for (const key of [name, null]) out.push(...(this.onParameters.get(key).get(each)?.get(path) || []));
        // A member of it handed to another function takes the rest of the way there.
        for (const handed of await this.handedOn(each)) {
          if (handed.keys.length > keys.length || handed.keys.some((key, i) => key !== keys[i])) continue;
          const rest = keys.slice(handed.keys.length);
          for (const next of await this.parametersOf(handed)) {
            if (rest.length > 0) out.push(...(await this.writesReaching(next, JSON.stringify(rest), name)));
            else for (const to of await this.reachedFrom(next)) out.push(...(await (await this.written(name)).withTraced(to)), ...(await this.unreadableOn(to)));
          }
        }
      }
    }
    // An answer given while a question is open may not be the last one.
    if (this.depth === 0) kept.set(key, out);
    return out;
  }

  // The arguments in the function of parameter `p` that are members of `p`: { keys, call, index }.
  async handedOn(p) {
    const kept = this.handedOnBy.get(p);
    if (kept) return kept;
    const ts = this.ts;
    const fn = p.parent;
    let calls = this.callsIn.get(fn);
    if (!calls) {
      this.callsIn.set(fn, (calls = []));
      walkNodes(ts, fn, (n) => {
        if (ts.isCallExpression(n) || ts.isNewExpression(n)) calls.push(n);
      });
    }
    const out = [];
    for (const call of calls) {
      for (const [index, argument] of (call.arguments || []).entries()) {
        if (ts.isSpreadElement(argument)) continue;
        for (const { base, keys } of await this.pathsOf(argument)) {
          if (base === p || (!ts.isParameter(base) && (await this.holdersOf(base)).includes(p))) out.push({ keys, call, index });
        }
      }
    }
    this.handedOnBy.set(p, out);
    return out;
  }

  // The parameters that get `base`, a `this` of a class or a member of it, as it is written there: no holder says which
  // object it is, so only the class's own calls are followed.
  async handedThis(base) {
    const ts = this.ts;
    let root = base;
    while (ts.isPropertyAccessExpression(root) || ts.isElementAccessExpression(root)) root = unwrap(ts, root.expression);
    if (root.kind !== ts.SyntaxKind.ThisKeyword) return [];
    const cls = this.a.thisContainer(root)?.parent;
    if (!cls || !ts.isClassLike(cls)) return [];
    let passed = this.thisArguments.get(cls);
    if (!passed) {
      this.thisArguments.set(cls, (passed = new Map()));
      walkNodes(ts, cls, (call) => {
        if (!ts.isCallExpression(call) && !ts.isNewExpression(call)) return;
        (call.arguments || []).forEach((argument, index) => {
          const text = unwrap(ts, argument).getText();
          if (!passed.has(text)) passed.set(text, []);
          passed.get(text).push({ call, index });
        });
      });
    }
    const out = [];
    for (const each of passed.get(base.getText()) || []) out.push(...(await this.parametersOf(each)));
    return out;
  }

  // The object literals whose member `name`, or with null whose every member, is read and taken further, with those a
  // spread copies into them. With a name, null where the object read is not one of them or another literal.
  async takenThrough(name) {
    const ts = this.ts;
    const out = new Set();
    for (const { from } of this.readsTaking(name)) {
      const queue = from ? [...(await this.holdersOf(from))] : [];
      // Of a read by any name, an object that is not known says nothing.
      if (name !== null && !(queue.length > 0 && queue.every((holder) => this.isLiteral(holder)))) return null;
      for (const holder of queue) {
        if (out.has(holder) || !this.isLiteral(holder)) continue;
        out.add(holder);
        for (const p of holder.properties) if (ts.isSpreadAssignment(p)) queue.push(...(await this.holdersOf(p.expression)));
      }
    }
    return out;
  }

  // Each read that takes further a member called `name`, or with null one the syntax does not name: the object, or
  // null where it is not written, and the access, or null for a pattern and `Object.values`.
  readsTaking(name) {
    let found = this.takingReads.get(name);
    if (!found) {
      this.takingReads.set(name, (found = []));
      for (const { sf, isTest } of this.a.readByPath) if (!isTest) this.collectTaken(sf, name, found);
    }
    return found;
  }

  collectTaken(sf, name, out) {
    const ts = this.ts;
    if (name !== null && !sf.text.includes(name)) return;
    const take = (node, from) => this.staysPut(node) || out.push({ from, read: node });
    walkNodes(ts, sf, (node) => {
      if (ts.isPropertyAccessExpression(node)) {
        if (name !== null && sf.text.endsWith(name, node.end) && node.name.text === name) take(node, node.expression);
      } else if (ts.isElementAccessExpression(node)) {
        const key = unwrap(ts, node.argumentExpression);
        const literal = ts.isStringLiteralLike(key) || ts.isNumericLiteral(key);
        if (literal ? key.text === name : name === null) take(node, node.expression);
      } else if (ts.isBindingElement(node) && ts.isObjectBindingPattern(node.parent)) {
        const key = node.propertyName || node.name;
        const unsaid = node.dotDotDotToken || ts.isComputedPropertyName(key);
        if (unsaid ? name !== null : nameText(ts, key) !== name) return;
        const holder = node.parent.parent;
        out.push({ from: ts.isVariableDeclaration(holder) ? holder.initializer || null : null, read: null });
      } else if (ts.isObjectLiteralExpression(node) && this.a.isWriteTarget(node)) {
        // `({ name: x, ...others } = o)`
        if (!node.properties.some((p) => (ts.isSpreadAssignment(p) ? name === null : nameText(ts, p.name) === name))) return;
        const p = node.parent;
        out.push({ from: ts.isBinaryExpression(p) && p.left === node ? p.right : null, read: null });
      } else if (name === null && ts.isCallExpression(node) && ["Object.values", "Object.entries"].includes(calledMember(ts, node))) {
        if (node.arguments[0]) out.push({ from: node.arguments[0], read: null });
      }
    });
  }

  // Whether the value `read` gives is only spread, asked about, replaced or has a member read: it gets no other name.
  staysPut(read) {
    const ts = this.ts;
    const K = ts.SyntaxKind;
    for (let node = read; ; node = node.parent) {
      const p = node.parent;
      if (isTransparent(ts, p) || ts.isAwaitExpression(p) || (ts.isConditionalExpression(p) && p.condition !== node)) continue;
      if (ts.isBinaryExpression(p)) {
        const op = p.operatorToken.kind;
        if (op === K.EqualsToken && p.left === node) return true;
        // What these give is one of their sides, which goes where they do.
        if (op === K.BarBarToken || op === K.QuestionQuestionToken || op === K.BarBarEqualsToken || op === K.QuestionQuestionEqualsToken) continue;
        if (op === K.AmpersandAmpersandToken || op === K.CommaToken) {
          if (p.right === node) continue;
          return true;
        }
        return [K.EqualsEqualsToken, K.EqualsEqualsEqualsToken, K.ExclamationEqualsToken, K.ExclamationEqualsEqualsToken, K.InstanceOfKeyword, K.InKeyword].includes(op);
      }
      if (ts.isPropertyAccessExpression(p) || ts.isElementAccessExpression(p)) {
        if (p.expression !== node) return true;
        let used = p;
        while (isTransparent(ts, used.parent)) used = used.parent;
        const called = ts.isCallExpression(used.parent) && used.parent.expression === used;
        return !called && !this.a.isWriteTarget(p);
      }
      if (ts.isCallExpression(p)) return calledMember(ts, p) === "Object.assign" && p.arguments.indexOf(node) > 0;
      if (ts.isIfStatement(p) || ts.isWhileStatement(p) || ts.isDoStatement(p) || ts.isConditionalExpression(p)) return true;
      if (ts.isPrefixUnaryExpression(p)) return p.operator === K.ExclamationToken || this.a.isWriteTarget(node);
      return ts.isSpreadAssignment(p) || ts.isTypeOfExpression(p) || ts.isVoidExpression(p) || ts.isExpressionStatement(p) || this.a.isWriteTarget(node);
    }
  }

  // What two reads of one member of the same known objects, written alike in a file, share; else `e` itself.
  // A member given itself thousands of times is then expanded once.
  async readKey(e) {
    const ts = this.ts;
    if (!ts.isPropertyAccessExpression(e) && !ts.isElementAccessExpression(e)) return e;
    const holders = await this.holdersOf(e.expression);
    if (holders.length === 0) return e;
    const marks = holders.map((holder) => {
      if (!this.marks.has(holder)) this.marks.set(holder, (this.marked += 1));
      return this.marks.get(holder);
    });
    return `${e.getSourceFile().fileName}:${e.getText()}:${marks}`;
  }

  async isNamespace(expr) {
    const e = unwrap(this.ts, expr);
    const d = this.ts.isIdentifier(e) ? await this.a.rawDeclOf(e) : null;
    return Boolean(d) && this.ts.isNamespaceImport(d);
  }

  // Whether anything writes a member called `name`, or one of those `base` is read through, directly or as what a
  // variable or a pattern was given.
  async isWritten(name, base) {
    if (this.sitesNamed(name).length > 0) return true;
    const ts = this.ts;
    const seen = new Set();
    const sites = (key) => key !== null && this.sitesNamed(key).length > 0;
    for (let e = base; e; ) {
      e = unwrap(ts, e);
      if (seen.has(e)) break;
      seen.add(e);
      if (ts.isPropertyAccessExpression(e)) {
        if (sites(e.name.text)) return true;
        e = e.expression;
      } else if (ts.isIdentifier(e)) {
        let [d] = await this.a.declsOf(e);
        for (; d && ts.isBindingElement(d) && ts.isObjectBindingPattern(d.parent); d = d.parent.parent) {
          if (sites(nameText(ts, d.propertyName || d.name))) return true;
        }
        e = d && ts.isVariableDeclaration(d) ? d.initializer : null;
      } else break;
    }
    return false;
  }

  sitesNamed(name) {
    if (this.sites === null) {
      this.sites = new Map();
      // By path, so that which write is named does not depend on the order files are given in.
      for (const src of this.a.readByPath) {
        if (src.isTest) continue;
        for (const write of this.a.fileFacts(src.sf).memberWrites) {
          if (!this.sites.has(write.member)) this.sites.set(write.member, []);
          this.sites.get(write.member).push({ ...write, file: src.path });
        }
      }
    }
    return this.sites.get(name) || [];
  }

  // The writes of member `name` by the holder they are made on.
  async written(name) {
    let found = this.byName.get(name);
    if (found === undefined) {
      found = this.resolveWrites(this.sitesNamed(name));
      this.byName.set(name, found);
    }
    return found;
  }

  // By holder, the writes on what holdersOf finds for their objects. `withTraced` adds, for a literal, those on
  // anything that may be it: tracing them reads much of the program, so it waits until a literal is asked about.
  async resolveWrites(sites) {
    await this.prefetch(sites);
    const byHolder = new Map();
    for (const w of sites) for (const holder of await this.targetsOf(w.object)) fileUnder(byHolder, holder, w);
    const traced = new Map(); // tied files -> traceWrites of them
    return {
      get: (holder) => byHolder.get(holder),
      withTraced: async (holder) => {
        if (holder === UNREAD || !this.isLiteral(holder)) return byHolder.get(holder) || [];
        const files = await this.tiedTo(holder.getSourceFile());
        let one = traced.get(files);
        if (!one) traced.set(files, (one = this.traceWrites(sites, byHolder, files)));
        return (await one).get(holder) || [];
      },
    };
  }

  // A literal's lists are put together only once it is asked for: each of thousands of writes may be on each of
  // thousands of literals.
  async traceWrites(sites, byHolder, files) {
    const shared = new Map(); // a set of literals -> the writes whose object may be any of them
    for (const w of sites) {
      if (!files.has(w.at.getSourceFile())) continue;
      const found = await this.origins.mayBe(w.object);
      if (found.size > 0) fileUnder(shared, found, w);
    }
    const groups = new Map();
    for (const [found, writes] of shared) {
      for (const each of found) if (this.ts.isObjectLiteralExpression(each)) fileUnder(groups, each, writes);
    }
    const joined = new Map();
    let order = null;
    return {
      get: (holder) => {
        if (!groups.has(holder)) return byHolder.get(holder);
        if (!joined.has(holder)) {
          order ||= new Map(sites.map((w, at) => [w, at]));
          const writes = new Set([...(byHolder.get(holder) || []), ...groups.get(holder).flat()]);
          joined.set(holder, [...writes].sort((x, y) => order.get(x) - order.get(y)));
        }
        return joined.get(holder);
      },
    };
  }

  // Every name the writes' objects are reached through, asked for together.
  async prefetch(sites) {
    const names = this.pickedKeys.splice(0);
    for (const { object } of sites) {
      for (let e = unwrap(this.ts, object); e; e = unwrap(this.ts, e.expression)) {
        const access = this.ts.isPropertyAccessExpression(e) || this.ts.isElementAccessExpression(e);
        // A pick's key is asked about with the object it picks from.
        if (this.ts.isElementAccessExpression(e) && this.ts.isIdentifier(e.argumentExpression)) names.push(e.argumentExpression);
        const name = access ? this.a.calleeName(e) : this.ts.isIdentifier(e) ? e : null;
        if (name && this.ts.isIdentifier(name)) names.push(name);
        if (!access) break;
      }
    }
    await this.a.checker.prefetchSymbols(names);
  }

  // The writes under a key the syntax does not give that are made on `holder`, in the order of their files. Only the
  // objects going by one of the holder's names, where it can be named, are asked about: minified code has thousands.
  async unreadableOn(holder) {
    if (holder === UNREAD) return this.sitesNamed(null);
    let found = this.unreadableByHolder.get(holder);
    if (found === undefined) {
      found = this.findUnreadable(holder);
      this.unreadableByHolder.set(holder, found);
    }
    return found;
  }

  async findUnreadable(holder) {
    if (this.sitesNamed(null).length === 0) return [];
    if (this.unreadable === null) {
      this.unreadableList = asSites(this.sitesNamed(null));
      this.unreadable = this.byLeaf(this.unreadableList);
    }
    // No name ties a literal to what a call gives, so the writes on that are read for every literal.
    const also = this.isLiteral(holder) ? await this.tiedOnCalls(this.unreadableList, holder) : [];
    const found = await this.sitesOn(this.unreadable, holder, also);
    const picked = await this.unreadablePicked();
    return [...found, ...this.markedWrites(holder, picked)];
  }

  // `sites` filed by what their objects may be written as.
  byLeaf(sites) {
    const filed = new ByKey(this);
    for (const site of sites) for (const leaf of this.leavesOf(site.write.object)) filed.add(leaf, site);
    return filed;
  }

  // The writes of `filed`, and of `also`, whose object holds `holder`: only those that a name may tie to it are read.
  async sitesOn(filed, holder, also = []) {
    const { names, within } = await this.reachOf(holder);
    const keys = this.isLiteral(holder) ? [...this.keysNaming(holder, names), holder] : this.keysNaming(holder, names);
    const near = new Set(also.filter((site) => within(site.write.object)));
    for (const key of keys) for (const site of filed.get(key)) if (within(site.write.object)) near.add(site);
    const sites = [...near].sort((x, y) => x.order - y.order);
    const unresolved = sites.filter((site) => site.holders === null);
    await this.prefetch(unresolved.map((site) => site.write));
    for (const site of unresolved) site.holders = await this.holdersOf(site.write.object);
    return sites.filter((site) => listHolds(site.holders, holder)).map((site) => site.write);
  }

  // writesOnCalls of those of `sites` in the files tied to `holder`, kept.
  async tiedOnCalls(sites, holder) {
    const files = await this.tiedTo(holder.getSourceFile());
    let kept = this.onCalls.get(sites);
    if (!kept) this.onCalls.set(sites, (kept = new Map()));
    let found = kept.get(files);
    if (!found) kept.set(files, (found = this.writesOnCalls(sites.filter((site) => files.has(site.write.at.getSourceFile())))));
    return found;
  }

  // Those of `sites` that write on what a call gives: on `get()`, or on `g` where `g` was declared with a call.
  async writesOnCalls(sites) {
    const ts = this.ts;
    await this.a.checker.prefetchSymbols(sites.map((site) => site.write.object).filter((object) => ts.isIdentifier(object)));
    const out = [];
    for (const site of sites) {
      let value = site.write.object;
      if (ts.isIdentifier(value)) {
        let d = await this.a.rawDeclOf(value);
        while (d && ts.isBindingElement(d)) d = d.parent.parent;
        value = d && ts.isVariableDeclaration(d) ? d.initializer : null;
      }
      if (value && this.leavesOf(value).some((leaf) => ts.isCallExpression(leaf) && !this.isLoad(leaf))) out.push(site);
    }
    return out;
  }

  // The writes `filed` under the marks of `holder`, by place: its marks are listed in the order they were made, which is
  // that of the questions asked.
  markedWrites(holder, filed) {
    const marks = this.entryMarks.get(holder);
    if (!marks) return [];
    return [...new Set(marks.flatMap((mark) => filed.get(mark) || []))].sort((x, y) => byPlace(x.at, y.at));
  }

  // The holders a write on `object` may be on: what holdersOf finds, and the marks of the entries `object` may be. A read
  // of an entry is not widened so: what it gives is not proven by being one of them.
  async targetsOf(object) {
    const held = await this.holdersOf(object);
    return this.isPicked(object) ? [...held, ...(await this.entriesOf(object))] : held;
  }

  unreadablePicked() {
    if (this.pickedUnreadable === null) this.pickedUnreadable = this.fileByMark(this.unreadableSites());
    return this.pickedUnreadable;
  }

  // The writes under a key that is not read whose object may be an entry: [object, write].
  unreadableSites() {
    return this.sitesNamed(null).filter((write) => this.isPicked(write.object)).map((write) => [write.object, write]);
  }

  // Each `[expression, item]` under the marks of the entries its expression may be, for expressions that may be one.
  async fileByMark(pairs) {
    const out = new Map();
    await this.prefetch(pairs.map(([object]) => ({ object })));
    for (const [expr, item] of pairs) {
      for (const mark of await this.entriesOf(expr)) {
        if (!out.has(mark)) out.set(mark, []);
        out.get(mark).push(item);
      }
    }
    return out;
  }

  // Whether `expr` is, or is a literal that keeps, what may be an entry: a name given it may then lead to one.
  keepsPicked(expr, names) {
    const ts = this.ts;
    const e = unwrap(ts, expr);
    if (this.isPicked(e, names)) return true;
    return ts.isObjectLiteralExpression(e) && e.properties.some((p) => ts.isPropertyAssignment(p) && this.isPicked(p.initializer, names));
  }

  // Whether `expr` may be an entry picked by a key, or a member of one, told from the syntax so that nothing else is
  // looked up. `names` are those given an entry, each with the functions or files that declare it so.
  isPicked(expr, names = this.a.fileFacts(expr.getSourceFile()).picked) {
    const ts = this.ts;
    return objectSources(ts, expr).some((value) => {
      let e = value;
      while (ts.isPropertyAccessExpression(e) || (ts.isElementAccessExpression(e) && this.a.calleeName(e))) e = unwrap(ts, e.expression);
      if (ts.isElementAccessExpression(e)) return true;
      const scopes = ts.isIdentifier(e) && names.get(e.text);
      if (!scopes) return false;
      for (let n = e.parent; n; n = n.parent) if (scopes.has(n)) return true;
      return false;
    });
  }

  // Files in `names` what `node` declares to hold an entry, after those declared before it in its file. Kept to its
  // function: minified code gives the same few names to everything.
  declarePicked(node, names) {
    const ts = this.ts;
    const declared = this.pickedNames(node, names);
    if (declared.length === 0) return;
    let scope = node.parent;
    while (!ts.isFunctionLike(scope) && !ts.isSourceFile(scope)) scope = scope.parent;
    const from = ts.isVariableDeclaration(node) && node.initializer && unwrap(ts, node.initializer);
    if (from && ts.isElementAccessExpression(from) && ts.isIdentifier(from.argumentExpression)) this.pickedKeys.push(from.argumentExpression);
    for (const name of declared) {
      if (!names.has(name)) names.set(name, new Set());
      names.get(name).add(scope);
    }
  }

  // The names `node` declares that hold an entry of an object, or may: what an import names is read in its own file.
  pickedNames(node, names) {
    const ts = this.ts;
    if (ts.isImportSpecifier(node)) return [node.name.text];
    const object = this.objectGoneOver(node);
    const pattern = ts.isArrayBindingPattern(node.name) ? node.name.elements[1] : null;
    if (object) return [object.entries ? pattern?.name : node.name].filter((name) => name && ts.isIdentifier(name)).map((name) => name.text);
    if (this.elementsOf(node).some((element) => this.isPicked(element, names))) return [node.name.text];
    if (!ts.isVariableDeclaration(node) || !node.initializer) return [];
    const from = this.keepsPicked(node.initializer, names);
    if (ts.isIdentifier(node.name)) return from ? [node.name.text] : [];
    if (!ts.isObjectBindingPattern(node.name)) return [];
    const taken = node.name.elements.filter((el) => from || (el.propertyName && ts.isComputedPropertyName(el.propertyName)));
    return taken.filter((el) => ts.isIdentifier(el.name)).map((el) => el.name.text);
  }

  // The marks of the entries `expr` may be, of objects the program writes out; none where it is not known whose.
  // `trail` is what one question has met: each expression with what it gave, null while it is being read.
  async entriesOf(expr, trail = { met: new Map(), circles: 0 }) {
    const out = new Set();
    for (const value of objectSources(this.ts, expr)) {
      for (const mark of await this.entriesFrom(unwrap(this.ts, value), trail)) out.add(mark);
    }
    return [...out];
  }

  // An expression met again gives what it gave. A list is kept for later questions only where no circle was met for it:
  // inside one, what is found depends on where the circle was entered.
  async entriesFrom(e, trail) {
    const kept = this.entriesFound.get(e);
    if (kept) return kept;
    const met = trail.met.get(e);
    if (met !== undefined) {
      if (met === null || met.circled) trail.circles += 1;
      return met ? met.marks : [];
    }
    trail.met.set(e, null);
    const circles = trail.circles;
    const marks = [...new Set(await this.readEntries(e, trail))];
    const circled = trail.circles !== circles;
    trail.met.set(e, { marks, circled });
    if (!circled) this.entriesFound.set(e, marks);
    return marks;
  }

  async readEntries(e, trail) {
    const ts = this.ts;
    if (ts.isElementAccessExpression(e) && !this.a.calleeName(e)) return this.picked(e.expression, await this.keysPicked(e.argumentExpression), trail);
    if (ts.isPropertyAccessExpression(e) || ts.isElementAccessExpression(e)) return this.entriesUnder(e.expression, this.a.calleeName(e).text, trail);
    if (!ts.isIdentifier(e)) return [];
    let d = await this.a.rawDeclOf(e);
    if (d && ts.isImportSpecifier(d)) [d] = await this.a.declsOf(e);
    return this.entriesNamedBy(d, trail);
  }

  // The marks of the entries member `name` of `base` may be: a member of an entry, or an entry a literal keeps.
  async entriesUnder(base, name, trail) {
    const ts = this.ts;
    const out = [];
    for (const mark of await this.entriesOf(base, trail)) out.push(await this.mark(mark, [name]));
    for (const holder of await this.holdersOf(base)) {
      if (holder.kind !== ts.SyntaxKind.ObjectLiteralExpression) continue;
      for (const p of holder.properties) {
        if (ts.isPropertyAssignment(p) && nameText(ts, p.name) === name && this.isPicked(p.initializer)) out.push(...(await this.entriesOf(p.initializer, trail)));
      }
    }
    return out;
  }

  async entriesNamedBy(d, trail) {
    const ts = this.ts;
    if (!d) return [];
    if (ts.isBindingElement(d)) {
      const holder = d.parent.parent;
      if (ts.isArrayBindingPattern(d.parent)) {
        const object = this.objectGoneOver(holder);
        return object?.entries && d.parent.elements[1] === d ? this.picked(object.base, null, trail) : [];
      }
      if (!ts.isVariableDeclaration(holder) || !holder.initializer) return [];
      const key = d.propertyName || d.name;
      if (ts.isComputedPropertyName(key)) return this.picked(holder.initializer, await this.keysPicked(key.expression), trail);
      const name = nameText(ts, key);
      return name === null ? [] : this.entriesUnder(holder.initializer, name, trail);
    }
    if (!ts.isVariableDeclaration(d) && !ts.isParameter(d)) return [];
    const elements = this.elementsOf(d);
    if (elements.length > 0) {
      const out = [];
      for (const element of elements) out.push(...(await this.entriesOf(element, trail)));
      return out;
    }
    const object = this.objectGoneOver(d);
    if (object) return object.entries ? [] : this.picked(object.base, null, trail);
    return ts.isVariableDeclaration(d) && d.initializer ? this.entriesOf(d.initializer, trail) : [];
  }

  async picked(base, keys, trail) {
    const out = [];
    for (const holder of [...(await this.holdersOf(base)), ...(this.isPicked(base) ? await this.entriesOf(base, trail) : [])]) out.push(await this.mark(holder, keys));
    return out;
  }

  // The one mark for an entry of `base` under one of `keys`, or under any where null.
  mark(base, keys) {
    let marks = this.picks.get(base);
    if (!marks) this.picks.set(base, (marks = new Map()));
    const key = JSON.stringify(keys);
    let made = marks.get(key);
    if (made === undefined) {
      made = this.makeMark(base, keys);
      marks.set(key, made);
    }
    return made;
  }

  async makeMark(base, keys) {
    const mark = { entry: base, members: new Set() };
    for (const holder of base.members || [base]) await this.addMembers(mark, holder, keys, new Set());
    for (const member of mark.members) {
      if (!this.entryMarks.has(member)) this.entryMarks.set(member, []);
      this.entryMarks.get(member).push(mark);
    }
    return mark;
  }

  // Adds to `mark` what the members of `holder` under `keys` hold, where it is an object or a held array written out.
  async addMembers(mark, holder, keys, met) {
    const ts = this.ts;
    if (met.has(holder)) return;
    met.add(holder);
    const addHeld = async (value) => {
      for (const held of await this.holdersOf(value)) mark.members.add(held);
    };
    if (holder.kind === ts.SyntaxKind.VariableDeclaration) {
      const array = holder.initializer && unwrap(ts, holder.initializer);
      if (!array || !ts.isArrayLiteralExpression(array)) return;
      // By index, so that each of many keys does not walk the whole array.
      for (const element of keys ? keys.filter((key) => /^\d+$/.test(key)).map((key) => array.elements[Number(key)]) : array.elements) {
        if (element) await addHeld(element);
      }
      return;
    }
    if (holder.kind !== ts.SyntaxKind.ObjectLiteralExpression) return;
    for (const p of holder.properties) {
      if (ts.isSpreadAssignment(p)) {
        for (const source of await this.holdersOf(p.expression)) await this.addMembers(mark, source, keys, met);
        continue;
      }
      const name = p.name && nameText(ts, p.name);
      if (keys && name !== null && !keys.includes(name)) continue;
      if (ts.isPropertyAssignment(p)) await addHeld(p.initializer);
      else if (ts.isShorthandPropertyAssignment(p)) await addHeld(p.name);
    }
  }

  // The names a key can only be: a constant string or number, or the variable of a loop over strings written out in its
  // head and not assigned again; null where it may be any.
  async keysPicked(expr) {
    const ts = this.ts;
    const literal = (e) => (e && (ts.isStringLiteralLike(unwrap(ts, e)) || ts.isNumericLiteral(unwrap(ts, e))) ? unwrap(ts, e).text : null);
    if (literal(expr) !== null) return [literal(expr)];
    const e = unwrap(ts, expr);
    const d = ts.isIdentifier(e) ? await this.a.rawDeclOf(e) : null;
    if (!d || !(ts.isVariableDeclaration(d) || ts.isParameter(d))) return null;
    if (ts.isVariableDeclaration(d) && this.a.isConstDeclaration(d) && literal(d.initializer) !== null) return [literal(d.initializer)];
    const list = this.goneOver(d);
    const array = list && unwrap(ts, list);
    if (!array || !ts.isArrayLiteralExpression(array) || (await this.a.isRewritten(d.name, d))) return null;
    const names = array.elements.map(literal);
    return names.includes(null) ? null : names;
  }

  isLiteral(holder) {
    return !holder.package && this.ts.isObjectLiteralExpression(holder);
  }

  // `this` is a literal in its functions, and a CommonJS module's exports at the top level of its file.
  keysNaming(holder, names) {
    return this.isLiteral(holder) || this.ts.isSourceFile(holder) ? [...names, "this"] : [...names];
  }

  // The holders an expression may stand for, followed through names, imports, members of literals, destructuring,
  // branches, `this` in an object literal's function and `arguments[n]`.
  //
  // Values that take their value from each other form a circle, closed as one group by Tarjan's algorithm and read
  // again until none of its lists grows. Each member then has its own whole list, which is kept: it is the same
  // whichever expression is asked about first.
  async holdersOf(expr, walk = null) {
    const ts = this.ts;
    const e = unwrap(ts, expr);
    if (ts.isObjectLiteralExpression(e)) return [e];
    const known = this.settled.get(e);
    if (known !== undefined) return known;
    if (walk === null) walk = newWalk();
    const at = walk.open.get(e);
    if (at !== undefined) {
      walk.low = Math.min(walk.low, at);
      walk.circles += 1;
      // What it has so far; nothing where it is still being read for the first time.
      return [...(walk.found.get(e) || [])];
    }
    const index = walk.stack.length;
    walk.open.set(e, index);
    walk.stack.push(e);
    const outer = walk.low;
    const circles = walk.circles;
    walk.low = index;
    await this.readHolders(e, walk);
    if (walk.low === index && walk.circles !== circles) await this.closeCircle(index, walk);
    const out = [...walk.found.get(e)];
    if (walk.low === index) {
      this.keepGroup(index, walk, walk.circles !== circles);
      // The circle is closed: whoever reads it now reads a whole list.
      walk.circles = circles;
    }
    walk.low = Math.min(outer, walk.low);
    return this.settled.get(e) || out;
  }

  // Adds what `node` gives now to its list; whether that grew.
  async readHolders(node, walk) {
    const read = await this.holdersBehind(node, walk);
    let found = walk.found.get(node);
    if (!found) walk.found.set(node, (found = new Set()));
    const size = found.size;
    for (const holder of read) found.add(holder);
    return found.size > size;
  }

  // Reads the circle from `index` on until no list grows, its newest member first and its oldest first in turn; what
  // that reading finds joins it. Stops where it turns out to be part of a wider circle, which its first member closes.
  async closeCircle(index, walk) {
    const outer = walk.waiting;
    for (let round = 0; walk.low === index; round += 1) {
      const group = walk.stack.slice(index);
      if (round === MAX_CIRCLE_ROUNDS) {
        for (const node of group) walk.found.get(node).add(UNREAD);
        break;
      }
      if (round % 2 === 0) group.reverse();
      walk.waiting = new Set();
      let grew = false;
      for (const node of group) grew = (await this.readHolders(node, walk)) || grew;
      if (grew || walk.stack.length > index + group.length) continue;
      if (walk.waiting.size === 0) break;
      for (const site of walk.waiting) this.selfHeld.add(site);
    }
    walk.waiting = outer;
  }

  // Keeps the lists of the expressions from `index` on. A circle's are in the order their holders are written, not the
  // order it was read in: a write on the first of them is the one named.
  keepGroup(index, walk, circle) {
    const group = walk.stack.splice(index);
    const order = circle ? [...new Set(group.flatMap((node) => [...walk.found.get(node)]))].sort(byPlace) : null;
    for (const node of group) {
      const found = walk.found.get(node);
      this.settled.set(node, order ? order.filter((holder) => found.has(holder)) : [...found]);
      walk.found.delete(node);
      walk.open.delete(node);
    }
  }

  // What `read` gives, else `otherwise`. In a circle an empty list may be one not filled yet, so the other reading of
  // `site` waits until the lists stop growing. It is then taken for good: what it gives goes round the circle, so the
  // list it was taken for need not stay empty.
  async orElse(site, walk, read, otherwise) {
    const circles = walk.circles;
    const found = await read();
    if (this.selfHeld.has(site)) return [...found, ...(await otherwise())];
    if (found.length > 0) return found;
    if (walk.circles === circles) return otherwise();
    walk.waiting.add(site);
    return found;
  }

  async holdersBehind(e, walk) {
    const ts = this.ts;
    const branches = objectSources(ts, e);
    if (branches.length > 1 || branches[0] !== e) {
      const out = [];
      for (const branch of branches) out.push(...(await this.holdersOf(branch, walk)));
      return out;
    }
    if (e.kind === ts.SyntaxKind.ThisKeyword) {
      // At the top level of a CommonJS file `this` is its `exports`.
      return this.a.thisContainer(e) ? this.literalOfThis(e) : this.exportsOf(e.getSourceFile(), walk);
    }
    if (ts.isCallExpression(e) || ts.isAwaitExpression(e)) {
      const module = await this.a.moduleOf(e, 0);
      if (module) return this.exportsOf((await module.declarationNodes())[0], walk);
      if (this.isLoad(e)) return this.packageOf(this.loadedSpecifier(e), null);
      if (ts.isAwaitExpression(e)) return this.holdersOf(e.expression, walk);
      // A call that hands back what its function did not make gives that very object, so a write on the result is one on it.
      const helper = await this.a.helperNamed(e);
      const out = [];
      for (const { value } of helper ? await this.handedBack(helper) : []) out.push(...(await this.holdersOf(value, walk)));
      return out;
    }
    if (ts.isIdentifier(e)) {
      return e.text === "exports" && this.a.isCommonJsName(e) ? this.exportsOf(e.getSourceFile(), walk) : this.holdersOfName(e, walk);
    }
    return ts.isPropertyAccessExpression(e) || ts.isElementAccessExpression(e) ? this.holdersOfAccess(e, walk) : [];
  }

  // A CommonJS module's exports: its file, and what it assigns to `module.exports`. An ES module's cannot be written.
  async exportsOf(sf, walk = newWalk()) {
    if (!sf || !this.ts.isSourceFile(sf)) return [];
    const facts = this.a.fileFacts(sf);
    if (facts.exportsUses === 0) return [];
    const out = [sf];
    for (const value of facts.wholeExports) out.push(...(await this.holdersOf(value, walk)));
    return out;
  }

  // The names and members `fn` returns that are not variables of its own, each with whether it is a parameter.
  async handedBack(fn) {
    const ts = this.ts;
    const out = [];
    for (const value of this.a.returnsOf(fn).flatMap((returned) => objectSources(ts, returned))) {
      let root = value;
      while (ts.isPropertyAccessExpression(root) || ts.isElementAccessExpression(root)) root = unwrap(ts, root.expression);
      if (root.kind === ts.SyntaxKind.ThisKeyword) out.push({ value, parameter: false });
      if (!ts.isIdentifier(root)) continue;
      const d = await this.a.rawDeclOf(root);
      const own = d && d.getSourceFile() === fn.getSourceFile() && d.pos >= fn.pos && d.end <= fn.end;
      if (d && (!own || ts.isParameter(d))) out.push({ value, parameter: Boolean(own) });
    }
    return out;
  }

  // What the variable of `for…of`, or the first parameter of a `forEach` or `map` callback, goes over; else null.
  goneOver(d) {
    const ts = this.ts;
    if (ts.isVariableDeclaration(d)) {
      const loop = d.parent.parent;
      return loop && ts.isForOfStatement(loop) && loop.initializer === d.parent ? loop.expression : null;
    }
    if (!ts.isParameter(d) || this.positional(d.parent)[0] !== d) return null;
    const call = d.parent.parent;
    const callee = call && ts.isCallExpression(call) && call.arguments[0] === d.parent ? unwrap(ts, call.expression) : null;
    return callee && ts.isPropertyAccessExpression(callee) && ["forEach", "map"].includes(callee.name.text) ? callee.expression : null;
  }

  // { base, entries } where `d` goes over `Object.values(base)` or `Object.entries(base)`, else null.
  objectGoneOver(d) {
    const ts = this.ts;
    const list = this.goneOver(d);
    const call = list && unwrap(ts, list);
    if (!call || !ts.isCallExpression(call) || call.arguments.length === 0) return null;
    const callee = unwrap(ts, call.expression);
    if (!ts.isPropertyAccessExpression(callee) || !ts.isIdentifier(callee.expression) || callee.expression.text !== "Object") return null;
    return ["values", "entries"].includes(callee.name.text) ? { base: call.arguments[0], entries: callee.name.text === "entries" } : null;
  }

  // The names and members in the array written out that `d` goes over: it is another name of each.
  elementsOf(d) {
    const ts = this.ts;
    const list = this.goneOver(d);
    const array = list && unwrap(ts, list);
    if (!array || !ts.isArrayLiteralExpression(array) || !ts.isIdentifier(d.name)) return [];
    return array.elements.map((e) => unwrap(ts, e)).filter((e) => ts.isIdentifier(e) || ts.isPropertyAccessExpression(e) || ts.isElementAccessExpression(e));
  }

  async holdersOfName(id, walk) {
    const ts = this.ts;
    const raw = await this.a.rawDeclOf(id);
    if (!raw) return [];
    if (!(ts.isImportClause(raw) || ts.isNamespaceImport(raw) || ts.isImportSpecifier(raw))) return this.holdersOfDecl(raw, walk);
    if (!ts.isImportSpecifier(raw)) {
      const statement = ts.isNamespaceImport(raw) ? raw.parent.parent : raw.parent;
      const module = await this.a.asModule(await this.a.checker.getSymbolAtLocation(statement.moduleSpecifier));
      const sf = module && (await module.declarationNodes())[0];
      if (sf && this.a.fileFacts(sf).exportsUses > 0) return this.exportsOf(sf, walk);
    }
    const [decl] = await this.a.declsOf(id);
    if (decl && decl !== raw) return this.holdersOfDecl(decl, walk);
    const statement = ts.isImportSpecifier(raw) ? raw.parent.parent.parent : ts.isNamespaceImport(raw) ? raw.parent.parent : raw.parent;
    const member = ts.isImportSpecifier(raw) ? (raw.propertyName || raw.name).text : null;
    return this.packageOf(statement.moduleSpecifier, member === DEFAULT ? null : member);
  }

  loadedSpecifier(expr) {
    let e = unwrap(this.ts, expr);
    while (this.ts.isAwaitExpression(e)) e = unwrap(this.ts, e.expression);
    return e.arguments[0];
  }

  // The holder of what `specifier` gives under `member`, or as a whole, when it names a package the program has no
  // declaration of: every file's import of it is the same object.
  packageOf(specifier, member) {
    if (!specifier || !this.ts.isStringLiteralLike(specifier) || !this.a.isPackageImport(specifier.text)) return [];
    const key = JSON.stringify([specifier.text, member]);
    if (!this.packages.has(key)) this.packages.set(key, { package: key, member });
    return [this.packages.get(key)];
  }

  async holdersOfDecl(d, walk) {
    const ts = this.ts;
    // `d` itself holds what is not seen: where reading its value leads to no holder.
    const held = (read) => this.orElse(d, walk, read, () => [d]);
    const of = (value) => held(async () => (value ? this.holdersOf(value, walk) : []));
    const elements = this.elementsOf(d);
    if (elements.length > 0) {
      return held(async () => {
        const out = [];
        for (const element of elements) out.push(...(await this.holdersOf(element, walk)));
        return out;
      });
    }
    if (ts.isParameter(d)) return ts.isIdentifier(d.name) ? [d] : [];
    if (ts.isSourceFile(d)) return this.exportsOf(d, walk);
    if (ts.isFunctionDeclaration(d) || ts.isClassDeclaration(d)) return [d];
    if (ts.isExportAssignment(d)) return of(d.expression);
    // A static field has one object, its class, so a read by any name is of what the field holds.
    if (ts.isPropertyDeclaration(d)) return d.modifiers?.some((m) => m.kind === ts.SyntaxKind.StaticKeyword) ? this.holdersOfField(d, walk) : [];
    if (ts.isPropertyAssignment(d)) return this.holdersOf(d.initializer, walk);
    if (ts.isShorthandPropertyAssignment(d)) return this.holdersOf(d.name, walk);
    if (ts.isBinaryExpression(d)) return this.holdersOf(d.right, walk);
    if (ts.isVariableDeclaration(d)) return ts.isIdentifier(d.name) ? of(d.initializer) : [];
    if (ts.isBindingElement(d) && ts.isObjectBindingPattern(d.parent)) {
      if (d.dotDotDotToken) return [d];
      const holder = d.parent.parent;
      const key = d.propertyName || d.name;
      if (!ts.isIdentifier(d.name) || !(ts.isIdentifier(key) || ts.isStringLiteral(key))) return [];
      return held(async () => (ts.isVariableDeclaration(holder) && holder.initializer ? this.membersOf(holder.initializer, key.text, walk) : []));
    }
    return [];
  }

  // What a field a class declares holds: what its first value and each `this.name = …` of the class give, or nothing
  // where one of those is not seen.
  async holdersOfField(d, walk) {
    const ts = this.ts;
    const name = memberNameText(ts, d.name);
    const own = !d.modifiers?.some((m) => m.kind === ts.SyntaxKind.StaticKeyword);
    const values = d.initializer ? [d.initializer] : [];
    for (const write of own && name !== null ? this.sitesNamed(name) : []) {
      const object = unwrap(ts, write.object);
      if (object.kind === ts.SyntaxKind.ThisKeyword && this.a.isInstanceThisOf(object, d.parent) && (write.value || write.fill)) values.push(write.value || write.fill);
    }
    const out = [];
    for (const value of values) {
      const held = await this.holdersOf(value, walk);
      if (held.length === 0 && !this.a.givesNothing(value)) return [];
      out.push(...held);
    }
    return out;
  }

  async holdersOfAccess(e, walk) {
    const ts = this.ts;
    const base = unwrap(ts, e.expression);
    if (ts.isIdentifier(base) && base.text === "module" && this.a.calleeName(e)?.text === "exports" && this.a.isCommonJsName(base)) {
      return this.exportsOf(e.getSourceFile(), walk);
    }
    const at = ts.isElementAccessExpression(e) && unwrap(ts, e.argumentExpression);
    const position = at && ts.isNumericLiteral(at) ? Number(at.text) : null;
    if (ts.isIdentifier(base) && base.text === "arguments" && ts.isElementAccessExpression(e)) {
      const fn = this.a.thisContainer(e);
      return position !== null && fn && ts.isFunctionLike(fn) ? [this.argumentAt(fn, position)] : [];
    }
    if (position !== null && ts.isIdentifier(base)) {
      const rest = await this.a.rawDeclOf(base);
      if (rest && ts.isParameter(rest) && rest.dotDotDotToken) return [this.argumentAt(rest.parent, this.positional(rest.parent).indexOf(rest) + position)];
    }
    const key = this.a.calleeName(e);
    if (!key) return [];
    const declared = async () => {
      const [decl] = await this.a.declsOf(key);
      if (!decl) return [];
      // A field's type says nothing of what another object of that type holds.
      const own = ts.isPropertyDeclaration(decl) && (base.kind === ts.SyntaxKind.ThisKeyword || (await this.madeBy(base)) !== null);
      return own ? this.holdersOfField(decl, walk) : this.holdersOfDecl(decl, walk);
    };
    return this.orElse(e, walk, () => this.membersOf(e.expression, key.text, walk), declared);
  }

  // What member `key` of `base` holds, in an object literal or as a module's export.
  async membersOf(base, key, walk) {
    const ts = this.ts;
    const out = [];
    for (const holder of await this.holdersOf(base, walk)) {
      if (holder === UNREAD) out.push(UNREAD);
      if (!ts.isObjectLiteralExpression(holder)) continue;
      for (const p of holder.properties) {
        if (!p.name || !(ts.isIdentifier(p.name) || ts.isStringLiteral(p.name)) || p.name.text !== key) continue;
        if (ts.isPropertyAssignment(p)) out.push(...(await this.holdersOf(p.initializer, walk)));
        else if (ts.isShorthandPropertyAssignment(p)) out.push(...(await this.holdersOf(p.name, walk)));
      }
    }
    if (out.length > 0) return out;
    const module = await this.a.moduleOf(base, 0);
    const exported = module && (await this.a.listedExport(module, key));
    const target = exported && (await this.a.resolveAlias(exported));
    const decl = target && (await target.declarationNodes())[0];
    return decl ? this.holdersOfDecl(decl, walk) : [];
  }

  // The parameters `fn` takes its arguments in; a `this` annotation is none of them.
  positional(fn) {
    const first = fn.parameters[0]?.name;
    return first && this.ts.isIdentifier(first) && first.text === "this" ? fn.parameters.slice(1) : [...fn.parameters];
  }

  // The holder of the argument `fn` gets at `position`: the parameter that names it, else a place of its own.
  argumentAt(fn, position) {
    const param = this.positional(fn)[position];
    if (param && !param.dotDotDotToken) return param;
    let places = this.slots.get(fn);
    if (!places) this.slots.set(fn, (places = new Map()));
    if (!places.has(position)) places.set(position, { slot: fn, position, getSourceFile: () => fn.getSourceFile() });
    return places.get(position);
  }

  // The literal whose function `this` is written in.
  literalOfThis(node) {
    const fn = this.a.thisContainer(node);
    const member = fn && this.ts.isPropertyAssignment(fn.parent) ? fn.parent : fn;
    return member && this.ts.isObjectLiteralExpression(member.parent) ? [member.parent] : [];
  }

  // The parameters of the program's functions that get `holder`: a call hands it to them, as the argument itself or by
  // a name, or their default is it.
  async handedTo(holder) {
    let found = this.handed.get(holder);
    if (found === undefined) {
      found = this.findHandedTo(holder);
      this.handed.set(holder, found);
    }
    return found;
  }

  async findHandedTo(holder) {
    const { born, names, within } = await this.reachOf(holder);
    const out = [...born.params];
    const passed = [...born.passed];
    const keys = this.keysNaming(holder, names);
    const near = keys.flatMap((n) => this.argumentsNamed(n)).filter(({ call }) => within(call));
    await this.a.checker.prefetchSymbols(near.map((x) => x.at).filter(Boolean));
    for (const x of near) if (listHolds(await this.holdersOf(x.value), holder)) passed.push(x);
    const picked = await this.argumentsPicked();
    passed.push(...(this.entryMarks.get(holder) || []).flatMap((mark) => picked.get(mark) || []));
    for (const x of passed) out.push(...(await this.parametersOf(x)));
    for (const param of keys.flatMap((n) => this.defaultsNamed(n)).filter(within)) {
      if (listHolds(await this.holdersOf(param.initializer), holder)) out.push(param);
    }
    // In the order they stand, not the order the names were met in: a write through one of them is the one named.
    return out.sort(byPlace);
  }

  // The arguments of the program's calls by the marks of the entries they may be: { call, index }.
  argumentsPicked() {
    if (this.pickedArguments === null) this.pickedArguments = this.fileByMark(this.allArguments());
    return this.pickedArguments;
  }

  allArguments() {
    const out = [];
    for (const src of this.a.readByPath) {
      if (src.isTest) continue;
      const facts = this.a.fileFacts(src.sf);
      for (const call of [...facts.calls, ...facts.constructions]) {
        (call.arguments || []).forEach((arg, index) => {
          // Told here, so that nothing is made for the arguments that can be no entry, nearly all of them.
          if (!this.ts.isSpreadElement(arg) && this.isPicked(arg)) out.push([arg, { call, index }]);
        });
      }
    }
    return out;
  }

  // The keys `holder` is given where it is made, and the arguments and parameter defaults it is written as. A variable
  // is keyed by the scope that declares it; a global, a property and an export by its name.
  birthOf(holder) {
    const ts = this.ts;
    const K = ts.SyntaxKind;
    const born = { names: [], passed: [], params: [] };
    const give = (key) => {
      if (key !== null) born.names.push(key);
    };
    const param = (p) => {
      if (ts.isIdentifier(p.name)) give(this.keyOf(p.name.text, p));
      give(this.localKey(p.parent, ARGUMENTS));
    };
    if (holder.package) return { ...born, names: holder.member === null ? [WHOLE, DEFAULT] : [holder.member] };
    if (holder.slot) return { ...born, names: [this.localKey(holder.slot, ARGUMENTS)] };
    if (ts.isSourceFile(holder)) return { ...born, names: [WHOLE] };
    if (!ts.isObjectLiteralExpression(holder)) {
      if (ts.isParameter(holder)) param(holder);
      else if (holder.name && ts.isIdentifier(holder.name)) {
        const declaration = ts.isFunctionDeclaration(holder) || ts.isClassDeclaration(holder);
        give(this.keyOf(holder.name.text, declaration ? holder.parent : holder));
        // An importer, or a reader of its namespace, asks for it by this name.
        if (declaration && holder.modifiers?.some((m) => m.kind === K.ExportKeyword)) give(holder.name.text);
      }
      if (ts.isExportAssignment(holder) || holder.modifiers?.some((m) => m.kind === K.DefaultKeyword)) give(DEFAULT);
      return born;
    }
    for (let c = holder; ; c = c.parent) {
      const p = c.parent;
      // `o.m = {…}` also names it `m`, as do `||=`, `??=` and `&&=`.
      const assigns = [K.EqualsToken, K.BarBarEqualsToken, K.QuestionQuestionEqualsToken, K.AmpersandAmpersandEqualsToken];
      const stored = ts.isBinaryExpression(p) && assigns.includes(p.operatorToken.kind) && p.right === c && !ts.isIdentifier(unwrap(ts, p.left));
      if (stored) give(this.nameOf(unwrap(ts, p.left)));
      if (givesValue(ts, p, c)) continue;
      if (ts.isVariableDeclaration(p) && ts.isIdentifier(p.name)) give(this.keyOf(p.name.text, p));
      else if (ts.isPropertyAssignment(p) || ts.isPropertyDeclaration(p)) give(memberNameText(ts, p.name));
      else if (ts.isExportAssignment(p)) give(p.isExportEquals ? WHOLE : DEFAULT);
      else if (ts.isParameter(p)) {
        born.params.push(p);
        param(p);
      } else if (ts.isCallExpression(p) && p.arguments.includes(c)) born.passed.push({ call: p, index: p.arguments.indexOf(c) });
      return born;
    }
  }

  // Every key `holder` may go by, and whether a node is in a file that can name what its file declares.
  async reachOf(holder) {
    let found = this.reaches.get(holder);
    if (found === undefined) {
      found = this.findReach(holder);
      this.reaches.set(holder, found);
    }
    return found;
  }

  async findReach(holder) {
    const born = this.birthOf(holder);
    const sf = holder.package ? null : holder.getSourceFile();
    const files = sf && (await this.filesNaming(sf));
    const within = (node) => !files || files.has(node.getSourceFile());
    const names = new Set(born.names);
    // `this` may be kept under another name.
    const whole = holder === sf;
    if (whole || this.isLiteral(holder)) {
      this.index(sf);
      for (const { node, to } of this.bindings.get("this")) {
        if (node.getSourceFile() !== sf) continue;
        if (whole ? !this.a.thisContainer(node) : node.pos >= holder.pos && node.end <= holder.end) names.add(this.boundKey(to));
      }
    }
    let everywhere = false;
    for (const key of names) {
      if (typeof key === "object") this.index(key.scope.getSourceFile());
      else if (!everywhere) {
        everywhere = true;
        for (const file of files || this.a.readByPath.filter((src) => !src.isTest).map((src) => src.sf)) this.index(file);
      }
      for (const b of this.bindings.get(key)) if (within(b.node)) names.add(this.boundKey(b.to));
    }
    return { born, names, within };
  }

  // Whether what `sf` declares at its top level is its own, and not the global scope's.
  isModule(sf) {
    let found = this.modules.get(sf);
    if (found === undefined) {
      const ts = this.ts;
      found =
        this.a.fileFacts(sf).exportsUses > 0 ||
        sf.statements.some((s) => ts.isImportDeclaration(s) || ts.isExportDeclaration(s) || ts.isExportAssignment(s) || s.modifiers?.some((m) => m.kind === ts.SyntaxKind.ExportKeyword));
      this.modules.set(sf, found);
    }
    return found;
  }

  // The key a name read or declared at `node` is followed by.
  keyOf(name, node) {
    const scope = this.a.bindingScope(node, name);
    return !scope || (this.ts.isSourceFile(scope) && !this.isModule(scope)) ? name : this.localKey(scope, name);
  }

  localKey(scope, name) {
    let names = this.locals.get(scope);
    if (!names) this.locals.set(scope, (names = new Map()));
    if (!names.has(name)) names.set(name, { scope, name });
    return names.get(name);
  }

  // A binding's target: a name as it stands, or the identifier that declares a variable.
  boundKey(to) {
    return typeof to === "object" ? this.keyOf(to.text, to) : to;
  }

  // Each form holdersOf follows from one key to another: { to, node }.
  index(sf) {
    if (this.indexed.has(sf)) return;
    this.indexed.add(sf);
    const ts = this.ts;
    const bind = (from, to, node) => {
      if (from !== null && to !== null) this.bindings.add(from, { to, node });
    };
    const bindValue = (value, to, node) => {
      for (const leaf of this.leavesOf(value)) bind(leaf, to, node);
    };
    const facts = this.a.fileFacts(sf);
    for (const node of facts.bindings) {
      if (!node.kind) bindValue(node.value, node.name, node.value);
      else if (ts.isPropertyAssignment(node) || ts.isPropertyDeclaration(node)) bindValue(node.initializer, memberNameText(ts, node.name), node);
      else if (ts.isShorthandPropertyAssignment(node)) bind(node.name, node.name.text, node);
      else if (ts.isVariableDeclaration(node)) {
        const exported = this.a.isExportedDeclaration(node);
        const declare = (name) => {
          if (exported) bind(name, name.text, node);
          return name;
        };
        if (ts.isIdentifier(node.name)) bindValue(node.initializer, declare(node.name), node);
        else if (ts.isObjectBindingPattern(node.name)) {
          for (const el of node.name.elements) {
            const key = el.propertyName || el.name;
            if (ts.isIdentifier(el.name) && (ts.isIdentifier(key) || ts.isStringLiteral(key))) bind(key.text, declare(el.name), node);
          }
        }
      }
    }
    for (const w of facts.memberWrites) if (w.value && w.member !== null) bindValue(w.value, w.member, w.at);
    for (const value of facts.wholeExports) bindValue(value, WHOLE, value);
    for (const s of sf.statements) {
      if (ts.isImportDeclaration(s)) {
        const clause = s.importClause;
        const named = clause?.namedBindings;
        if (clause?.name) for (const from of [DEFAULT, WHOLE]) bind(from, clause.name, s);
        if (named && ts.isNamespaceImport(named)) bind(WHOLE, named.name, s);
        for (const el of named?.elements || []) bind(nameText(ts, el.propertyName || el.name), el.name, s);
      } else if (ts.isExportDeclaration(s) && s.exportClause) {
        if (ts.isNamespaceExport(s.exportClause)) bind(WHOLE, s.exportClause.name.text, s);
        else {
          for (const el of s.exportClause.elements) {
            const from = el.propertyName || el.name;
            bind(s.moduleSpecifier ? nameText(ts, from) : from, nameText(ts, el.name), s);
          }
        }
      } else if (ts.isExportAssignment(s)) bindValue(s.expression, s.isExportEquals ? WHOLE : DEFAULT, s);
    }
  }

  // The expressions `expr` takes its value from, through `await` of anything but a load.
  leavesOf(expr) {
    return objectSources(this.ts, expr).flatMap((e) => (this.ts.isAwaitExpression(e) && !this.isLoad(e) ? this.leavesOf(e.expression) : [e]));
  }

  // How the value of a leaf is written: its name, or what stands for one; null when holdersOf follows it from none.
  spellingOf(e) {
    const ts = this.ts;
    if (this.isLoad(e)) return WHOLE;
    if (ts.isIdentifier(e)) return e.text === "exports" && this.a.isCommonJsName(e) ? WHOLE : e.text;
    if (e.kind === ts.SyntaxKind.ThisKeyword) return "this";
    if (!ts.isPropertyAccessExpression(e) && !ts.isElementAccessExpression(e)) return null;
    const base = unwrap(ts, e.expression);
    const name = this.a.calleeName(e)?.text ?? null;
    if (ts.isIdentifier(base)) {
      if (base.text === "module" && name === "exports" && this.a.isCommonJsName(base)) return WHOLE;
      // `arguments[n]`, and `rest[n]` of a rest parameter.
      if (ts.isElementAccessExpression(e) && (base.text === "arguments" || ts.isNumericLiteral(unwrap(ts, e.argumentExpression)))) return ARGUMENTS;
    }
    return name;
  }

  // The key the value of a leaf is read under.
  nameOf(e) {
    const spelling = this.spellingOf(e);
    if (spelling === ARGUMENTS) {
      const base = unwrap(this.ts, e.expression);
      const fn = base.text === "arguments" ? this.a.thisContainer(e) : this.restOwner(e, base.text);
      return fn ? this.localKey(fn, ARGUMENTS) : null;
    }
    return typeof spelling === "string" && this.ts.isIdentifier(e) ? this.keyOf(spelling, e) : spelling;
  }

  // The function whose rest parameter `name` is where `node` reads it, else null.
  restOwner(node, name) {
    const scope = this.a.bindingScope(node, name);
    const last = scope && this.ts.isFunctionLike(scope) ? scope.parameters[scope.parameters.length - 1] : null;
    return last && last.dotDotDotToken && this.ts.isIdentifier(last.name) && last.name.text === name ? scope : null;
  }

  // The files a value made in `sf` is traced through: those that imports and loads tie to it, either way. One set stands
  // for each such group. A script shares its scope with every other, but in an app that is thousands of files of
  // vendored bundles, so it stands alone.
  async tiedTo(sf) {
    const importers = await this.importers();
    this.ties ||= this.tiesOf(importers);
    if (!this.ties.has(sf)) this.ties.set(sf, new Set([sf]));
    return this.ties.get(sf);
  }

  tiesOf(importers) {
    const files = this.a.readByPath.filter((src) => !src.isTest).map((src) => src.sf);
    const next = new Map(files.map((sf) => [sf, []]));
    const tie = (one, other) => {
      if (!next.has(one) || !next.has(other)) return;
      next.get(one).push(other);
      next.get(other).push(one);
    };
    for (const [file, of] of importers) for (const importer of of) tie(file, importer);
    const group = new Map();
    for (const sf of files) {
      if (group.has(sf)) continue;
      const tied = new Set([sf]);
      for (const each of tied) for (const other of next.get(each)) tied.add(other);
      for (const each of tied) group.set(each, tied);
    }
    return group;
  }

  // The files that can name what `sf` declares at its top level: itself and those that import it, through any number
  // of files; null for a script, whose names are every file's.
  async filesNaming(sf) {
    if (!this.isModule(sf)) return null;
    const importers = await this.importers();
    const files = new Set([sf]);
    for (const file of files) for (const importer of importers.get(file) || []) files.add(importer);
    return files;
  }

  importers() {
    if (this.imports === null) {
      this.imports = (async () => {
        const ts = this.ts;
        const specifiers = [];
        for (const src of this.a.readByPath) {
          if (src.isTest) continue;
          const add = (specifier, load) => specifier && ts.isStringLiteralLike(specifier) && specifiers.push({ sf: src.sf, specifier, load });
          for (const s of src.sf.statements) if (ts.isImportDeclaration(s) || ts.isExportDeclaration(s)) add(s.moduleSpecifier, false);
          for (const call of this.a.fileFacts(src.sf).calls) if (this.isLoad(call)) add(call.arguments[0], true);
        }
        await this.a.checker.prefetchSymbols(specifiers.map((x) => x.specifier));
        const importers = new Map();
        for (const { sf, specifier, load } of specifiers) {
          let module = await this.a.asModule(await this.a.checker.getSymbolAtLocation(specifier));
          // A name from an import the checker cannot resolve leads nowhere; a load is also resolved by its file name.
          if (!module && load && !this.a.isPackageImport(specifier.text)) module = await this.a.moduleNamed(specifier.text, sf);
          const file = module && (await module.declarationNodes())[0];
          if (!file) continue;
          if (!importers.has(file)) importers.set(file, []);
          importers.get(file).push(sf);
        }
        return importers;
      })();
    }
    return this.imports;
  }

  isLoad(expr) {
    const ts = this.ts;
    let e = unwrap(ts, expr);
    while (ts.isAwaitExpression(e)) e = unwrap(ts, e.expression);
    return ts.isCallExpression(e) && (e.expression.kind === ts.SyntaxKind.ImportKeyword || (ts.isIdentifier(e.expression) && e.expression.text === "require"));
  }

  // The arguments of the program's calls that may pass what `name` holds: { call, index, value, at }.
  argumentsNamed(name) {
    return this.entriesNamed(this.args, name, (sf, args) => {
      const ts = this.ts;
      const facts = this.a.fileFacts(sf);
      for (const call of [...facts.calls, ...facts.constructions]) {
        (call.arguments || []).forEach((arg, index) => {
          if (ts.isSpreadElement(arg)) return;
          for (const value of this.leavesOf(arg)) args.add(value, { call, index, value, at: this.a.calleeName(value) });
        });
      }
    });
  }

  // The parameters whose default may be what `name` holds.
  defaultsNamed(name) {
    return this.entriesNamed(this.defaults, name, (sf, defaults) => {
      for (const param of this.a.fileFacts(sf).bindings) {
        if (!param.kind || !this.ts.isParameter(param) || !this.ts.isIdentifier(param.name)) continue;
        for (const leaf of this.leavesOf(param.initializer)) defaults.add(leaf, param);
      }
    });
  }

  // What `indexes` files under `name`, in the order of the files. A file is indexed once a name asked for can be read
  // in it, which for a variable and a literal is their own file only: a bundle has calls by the hundred thousand.
  entriesNamed(indexes, name, index) {
    this.order ||= new Set(this.a.readByPath.filter((src) => !src.isTest).map((src) => src.sf));
    const own = typeof name === "object" ? (name.kind === undefined ? name.scope : name).getSourceFile() : null;
    const out = [];
    for (const sf of own ? [own] : this.order) {
      if (!this.order.has(sf)) continue;
      let filed = indexes.get(sf);
      if (!filed) {
        indexes.set(sf, (filed = new ByKey(this)));
        index(sf, filed);
      }
      for (const entry of filed.get(name)) out.push(entry);
    }
    return out;
  }

  // The parameters an argument of a call arrives in.
  async parametersOf({ call, index }) {
    const ts = this.ts;
    if (call.arguments.slice(0, index).some((a) => ts.isSpreadElement(a))) return [];
    const written = unwrap(ts, call.expression);
    const out = await this.argumentsOf(written, index);
    // `f.call(thisArg, x)` hands `x` to the first parameter of `f`.
    if (index > 0 && ts.isPropertyAccessExpression(written) && written.name.text === "call") {
      out.push(...(await this.argumentsOf(unwrap(ts, written.expression), index - 1)));
    }
    return out;
  }

  // Where the argument at `position` arrives in each function `callee` may call.
  async argumentsOf(callee, position) {
    return (await this.functionsCalled(callee)).filter((fn) => this.readsArgument(fn, position)).map((fn) => this.argumentAt(fn, position));
  }

  // The functions `callee` may call.
  async functionsCalled(callee) {
    const ts = this.ts;
    // `((o) => {})(x)` calls the function written there.
    const fns = ts.isFunctionLike(callee) ? [callee] : [];
    const name = this.a.calleeName(callee);
    for (const d of name ? await this.a.declsOf(name) : []) {
      // `exports.f = function (o) {}` and `export default (o) => {}` declare a function too.
      const value = ts.isBinaryExpression(d) ? d.right : ts.isExportAssignment(d) ? d.expression : null;
      const field = ts.isPropertyDeclaration(d) && d.initializer ? unwrap(ts, d.initializer) : null;
      const fn = value ? unwrap(ts, value) : field || this.a.functionOfDecl(d);
      if (fn && ts.isFunctionLike(fn)) fns.push(fn);
      else {
        const made = await this.constructorOf(value ? fn : d);
        if (made) fns.push(made);
      }
      for (const override of await this.a.overridesAt(callee, d)) {
        // A getter runs what it returns.
        for (const value of ts.isGetAccessor(override) ? this.a.returnsOf(override) : [override]) {
          const other = await this.a.functionValue(value);
          if (other && !ts.isGetAccessor(other)) fns.push(other);
        }
      }
    }
    if (callee.kind === ts.SyntaxKind.SuperKeyword) {
      let cls = callee.parent;
      while (cls && !ts.isClassLike(cls)) cls = cls.parent;
      const made = cls && (await this.constructorOf(cls, new Set(), true));
      if (made) fns.push(made);
    }
    return fns;
  }

  // The constructor that runs for `new` of what `d` declares: the class's own, else that of the class it extends; with
  // `inherited`, the latter, which `super` runs.
  async constructorOf(d, seen = new Set(), inherited = false) {
    const ts = this.ts;
    const cls = d && ts.isVariableDeclaration(d) && d.initializer ? unwrap(ts, d.initializer) : d;
    if (!cls || !ts.isClassLike(cls) || seen.has(cls)) return null;
    seen.add(cls);
    const own = !inherited && cls.members.find((member) => ts.isConstructorDeclaration(member) && member.body);
    if (own) return own;
    const extended = cls.heritageClauses?.find((clause) => clause.token === ts.SyntaxKind.ExtendsKeyword)?.types[0]?.expression;
    const name = extended && this.a.calleeName(extended);
    for (const declared of name ? await this.a.declsOf(name) : []) {
      const made = await this.constructorOf(declared, seen);
      if (made) return made;
    }
    return null;
  }

  // Whether `fn` can reach the argument at `index`: by a parameter, a rest, or `arguments`, which an arrow has not.
  readsArgument(fn, index) {
    const params = this.positional(fn);
    if (index < params.length || params[params.length - 1]?.dotDotDotToken) return true;
    return !this.ts.isArrowFunction(fn) && fn.getSourceFile().text.slice(fn.pos, fn.end).includes("arguments");
  }
}

module.exports = { MemberWrites };
