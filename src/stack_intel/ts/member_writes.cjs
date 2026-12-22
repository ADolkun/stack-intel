"use strict";
// Which members of an object something writes after the object is made, anywhere in the program. An object stands for
// itself as a "holder": its literal; else the parameter, the rest element or the variable that holds a value the
// analysis cannot see; or the source file, for a CommonJS module's exports.

const { isFreeze, isTransparent, unwrapValue: unwrap } = require("./common.cjs");

const MAX_HOPS = 8;
// The key, among arguments by name, of those that load a module where they stand.
const LOAD = Symbol("a load passed as an argument");

class MemberWrites {
  constructor(analyzer) {
    this.a = analyzer;
    this.ts = analyzer.ts;
    this.sites = null; // member name, or null for a key the syntax does not give -> its writes, outside test files
    this.byName = new Map(); // member name -> Map of holder -> writes
    this.holderCache = new WeakMap(); // expression -> holdersOf, for a question asked at depth 0
    this.handed = new Map(); // holder -> the parameters calls hand it to
    this.modules = null; // source file -> the parameters calls hand its exports to
    this.imports = null; // source file -> the files that import or load it
    this.args = null; // name -> the call arguments that end in it
    this.keys = null; // name -> the property names an object literal holds its value under
    this.names = new Map(); // name -> every name its value may be handed on by
    this.answers = new WeakMap(); // node -> Map of question -> answer
    this.open = new WeakMap(); // node -> the questions being read about it
    this.depth = 0;
    this.cuts = 0;
  }

  // The first write that may change member `name` of one of `holders`, or null: { object, at, file, name }. `has`: the
  // object gives the member itself, so a write that only fills a missing one leaves it. `stated`: the method the reader
  // takes the member for, as a string or the expression the object gives it, so a write of that method leaves it too.
  // `lacks`: whether the object is made without a member, so a fill that also asks for it does not happen.
  //
  // One walk over a set: the holders, the parameters calls hand them to, and what is copied onto them.
  async find(holders, name, { has = false, stated = null, lacks = null } = {}) {
    if (holders.length === 0 || (this.sitesNamed(name).length === 0 && this.sitesNamed(null).length === 0)) return null;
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
    for (const { holder, via, copied } of queue) {
      const hit = (w) => ({ ...(via || w), name });
      // No write changes a member of a literal that is frozen where it is made.
      const frozen = this.isFrozen(holder);
      for (const w of frozen ? [] : (await this.written(name)).get(holder) || []) {
        if (!via && lacks && stated !== null && (await this.neverFills(w, holders, lacks))) continue;
        if (await this.differs(w, has && !via, stated)) return hit(w);
      }
      for (const w of frozen ? [] : (await this.written(null)).get(holder) || []) {
        const sources = this.copiedBy(w.at);
        if (sources === null) {
          if (await this.evaluated(w.at, name, () => this.a.writeMayName(w.at, name))) return hit(w);
          continue;
        }
        for (const source of sources) if (!(await copy(source, via || w))) return hit(w);
      }
      if (copied) {
        for (const p of holder.properties) {
          if (ts.isSpreadAssignment(p)) {
            if (!(await copy(p.expression, via))) return hit(via);
          } else if (p.name && (await this.evaluated(p.name, name, () => this.a.keyMayBe(p, name)))) return hit(via);
        }
      }
      for (const param of frozen ? [] : await this.handedTo(holder)) add(param, via, false);
    }
    return null;
  }

  // Whether the write `w` asks for a member that the object is made without and nothing gives it.
  async neverFills(w, holders, lacks) {
    for (const need of w.needs || []) if ((await lacks(need)) && !(await this.find(holders, need))) return true;
    return false;
  }

  isFrozen(node) {
    let c = node;
    while (isTransparent(this.ts, c.parent)) c = c.parent;
    return isFreeze(this.ts, c.parent) && c.parent.arguments[0] === c;
  }

  // Whether the named write `w` may give its member another value than the reader takes it for.
  async differs(w, has, stated) {
    if (has && w.fill) return false;
    if (stated === null) return true;
    // A method is compared in capitals, so upper-casing it changes at most a missing one.
    const kept = await this.a.writtenMethodKept(w);
    if (kept !== undefined && (has || kept === null)) return false;
    const given = kept || w.fill || w.value;
    if (!given) return true;
    return this.evaluated(w, stated, async () => {
      const method = typeof stated === "string" ? stated : await this.a.methodText(stated);
      return method === null || (await this.a.methodText(given)) !== method;
    });
  }

  // The answer of `read`, which asks the evaluator about `node` and so may come back here. A write met again while it
  // is read is taken to change nothing, and a "no" that rests on that is kept only for the question that began the
  // reading: every answer is then the least the program supports, whoever asked first and in what order.
  async evaluated(node, question, read) {
    const known = this.answers.get(node)?.get(question);
    if (known !== undefined) return known;
    let open = this.open.get(node);
    if (!open) this.open.set(node, (open = new Set()));
    if (open.has(question)) {
      this.cuts += 1;
      return false;
    }
    const outermost = this.depth === 0;
    const cuts = this.cuts;
    open.add(question);
    this.depth += 1;
    let answer;
    try {
      answer = await read();
    } finally {
      open.delete(question);
      this.depth -= 1;
    }
    if (answer || outermost || this.cuts === cuts) {
      if (!this.answers.has(node)) this.answers.set(node, new Map());
      this.answers.get(node).set(question, answer);
    }
    return answer;
  }

  // The sources an `Object.assign` or `defineProperties` copies members from, null for any other write.
  copiedBy(at) {
    if (!this.ts.isCallExpression(at)) return null;
    const method = this.a.calleeName(at.expression).text;
    if (method === "assign") return at.arguments.slice(1);
    return method === "defineProperties" ? [at.arguments[1]] : null;
  }

  // The object literals a copied value may be, none for a value that has no member; null when it may be anything else.
  async sourcesOf(expr) {
    const ts = this.ts;
    const e = unwrap(ts, expr);
    if (this.a.givesNothing(e)) return [];
    const branches = this.valuesOf(e);
    if (branches.length > 1 || branches[0] !== e) {
      const out = [];
      for (const branch of branches) {
        const found = await this.sourcesOf(branch);
        if (found === null) return null;
        out.push(...found);
      }
      return out;
    }
    if (ts.isIdentifier(e)) {
      const d = await this.a.rawDeclOf(e);
      if (d && ts.isVariableDeclaration(d) && (await this.a.isRewritten(d.name, d))) return null;
    }
    const held = await this.holdersOf(e);
    return held.length > 0 && held.every((h) => ts.isObjectLiteralExpression(h)) ? held : null;
  }

  // The expressions `expr` takes its value from: the branches of `? :`, `||` and `??`, the right of `&&`, `=` and a
  // comma; else itself.
  valuesOf(expr) {
    const ts = this.ts;
    const K = ts.SyntaxKind;
    const e = unwrap(ts, expr);
    if (ts.isConditionalExpression(e)) return [...this.valuesOf(e.whenTrue), ...this.valuesOf(e.whenFalse)];
    if (ts.isBinaryExpression(e)) {
      const op = e.operatorToken.kind;
      if (op === K.BarBarToken || op === K.QuestionQuestionToken) return [...this.valuesOf(e.left), ...this.valuesOf(e.right)];
      if (op === K.AmpersandAmpersandToken || op === K.EqualsToken || op === K.CommaToken) return this.valuesOf(e.right);
    }
    return [e];
  }

  sitesNamed(name) {
    if (this.sites === null) {
      this.sites = new Map();
      // By path, so that which write is named does not depend on the order files are given in.
      const sources = this.a.sources.filter((src) => !src.isTest).sort((x, y) => (x.path < y.path ? -1 : 1));
      for (const src of sources) {
        for (const write of this.a.fileFacts(src.sf).memberWrites) {
          if (!this.sites.has(write.member)) this.sites.set(write.member, []);
          this.sites.get(write.member).push({ ...write, file: src.path });
        }
      }
    }
    return this.sites.get(name) || [];
  }

  // The writes of member `name` by the holder they are made on.
  written(name) {
    let found = this.byName.get(name);
    if (found === undefined) {
      found = this.resolve(this.sitesNamed(name));
      this.byName.set(name, found);
    }
    return found;
  }

  async resolve(sites) {
    // Every name an object is reached through, asked for together.
    const names = [];
    for (const { object } of sites) {
      for (let e = unwrap(this.ts, object); e; e = unwrap(this.ts, e.expression)) {
        const access = this.ts.isPropertyAccessExpression(e) || this.ts.isElementAccessExpression(e);
        const name = access ? this.a.calleeName(e) : this.ts.isIdentifier(e) ? e : null;
        if (name && this.ts.isIdentifier(name)) names.push(name);
        if (!access) break;
      }
    }
    await this.a.checker.prefetchSymbols(names);
    const byHolder = new Map();
    for (const w of sites) {
      for (const holder of await this.holdersOf(w.object)) {
        if (!byHolder.has(holder)) byHolder.set(holder, []);
        byHolder.get(holder).push(w);
      }
    }
    return byHolder;
  }

  // The holders an expression may stand for, followed through names, imports, members of literals, destructuring,
  // branches, `this` in an object literal's function and `arguments[n]`.
  async holdersOf(expr, depth = 0) {
    const ts = this.ts;
    const e = unwrap(ts, expr);
    if (ts.isObjectLiteralExpression(e)) return [e];
    if (depth > MAX_HOPS) return [];
    if (depth === 0 && this.holderCache.has(e)) return this.holderCache.get(e);
    const branches = this.valuesOf(e);
    let out = [];
    if (branches.length > 1 || branches[0] !== e) {
      const all = new Set();
      for (const branch of branches) for (const h of await this.holdersOf(branch, depth + 1)) all.add(h);
      out = [...all];
    } else if (e.kind === ts.SyntaxKind.ThisKeyword) {
      // At the top level of a CommonJS file `this` is its `exports`.
      out = this.a.thisContainer(e) ? this.literalOfThis(e) : await this.exportsOf(e.getSourceFile(), depth);
    } else if (ts.isCallExpression(e) || ts.isAwaitExpression(e)) {
      const module = await this.a.moduleOf(e, 0);
      if (module) out = await this.exportsOf((await module.declarationNodes())[0], depth);
      else if (ts.isAwaitExpression(e)) out = await this.holdersOf(e.expression, depth + 1);
    } else if (ts.isIdentifier(e)) {
      out = e.text === "exports" && this.a.isCommonJsName(e) ? await this.exportsOf(e.getSourceFile(), depth) : await this.holdersOfName(e, depth);
    } else if (ts.isPropertyAccessExpression(e) || ts.isElementAccessExpression(e)) {
      out = await this.holdersOfAccess(e, depth);
    }
    if (depth === 0) this.holderCache.set(e, out);
    return out;
  }

  // A CommonJS module's exports: its file, and what it assigns to `module.exports`. An ES module's cannot be written.
  async exportsOf(sf, depth) {
    if (!sf || !this.ts.isSourceFile(sf)) return [];
    const facts = this.a.fileFacts(sf);
    if (facts.exportsUses === 0) return [];
    const out = [sf];
    for (const value of facts.wholeExports) out.push(...(await this.holdersOf(value, depth + 1)));
    return out;
  }

  async holdersOfName(id, depth) {
    const ts = this.ts;
    const raw = await this.a.rawDeclOf(id);
    if (!raw) return [];
    if (!(ts.isImportClause(raw) || ts.isNamespaceImport(raw) || ts.isImportSpecifier(raw))) return this.holdersOfDecl(raw, depth);
    if (!ts.isImportSpecifier(raw)) {
      const statement = ts.isNamespaceImport(raw) ? raw.parent.parent : raw.parent;
      const module = await this.a.asModule(await this.a.checker.getSymbolAtLocation(statement.moduleSpecifier));
      const sf = module && (await module.declarationNodes())[0];
      if (sf && this.a.fileFacts(sf).exportsUses > 0) return this.exportsOf(sf, depth);
    }
    const [decl] = await this.a.declsOf(id);
    return decl && decl !== raw ? this.holdersOfDecl(decl, depth) : [];
  }

  async holdersOfDecl(d, depth) {
    const ts = this.ts;
    // What the holder of an unseen value is when `value` leads to none.
    const held = async (value) => {
      const found = value ? await this.holdersOf(value, depth + 1) : [];
      return found.length > 0 ? found : [d];
    };
    if (ts.isParameter(d)) return ts.isIdentifier(d.name) ? [d] : [];
    if (ts.isSourceFile(d)) return this.exportsOf(d, depth);
    if (ts.isFunctionDeclaration(d) || ts.isClassDeclaration(d)) return [d];
    if (ts.isExportAssignment(d)) return held(d.expression);
    if (ts.isPropertyAssignment(d)) return this.holdersOf(d.initializer, depth + 1);
    if (ts.isShorthandPropertyAssignment(d)) return this.holdersOf(d.name, depth + 1);
    if (ts.isBinaryExpression(d)) return this.holdersOf(d.right, depth + 1);
    if (ts.isVariableDeclaration(d)) return ts.isIdentifier(d.name) ? held(d.initializer) : [];
    if (ts.isBindingElement(d) && ts.isObjectBindingPattern(d.parent)) {
      if (d.dotDotDotToken) return [d];
      const holder = d.parent.parent;
      const key = d.propertyName || d.name;
      if (!ts.isIdentifier(d.name) || !(ts.isIdentifier(key) || ts.isStringLiteral(key))) return [];
      const found = ts.isVariableDeclaration(holder) && holder.initializer ? await this.membersOf(holder.initializer, key.text, depth) : [];
      return found.length > 0 ? found : [d];
    }
    return [];
  }

  async holdersOfAccess(e, depth) {
    const ts = this.ts;
    const base = unwrap(ts, e.expression);
    if (ts.isIdentifier(base) && base.text === "module" && this.a.calleeName(e)?.text === "exports" && this.a.isCommonJsName(base)) {
      return this.exportsOf(e.getSourceFile(), depth);
    }
    if (ts.isIdentifier(base) && base.text === "arguments" && ts.isElementAccessExpression(e)) {
      const at = unwrap(ts, e.argumentExpression);
      const param = ts.isNumericLiteral(at) ? this.a.thisContainer(e)?.parameters?.[Number(at.text)] : null;
      return param ? [param] : [];
    }
    const key = this.a.calleeName(e);
    if (!key) return [];
    const found = await this.membersOf(e.expression, key.text, depth);
    if (found.length > 0) return found;
    const [decl] = await this.a.declsOf(key);
    return decl ? this.holdersOfDecl(decl, depth + 1) : [];
  }

  // What member `key` of `base` holds, in an object literal or as a module's export.
  async membersOf(base, key, depth) {
    const ts = this.ts;
    const out = [];
    for (const holder of await this.holdersOf(base, depth + 1)) {
      if (!ts.isObjectLiteralExpression(holder)) continue;
      for (const p of holder.properties) {
        if (!p.name || !(ts.isIdentifier(p.name) || ts.isStringLiteral(p.name)) || p.name.text !== key) continue;
        if (ts.isPropertyAssignment(p)) out.push(...(await this.holdersOf(p.initializer, depth + 1)));
        else if (ts.isShorthandPropertyAssignment(p)) out.push(...(await this.holdersOf(p.name, depth + 1)));
      }
    }
    if (out.length > 0) return out;
    const module = await this.a.moduleOf(base, 0);
    const exported = module && (await this.a.listedExport(module, key));
    const target = exported && (await this.a.resolveAlias(exported));
    const decl = target && (await target.declarationNodes())[0];
    return decl ? this.holdersOfDecl(decl, depth + 1) : [];
  }

  // The literal whose function `this` is written in.
  literalOfThis(node) {
    const fn = this.a.thisContainer(node);
    const member = fn && this.ts.isPropertyAssignment(fn.parent) ? fn.parent : fn;
    return member && this.ts.isObjectLiteralExpression(member.parent) ? [member.parent] : [];
  }

  // The parameters of the program's functions that a call hands `holder` to, as the argument itself or by a name.
  handedTo(holder) {
    let found = this.handed.get(holder);
    if (found === undefined) {
      found = this.ts.isSourceFile(holder) ? this.modulesHanded().then((byFile) => byFile.get(holder) || []) : this.findHandedTo(holder);
      this.handed.set(holder, found);
    }
    return found;
  }

  async findHandedTo(holder) {
    const ts = this.ts;
    const K = ts.SyntaxKind;
    const out = [];
    const passed = [];
    let bound = holder; // the declaration whose name the object goes by
    if (ts.isObjectLiteralExpression(holder)) {
      let c = holder;
      while (
        ts.isParenthesizedExpression(c.parent) || ts.isAsExpression(c.parent) || ts.isSatisfiesExpression(c.parent) || ts.isNonNullExpression(c.parent) ||
        (ts.isConditionalExpression(c.parent) && c.parent.condition !== c) ||
        (ts.isBinaryExpression(c.parent) && [K.BarBarToken, K.QuestionQuestionToken, K.AmpersandAmpersandToken].includes(c.parent.operatorToken.kind))
      ) c = c.parent;
      bound = c.parent;
      if (ts.isCallExpression(bound) && bound.arguments.includes(c)) passed.push({ call: bound, index: bound.arguments.indexOf(c) });
      // A parameter's default is what the parameter holds.
      else if (ts.isParameter(bound)) out.push(bound);
    }
    let name = bound.name && ts.isIdentifier(bound.name) && !ts.isParameter(holder.parent) ? bound.name.text : null;
    if (ts.isExportAssignment(bound)) name = this.a.defaultKey(bound.getSourceFile().fileName);
    if (name !== null) {
      // A local is passed on only inside its function, and a module's binding only where the module is imported: the
      // names of minified code alias each other by the thousand, and every argument under one costs a question.
      const scope = this.a.enclosingFunction(bound);
      const files = scope ? null : await this.filesNaming(bound.getSourceFile());
      const names = [...(await this.namesOf(name))];
      if (ts.isObjectLiteralExpression(holder)) names.push("this");
      const near = names
        .flatMap((n) => this.argumentsNamed(n))
        .filter(({ call }) => {
          if (scope) return call.getSourceFile() === scope.getSourceFile() && call.pos >= scope.pos && call.end <= scope.end;
          return files === null || files.has(call.getSourceFile());
        });
      await this.a.checker.prefetchSymbols(near.map((x) => x.at).filter(Boolean));
      for (const x of near) if ((await this.holdersOf(x.value)).includes(holder)) passed.push(x);
    }
    for (const x of passed) out.push(...(await this.parametersOf(x)));
    return out;
  }

  // The files that can name what `sf` declares at its top level: itself and those that import it, through any number
  // of files; null for a script, whose names are every file's.
  async filesNaming(sf) {
    const ts = this.ts;
    const isModule =
      this.a.fileFacts(sf).exportsUses > 0 ||
      sf.statements.some((s) => ts.isImportDeclaration(s) || ts.isExportDeclaration(s) || ts.isExportAssignment(s) || s.modifiers?.some((m) => m.kind === ts.SyntaxKind.ExportKeyword));
    if (!isModule) return null;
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
        for (const src of this.a.sources) {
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

  // The parameters that calls hand each CommonJS module's exports to: the arguments under a name that some file binds
  // a load to, and the loads written as arguments.
  modulesHanded() {
    if (this.modules === null) {
      this.modules = (async () => {
        const ts = this.ts;
        const loaded = new Set();
        for (const src of this.a.sources) {
          if (src.isTest) continue;
          for (const { importClause } of src.sf.statements.filter((s) => ts.isImportDeclaration(s))) {
            if (importClause?.name) loaded.add(importClause.name.text);
            if (importClause?.namedBindings && ts.isNamespaceImport(importClause.namedBindings)) loaded.add(importClause.namedBindings.name.text);
          }
          for (const d of this.a.fileFacts(src.sf).loads) if (ts.isIdentifier(d.name) && this.isLoad(d.initializer)) loaded.add(d.name.text);
        }
        // `set(module.exports)` in the file itself hands its exports on too.
        const names = new Set([LOAD, "exports"]);
        for (const name of loaded) for (const n of await this.namesOf(name)) names.add(n);
        const near = [...names].flatMap((n) => this.argumentsNamed(n));
        await this.a.checker.prefetchSymbols(near.map((x) => x.at).filter(Boolean));
        const byFile = new Map();
        for (const x of near) {
          for (const h of await this.holdersOf(x.value)) {
            if (!ts.isSourceFile(h)) continue;
            if (!byFile.has(h)) byFile.set(h, []);
            byFile.get(h).push(...(await this.parametersOf(x)));
          }
        }
        return byFile;
      })();
    }
    return this.modules;
  }

  isLoad(expr) {
    const ts = this.ts;
    let e = unwrap(ts, expr);
    while (ts.isAwaitExpression(e)) e = unwrap(ts, e.expression);
    return ts.isCallExpression(e) && (e.expression.kind === ts.SyntaxKind.ImportKeyword || (ts.isIdentifier(e.expression) && e.expression.text === "require"));
  }

  // The names a value bound to `name` may be passed by: its renames, and the properties literals hold it under.
  namesOf(name) {
    let found = this.names.get(name);
    if (found === undefined) {
      found = (async () => {
        let names = new Set([name]);
        for (;;) {
          names = await this.a.aliasNames(names);
          const more = [...names].flatMap((n) => this.keysHolding(n)).filter((key) => !names.has(key));
          if (more.length === 0) return names;
          names = new Set([...names, ...more]);
        }
      })();
      this.names.set(name, found);
    }
    return found;
  }

  keysHolding(name) {
    if (this.keys === null) {
      const ts = this.ts;
      this.keys = new Map();
      for (const src of this.a.sources) {
        if (src.isTest) continue;
        for (const prop of this.a.fileFacts(src.sf).holds) {
          const held = this.a.calleeName(prop.initializer)?.text;
          const key = ts.isIdentifier(prop.name) || ts.isStringLiteral(prop.name) ? prop.name.text : null;
          if (held === undefined || key === null || key === held) continue;
          if (!this.keys.has(held)) this.keys.set(held, new Set());
          this.keys.get(held).add(key);
        }
      }
    }
    return [...(this.keys.get(name) || [])];
  }

  // The arguments of the program's calls that may pass what `name` holds: { call, index, value, at }.
  argumentsNamed(name) {
    if (this.args === null) {
      const ts = this.ts;
      this.args = new Map();
      for (const src of this.a.sources) {
        if (src.isTest) continue;
        for (const call of this.a.fileFacts(src.sf).calls) {
          call.arguments.forEach((arg, index) => {
            if (ts.isSpreadElement(arg)) return;
            for (const value of this.valuesOf(arg)) {
              const at = this.a.calleeName(value);
              const key = at ? at.text : value.kind === ts.SyntaxKind.ThisKeyword ? "this" : this.isLoad(value) ? LOAD : null;
              if (key === null) continue;
              if (!this.args.has(key)) this.args.set(key, []);
              this.args.get(key).push({ call, index, value, at });
            }
          });
        }
      }
    }
    return this.args.get(name) || [];
  }

  // The parameters an argument of a call arrives in.
  async parametersOf({ call, index }) {
    const ts = this.ts;
    const callee = this.a.calleeName(call.expression);
    if (!callee || call.arguments.slice(0, index).some((a) => ts.isSpreadElement(a))) return [];
    const out = [];
    for (const d of await this.a.declsOf(callee)) {
      // `exports.f = function (o) {}` and `export default (o) => {}` declare a function too.
      const value = ts.isBinaryExpression(d) ? d.right : ts.isExportAssignment(d) ? d.expression : null;
      const fn = value ? unwrap(ts, value) : this.a.functionOfDecl(d);
      const param = fn && ts.isFunctionLike(fn) ? fn.parameters[index] : null;
      if (param && !param.dotDotDotToken) out.push(param);
    }
    return out;
  }
}

module.exports = { MemberWrites };
