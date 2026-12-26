"use strict";
// The TypeScript 7 API, behind the small TypeScript-6-shaped surface the
// extractors use: `ts.isX` guards, `ts.forEachChild`, `ts.SyntaxKind`, and for
// `routes` mode a program, a checker and module resolution.
//
// TypeScript 7 is a native compiler; its JavaScript API is a client that talks
// to it over a pipe, and only the 7.1 line exports it at stable paths
// (`typescript/async`, `typescript/ast`, ...). The async client is the one that
// runs on Node and Bun alike, so every request to the compiler is a promise;
// reading a tree that has arrived stays synchronous.

const crypto = require("crypto");
const fs = require("fs");
const path = require("path");
const { createRequire } = require("module");
const { pathToFileURL } = require("url");
const progress = require("./progress.cjs");

const LONE_SURROGATE_RE = /[\uD800-\uDBFF](?![\uDC00-\uDFFF])|(?<![\uD800-\uDBFF])[\uDC00-\uDFFF]/g;

// Lone surrogates would reach Python as unencodable str values.
function wellFormed(s) {
  if (typeof s !== "string") return s;
  if (typeof s.toWellFormed === "function") return s.toWellFormed();
  return s.replace(LONE_SURROGATE_RE, "\uFFFD");
}

// Whether the compiler's server can be asked to resolve a specifier: it refuses an
// empty one, and a lone surrogate breaks the request. Both are taken to name no file.
const isResolvable = (specifier) => specifier !== "" && specifier === wellFormed(specifier);

class LoadError extends Error {}

// A function-like node, as TypeScript 6's `ts.isFunctionLike` defined it:
// declarations with or without a body, signatures and function types.
const FUNCTION_LIKE_KINDS = [
  "FunctionDeclaration",
  "MethodDeclaration",
  "Constructor",
  "GetAccessor",
  "SetAccessor",
  "FunctionExpression",
  "ArrowFunction",
  "MethodSignature",
  "CallSignature",
  "ConstructSignature",
  "IndexSignature",
  "FunctionType",
  "ConstructorType",
  "JSDocSignature",
];

function readPackage(dir) {
  const pkgPath = path.join(dir, "package.json");
  let pkg;
  try {
    pkg = JSON.parse(fs.readFileSync(pkgPath, "utf8"));
  } catch (err) {
    throw new LoadError(`${pkgPath}: could not read package.json (${err && err.message})`);
  }
  if (!pkg || pkg.name !== "typescript") {
    throw new LoadError(`${pkgPath}: package name is ${JSON.stringify(pkg && pkg.name)}, expected "typescript"`);
  }
  return { pkgPath, version: String(pkg.version || "") };
}

// Loads the API from the typescript package in `dir` and returns the `ts`
// facade. Rejects a package that has no stable API with a message naming the fix.
// With `withFS`, the facade's `serverFS` is the host filesystem API, or null
// when the package has none.
async function loadTypeScript(dir, { withFS = false } = {}) {
  const resolved = path.resolve(dir);
  const { pkgPath, version } = readPackage(resolved);
  const major = Number.parseInt(version, 10);
  if (!(major >= 7)) {
    throw new LoadError(
      `${pkgPath}: typescript ${version || "(no version)"} has no compiler API the helper can use; ` +
        "it needs typescript 7.1 or newer",
    );
  }
  const requireFrom = createRequire(pkgPath);
  const specifiers = ["typescript/async", "typescript/ast", "typescript/ast/is"];
  const modules = [];
  for (const specifier of specifiers) {
    let file;
    try {
      file = requireFrom.resolve(specifier);
    } catch (err) {
      const reason = String((err && err.message) || err).split("\n")[0];
      throw new LoadError(
        `${resolved}: typescript ${version} does not export ${specifier} (${reason}); it needs typescript 7.1 or newer`,
      );
    }
    try {
      modules.push(await import(pathToFileURL(file).href));
    } catch (err) {
      const reason = String((err && err.message) || err).split("\n")[0];
      throw new LoadError(`${resolved}: could not load ${specifier} (${reason})`);
    }
  }
  const [api, ast, is] = modules;
  if (typeof api.API !== "function") throw new LoadError(`${resolved}: typescript/async does not export API`);
  requireClientInternals(resolved, version, api.API);
  const facade = makeFacade(version, api, ast, is, withFS ? await loadServerFS(requireFrom) : null);
  facade.navigationProblem = navigationProblem(resolved, version, api);
  return facade;
}

// openApi reads the client's `process` and `connection`, which the package
// does not document. A package that lays its client out differently is
// refused here, by name, instead of hanging on a dead compiler later.
function requireClientInternals(resolved, version, API) {
  let client;
  try {
    client = new API({}).client;
  } catch {
    client = undefined;
  }
  const usable = client && typeof client.connect === "function" && "process" in client && "connection" in client;
  if (!usable) {
    throw new LoadError(
      `${resolved}: typescript ${version} has a typescript/async client without the connect(), process and ` +
        'connection the helper relies on; run "stack-intel setup" to install the version the helper is pinned to',
    );
  }
}

// `nav` mode asks the language service for references and resolves the node
// handles it answers with; neither call is part of what the other modes use.
// Null when the package has both, else what is missing, so that only
// navigation is refused on a package that lacks them.
function navigationProblem(resolved, version, api) {
  const has = (cls, method) => typeof cls === "function" && typeof cls.prototype[method] === "function";
  const missing = [
    has(api.LanguageService, "getReferencedSymbolsForNode") ? null : "LanguageService.getReferencedSymbolsForNode",
    has(api.NodeHandle, "resolve") ? null : "NodeHandle.resolve",
  ].filter(Boolean);
  if (missing.length === 0) return null;
  return `${resolved}: typescript ${version} has no ${missing.join(" and no ")}, which navigation relies on`;
}

const liveCompilers = new Set();
// How the compiler process of an API ended, once it has.
const exitStatus = new WeakMap();
// The client's code for a request it could not write.
const MESSAGE_WRITE_ERROR = -32099;
// vscode-jsonrpc's `ConnectionErrors.Closed`: a request made after the compiler's stdout ended.
const CONNECTION_CLOSED = 1;
// The errors that writes to a compiler's stdin failed with.
const stdinWriteErrors = new WeakSet();

// How often an open compiler is sent a `ping`, which it answers beside whatever else it is doing.
//
// Workaround for golang/go#81759. The compiler in TypeScript 7.1.2 is built with Go 1.27.5, and
// since 1.26 a garbage collection that starts while a thread enters a blocking read can miss that
// thread: it then waits for the read to return, with every other thread of the compiler stopped,
// until the runtime's monitor wakes, up to 60 s later. The compiler's read of its stdin is such a
// read, and returns when a message arrives. Without the pings none does: the helper is waiting for
// an answer. Not needed once the pinned TypeScript ships a compiler built with a Go that has the fix.
const PING_EVERY_MS = 100;

function ping(client) {
  const connection = client.connection;
  if (!connection) return;
  try {
    connection.sendRequest(progress.PING).catch(() => {});
  } catch {
    // disposed: the compiler has exited
  }
}

// A connected API whose requests fail when its compiler process dies.
//
// The client rejects nothing when the process exits: pending requests stay
// pending, so Bun waits forever and Node, left with nothing to do, exits 0
// without a response. Disposing the connection on exit rejects them. A write
// to the dead process raises EPIPE on its stdin, which nobody listens to
// either, and an unhandled stream error would end the helper before the exit
// event reports the death.
async function openApi(API, options) {
  const api = new API(options);
  const client = api.client;
  await client.connect();
  const child = client.process;
  liveCompilers.add(child);
  progress.watch(client.connection);
  const pings = setInterval(() => ping(client), PING_EVERY_MS);
  // Unreferenced: the timer never keeps the script alive.
  pings.unref();
  child.once("exit", (code, signal) => {
    clearInterval(pings);
    liveCompilers.delete(child);
    exitStatus.set(api, signal || `code ${code}`);
    if (client.connection) client.connection.dispose();
  });
  child.stdin.on("error", () => {});
  recordWriteErrors(child.stdin);
  return api;
}

// Keeps every error a write to `stdin` fails with, whether the stream hands
// it to the write's callback or throws it (see isCompilerWriteError).
function recordWriteErrors(stdin) {
  const write = stdin.write.bind(stdin);
  stdin.write = (chunk, encoding, callback) => {
    const done = typeof encoding === "function" ? encoding : callback;
    const recorded = (err) => {
      if (err) stdinWriteErrors.add(err);
      if (done) done(err);
    };
    try {
      return typeof encoding === "string" ? write(chunk, encoding, recorded) : write(chunk, recorded);
    } catch (err) {
      stdinWriteErrors.add(err);
      throw err;
    }
  };
}

// Why a request to `api` failed. After the compiler's death the client's own
// error only says that its connection was disposed, or, when the request was
// made before the exit was reported, that the write failed or that the
// connection had already seen the compiler's stdout end. Which one a request
// meets is timing: since TypeScript 7.1.2 the client runs its writes on
// microtasks, not setImmediate, and under Bun the closed connection can come first.
function requestFailure(api, err) {
  const status = exitStatus.get(api);
  if (status !== undefined) return new Error(`the compiler process exited (${status})`);
  if (err && (err.code === MESSAGE_WRITE_ERROR || isConnectionClosed(err))) {
    return new Error(`the compiler process is gone (${err.message})`);
  }
  return err;
}

function isConnectionClosed(err) {
  return err.code === CONNECTION_CLOSED && err.constructor && err.constructor.name === "ConnectionError";
}

// A request that cannot be written (the compiler has died, or was closed with
// a message still queued behind a slow write) fails twice: the client rejects
// the request, and its connection also rethrows the stream's error inside a
// promise that nobody holds. True for that second, stray error: the request
// has its rejection already, so it reports nothing new. The error is known
// by being the very one the write failed with, not by its code: an EPIPE
// from anywhere else is a failure nobody has reported yet.
function isCompilerWriteError(err) {
  return stdinWriteErrors.has(err);
}

// Closing an API only closes the compiler's stdin, which a compiler busy with
// a request does not notice until it is done; the helper's exit must not
// leave one behind.
function killCompilers() {
  for (const child of liveCompilers) child.kill("SIGKILL");
}

async function loadServerFS(requireFrom) {
  try {
    const fsApi = await import(pathToFileURL(requireFrom.resolve("typescript/fs")).href);
    return fsApi.serverFS || null;
  } catch {
    return null;
  }
}

// The body of a function, method or namespace, or undefined when it has none.
//
// The 7.1 beta's `body` accessor is wrong on a node that has a reparsed JSDoc
// type child (a JavaScript function under `@type {T}`): it answers that type
// node, or the `=>` token of an arrow, because the child mask the accessor
// indexes by leaves the type out. A body is the last child and ends where its
// owner ends, so a body that does not is looked up among the children instead.
function bodyOf(ts, node) {
  const body = node.body;
  if (!body) return undefined;
  if (body.end === node.end && (body.flags & ts.NodeFlags.Reparsed) === 0) return body;
  let found;
  node.forEachChild((child) => {
    if ((child.flags & ts.NodeFlags.Reparsed) === 0) found = child;
  });
  return found;
}

function makeFacade(version, api, ast, is, serverFS) {
  const { SyntaxKind } = ast;
  const functionLike = new Set(FUNCTION_LIKE_KINDS.map((name) => {
    if (SyntaxKind[name] === undefined) throw new LoadError(`typescript ${version}: SyntaxKind.${name} is missing`);
    return SyntaxKind[name];
  }));
  const facade = {
    version,
    openApi: (options) => openApi(api.API, options),
    serverFS,
    SyntaxKind,
    NodeFlags: ast.NodeFlags,
    ScriptKind: ast.ScriptKind,
    SymbolFlags: api.SymbolFlags,
    TypeFlags: api.TypeFlags,
    ...is,
    // TypeScript 6 names for guards TypeScript 7 spells differently.
    isParameter: is.isParameterDeclaration,
    isGetAccessor: is.isGetAccessorDeclaration,
    isSetAccessor: is.isSetAccessorDeclaration,
    isTypeAssertionExpression: is.isTypeAssertion,
    isFunctionLike: (node) => functionLike.has(node.kind),
    isClassLike: (node) => node.kind === SyntaxKind.ClassDeclaration || node.kind === SyntaxKind.ClassExpression,
    isStringLiteralLike: (node) =>
      node.kind === SyntaxKind.StringLiteral || node.kind === SyntaxKind.NoSubstitutionTemplateLiteral,
    forEachChild: (node, visit) => node.forEachChild(visit),
  };
  // A hole in an array pattern, an anonymous function's `name` and the parent of a source file are no node: every kind
  // test answers false for one, as TypeScript 6's did.
  for (const [name, guard] of Object.entries(facade)) {
    if (/^is[A-Z]/.test(name)) facade[name] = (node, ...rest) => Boolean(node) && guard(node, ...rest);
  }
  facade.bodyOf = (node) => bodyOf(facade, node);
  return facade;
}

const NO_INPUTS_FOUND = 18003; // include globs matched nothing
const EMPTY_FILES_LIST = 18002; // the `files: []` this module writes into the config

function hasNodeModulesSegment(fileName) {
  return fileName.split(/[\\/]/).includes("node_modules");
}

// A program over `files` in which an import resolves only to a file under
// `frontendRoot` (outside node_modules), through TypeScript's own resolution
// and the config's paths. Nothing else resolves, so results never depend on
// what is installed.
//
// The module resolver is a static table, not a callback: a callback that asks
// TypeScript to resolve (a nested API request) hangs the 7.1 beta
// intermittently. So each file's imports are resolved here, before the program
// that uses them is built, and files the table adds are scanned in turn until
// no new file appears.
const RELATIVE_NAME = /^(\.{1,2}($|[\\/])|[\\/]|[A-Za-z]:)/;
// A name that can only mean a directory, such as "./a/" or "..".
const DIRECTORY_NAME = /(^|[\\/])\.{0,2}$/;

function installedDirs(files) {
  const seen = new Set();
  const found = [];
  for (const file of files) {
    for (let dir = path.dirname(file.path); !seen.has(dir); dir = path.dirname(dir)) {
      seen.add(dir);
      const installed = path.join(dir, "node_modules");
      if (statKind(installed) === "directory") found.push(installed);
    }
  }
  return found;
}

// What a `/// <reference>` target may be written without.
const REFERENCE_ENDINGS = ["", ".ts", ".tsx", ".d.ts", ".js", ".jsx", "/index.d.ts", "/package.json"];
const SOURCE_ENDING = /\.[cm]?[tj]sx?$/;
const SOURCE_ENDINGS = [".ts", ".tsx", ".d.ts", ".js", ".jsx"];
const REFERENCE_LINE = /^[ \t]*\/\/\/[ \t]*<reference[ \t]+(?:path[ \t]*=[ \t]*["']([^"'\n]+)|types[ \t]*=[ \t]*["'](\.[^"'\n]*))["']/gm;

// Asks what the program looks up on its own, which is built without callbacks as each is a round trip: the files the
// `/// <reference>` lines of a file name, and the package.json that gives it its module format.
// The compiler reads a backslash in a referenced name as a slash, where `path` on macOS and Linux does not.
const referencedPath = (from, name) => path.resolve(from, name.replaceAll("\\", "/"));

function programLookups(callbacks) {
  const folders = new Set();
  const askPackage = (dir) => {
    if (folders.has(dir)) return;
    folders.add(dir);
    const manifest = path.join(dir, "package.json");
    if (callbacks.fileExists(manifest)) callbacks.readFile(manifest);
    else if (path.dirname(dir) !== dir) askPackage(path.dirname(dir));
  };
  return (fileName, references) => {
    const dir = path.dirname(fileName);
    askPackage(dir);
    for (const name of references) {
      const target = referencedPath(dir, name);
      if (hasNodeModulesSegment(target)) continue;
      for (const ending of REFERENCE_ENDINGS) callbacks.fileExists(target + ending);
    }
  };
}

class Compiler {
  constructor(ts, api, options, files) {
    this.ts = ts;
    this.api = api;
    this.options = options;
    this.files = files;
    this.canonical = (f) => this.api.getCanonicalFileName(path.resolve(f));
    this.resolver = null;
    this.rootPrefix = null;
    this.program = null;
    this.project = null;
    this.checker = null;
    // The API that resolves modules and records what it looks up, closed with this one.
    this.lookups = null;
    this.scopes = new Map();
    this.resolutions = new Map();
    this.recording = [];
    this.disagreed = false;
    this.snapshot = null;
    this.entries = null;
    // For each `/// <reference>` of the program, the files it may name that are there.
    this.referenced = [];
  }

  // A compiler over `files` with its program built. A failure closes the API:
  // nothing else would, and the caller never sees the compiler.
  // The compiler's own resolver answers. `lookups` is an API of its own with callbacks that record what it looks up:
  // it is asked the same questions alongside, since a callback is a round trip and waiting for them made every scan
  // slower. What it saw is what another run has to see again, where the two answers agree.
  static async open(ts, options, apiOptions, files, lookups) {
    const frontendRoot = apiOptions.cwd;
    const compiler = new Compiler(ts, await ts.openApi(apiOptions), options, files);
    compiler.lookups = lookups;
    try {
      // Unrestricted: resolves what the program leaves unresolved. Creating it is
      // also the first request, which the file-name methods need to have been made.
      compiler.resolver = await compiler.api.createModuleResolver(options);
      compiler.recorder = await lookups.api.createModuleResolver(options);
      compiler.rootPrefix = compiler.canonical(frontendRoot) + path.sep;
      await compiler.build();
      await compiler.askOwnLookups();
    } catch (err) {
      compiler.lookups = null; // the caller opened it, and closes it when this fails
      await compiler.close();
      throw err;
    }
    return compiler;
  }

  // The reference lines and the folders of every file of the program, the ones it was not given included.
  async askOwnLookups() {
    const names = await this.program.getSourceFileNames();
    for (const sf of await Promise.all(names.map((name) => this.program.getSourceFile(name)))) {
      const types = sf.typeReferenceDirectives.filter((reference) => RELATIVE_NAME.test(reference.fileName));
      this.lookups.ask(sf.fileName, [...sf.referencedFiles, ...types].map((reference) => reference.fileName));
      for (const { fileName } of sf.referencedFiles) {
        const target = referencedPath(path.dirname(sf.fileName), fileName);
        if (hasNodeModulesSegment(target)) continue;
        // A name with an extension is the only one the compiler tries, and a dot anywhere in it counts: ".r" has one.
        const names = path.basename(target).includes(".") ? [target] : SOURCE_ENDINGS.map((ending) => target + ending);
        const there = names.filter((file) => SOURCE_ENDING.test(file) && statKind(file) === "file");
        if (there.length > 0) this.referenced.push(there);
      }
    }
  }

  // A file a module or a reference leads to that the program does not hold was gone while the program read it, and
  // may be back by now: nothing else records that.
  async lacksAFile() {
    if (this.options.noResolve) return false;
    const held = new Set((await this.program.getSourceFileNames()).map((name) => this.canonical(name)));
    const holds = (file) => held.has(this.canonical(file));
    return (
      [...this.entries.values()].some((e) => e.imported && !holds(e.result.resolvedFileName) && this.loads(e.result.resolvedFileName)) ||
      this.referenced.some((there) => !there.some(holds) && there.some((file) => this.loads(file)))
    );
  }

  // Whether the program holds a file that something leads to: without `jsx` it leaves a .tsx or .jsx one out, and one
  // that may not be read, every time.
  loads(file) {
    if (/\.[jt]sx$/.test(file) && !this.options.jsx) return false;
    try {
      fs.accessSync(file, fs.constants.R_OK);
    } catch (err) {
      return err.code !== "EACCES";
    }
    return true;
  }

  isInternal(fileName) {
    return this.canonical(fileName).startsWith(this.rootPrefix) && !hasNodeModulesSegment(fileName);
  }

  // A `/// <reference>` or an ignored module can lead into an installed package that no listed file is under: that one
  // is hidden too, and the program built again.
  async build() {
    const hidden = new Set(installedDirs(this.files));
    for (;;) {
      await this.buildWithout([...hidden]);
      const more = installedUnder(await this.program.getSourceFileNames()).filter((dir) => !hidden.has(dir));
      if (more.length === 0) return;
      for (const dir of more) hidden.add(dir);
      await this.snapshot.dispose();
    }
  }

  async buildWithout(hidden) {
    const entries = new Map();
    const scanned = new Set();
    let snapshot = await this.api.createSnapshot({
      createPrograms: [await this.programParams(entries)],
      fileSystem: { kind: "layer", files: {}, removedPaths: hidden },
    });
    let program = snapshot.operation.createdPrograms[0];
    for (;;) {
      const fresh = [];
      for (const name of await program.getSourceFileNames()) {
        const key = this.canonical(name);
        if (scanned.has(key)) continue;
        scanned.add(key);
        fresh.push(name);
      }
      const sourceFiles = await Promise.all(fresh.map((name) => program.getSourceFile(name)));
      if (!(await this.addEntries(sourceFiles.filter(Boolean), entries))) break;
      // The same program with the larger table, not a new program: across an
      // update the client keeps the trees it has fetched, and fetching a tree
      // is the costliest request there is. A new program would send every
      // file a second time.
      const next = await snapshot.update({
        reconfigurePrograms: [{ id: program.id, ...(await this.programParams(entries)) }],
      });
      if (next !== snapshot) await snapshot.dispose();
      snapshot = next;
      program = snapshot.getProgram(program.id);
    }
    this.snapshot = snapshot;
    this.entries = entries;
    this.program = program;
    this.project = program.getProject();
    this.checker = new CheckerView(this.ts, this.project.checker);
  }

  async programParams(entries) {
    const moduleResolver = await this.api.createModuleResolver(this.options, {
      moduleResolutions: { fallback: "unresolved", entries: [...entries.values()] },
    });
    return { rootFiles: this.files.map((f) => f.path), compilerOptions: this.options, options: { moduleResolver } };
  }

  // Adds the resolutions of the files' imports; true when one is new. The
  // names are resolved together, but entries are added in file and import
  // order: the map's order is the order of the resolver table.
  async addEntries(sourceFiles, entries) {
    const wanted = new Map();
    // The compiler loads what an import names, not what only a `declare module` does.
    const imported = new Set();
    for (const sf of sourceFiles) {
      const dir = path.dirname(sf.fileName);
      for (const literal of [...sf.imports, ...sf.moduleAugmentations]) {
        if (!isResolvable(literal.text)) continue;
        const key = `${dir}\0${literal.text}`;
        if (sf.imports.includes(literal)) imported.add(key);
        if (!entries.has(key) && !wanted.has(key)) wanted.set(key, { moduleName: literal.text, containingDirectory: dir });
      }
    }
    const names = [...wanted];
    const resolutions = await Promise.all(
      names.map(([, name]) => this.resolveModule(name.moduleName, name.containingDirectory)),
    );
    let added = false;
    names.forEach(([key, name], i) => {
      const resolved = resolutions[i].resolvedModule;
      if (!resolved || !this.isInternal(resolved.resolvedFileName)) return;
      entries.set(key, { ...name, result: { resolvedFileName: resolved.resolvedFileName } });
      added = true;
    });
    for (const key of imported) {
      const entry = entries.get(key);
      if (entry) entry.imported = true;
    }
    return added;
  }

  // The nearest directory, `dir` or above, that has a package.json or a node_modules: what a directory under it with
  // neither looks up is the same from there on. Asking records that it has neither.
  scopeOf(dir) {
    let scope = this.scopes.get(dir);
    if (scope === undefined) {
      const manifest = this.lookups.fs.fileExists(path.join(dir, "package.json"));
      const modules = this.lookups.fs.directoryExists(path.join(dir, "node_modules"));
      const parent = path.dirname(dir);
      scope = manifest || modules || parent === dir ? dir : this.scopeOf(parent);
      this.scopes.set(dir, scope);
    }
    return scope;
  }

  // Each distinct question is resolved once, and every import that asks it gets that answer: asked for each importing
  // directory, the recorded lookups made a scan many times slower. A relative name asks about a path, any other name
  // is looked up from the importer's scope.
  resolveModule(name, dir) {
    const scope = this.scopeOf(dir);
    const relative = RELATIVE_NAME.test(name);
    // Names that mean the same path share an answer, except a folder-only one such as "..", which `rootDirs` answers
    // by how it is written.
    let asked = name;
    if (relative) asked = DIRECTORY_NAME.test(name) ? `${dir}\0${name}` : path.resolve(dir, name);
    const key = `${scope}\0${relative}\0${asked}`;
    let resolution = this.resolutions.get(key);
    if (!resolution) {
      const from = relative ? dir : scope;
      resolution = this.resolver.resolveModuleName(name, from);
      this.recording.push(this.record(resolution, this.recorder.resolveModuleName(name, from)));
      this.resolutions.set(key, resolution);
    }
    return resolution;
  }

  // Nothing awaits this until the end of the scan, so it must not reject: a recording that fails proves nothing.
  async record(answer, recorded) {
    try {
      const [used, seen] = await Promise.all([answer, recorded]);
      if (!sameFile(used.resolvedModule?.resolvedFileName, seen.resolvedModule?.resolvedFileName)) this.disagreed = true;
    } catch {
      this.disagreed = true;
    }
  }

  getSourceFile(fileName) {
    return this.program.getSourceFile(fileName);
  }

  getSyntacticDiagnostics(sf) {
    return this.program.getSyntacticDiagnostics(sf.fileName);
  }

  // The file `specifier` resolves to from `containingFile`, for a specifier the
  // checker did not resolve (`require()` in a .ts file). Null when none.
  async resolveFileName(specifier, containingFile) {
    if (!isResolvable(specifier)) return null;
    const { resolvedModule } = await this.resolveModule(specifier, path.dirname(containingFile));
    return resolvedModule ? resolvedModule.resolvedFileName : null;
  }

  // Every file the program holds, a listed one by the path the request gave it. The digest is of what is on disk, and
  // is given only where those bytes are the text the compiler holds: a file changed since it was read proves nothing.
  async programReads(readSource) {
    await Promise.all(this.recording);
    const listed = new Map(this.files.map((f) => [this.canonical(f.path), f.path]));
    const files = [];
    for (const name of await this.program.getSourceFileNames()) {
      const held = comparable((await this.program.getSourceFile(name)).text);
      let sha256 = null;
      try {
        const bytes = fs.readFileSync(name);
        if (comparable(decodeText(bytes)) === held || comparable(readSource(name).text) === held) sha256 = digest(bytes);
      } catch {
        // gone, or unreadable
      }
      files.push({ path: listed.get(this.canonical(name)) ?? path.resolve(name), sha256 });
    }
    if (this.disagreed || this.lookups.record.changed || (await this.lacksAFile())) {
      files.push({ path: this.rootPrefix, sha256: null });
    }
    return { files, probes: [] };
  }

  async close() {
    for (const api of [this.api, this.lookups?.api]) {
      try {
        await api?.close();
      } catch {
        // the server may already be gone
      }
    }
  }
}

// Compiler options for the hermetic program: the config's own, minus what
// would reach outside the request's files. Config problems are added to
// `failures`.
async function programOptions(ts, api, tsconfig, failures) {
  let options = {};
  const ownPaths = {};
  if (tsconfig) {
    const read = await api.readConfigFile(tsconfig);
    if (read.error) {
      failures.push({ file: tsconfig, step: "read tsconfig", message: `${tsconfig}: ${read.error.text}` });
    } else {
      // The request carries the file list, so the config's own globs are not
      // expanded: that would only cost a second directory walk.
      const config = read.config && typeof read.config === "object" ? read.config : {};
      const parsed = await api.parseJsonConfigFileContent({ ...config, include: [], files: [] }, { configFileName: tsconfig });
      for (const err of parsed.errors) {
        if (err.code === NO_INPUTS_FOUND || err.code === EMPTY_FILES_LIST) continue;
        failures.push({ file: tsconfig, step: "read tsconfig", message: `${tsconfig}: ${err.text}` });
      }
      options = parsed.options;
      // TypeScript 7 resolves no import through `baseUrl` alone; TypeScript 5 tried `<baseUrl>/<specifier>` for any
      // non-relative one before looking for a package.
      Object.assign(ownPaths, options.paths);
      if (options.baseUrl && !options.paths) {
        options = { ...options, paths: { "*": [`${String(options.baseUrl).replace(/\/+$/, "")}/*`] } };
      }
    }
  }
  const result = {
    ...options,
    noLib: true,
    lib: undefined,
    types: [],
    typeRoots: [],
    noEmit: true,
    skipLibCheck: true,
    allowJs: true,
    checkJs: false,
    incremental: false,
    composite: false,
    tsBuildInfoFile: undefined,
    declaration: false,
    plugins: undefined,
  };
  // The tsconfig's own `paths`, which the synthesized baseUrl mapping is not: only these name an alias, so only
  // these make a matching bare import not a package. Not enumerable, so it never reaches the compiler.
  Object.defineProperty(result, "ownPaths", { value: ownPaths });
  return result;
}

const FS_CALLBACKS = [
  "directoryExists",
  "fileExists",
  "getAccessibleEntries",
  "readFile",
  "realpath",
  "stat",
  "writeFile",
  "removeFile",
];

// The text of a file as the compiler decodes it when it reads the file itself:
// UTF-16 by its byte order mark, otherwise UTF-8, without the mark. UTF-16 may
// hold a lone surrogate, which no answer to Python can.
function decodeText(bytes) {
  if (bytes[0] === 0xff && bytes[1] === 0xfe) return wellFormed(bytes.subarray(2).toString("utf16le"));
  if (bytes[0] === 0xfe && bytes[1] === 0xff) {
    const body = Buffer.from(bytes.subarray(2, 2 + ((bytes.length - 2) & ~1)));
    return wellFormed(body.swap16().toString("utf16le"));
  }
  if (bytes[0] === 0xef && bytes[1] === 0xbb && bytes[2] === 0xbf) return bytes.subarray(3).toString("utf8");
  return bytes.toString("utf8");
}

function statKind(fileName) {
  try {
    const stat = fs.statSync(fileName);
    return stat.isFile() ? "file" : stat.isDirectory() ? "directory" : "other";
  } catch {
    return null;
  }
}

// Two names of one file differ in case or accent form where the filesystem takes either.
function sameFile(a, b) {
  if (a === b) return true;
  if (a === undefined || b === undefined) return false;
  const onDisk = (name) => {
    try {
      return fs.realpathSync.native(name);
    } catch {
      return name;
    }
  };
  return onDisk(a) === onDisk(b);
}

// The node_modules folders that hold any of `names`.
function installedUnder(names) {
  const found = new Set();
  for (const name of names) {
    const parts = name.split("/");
    const at = parts.indexOf("node_modules");
    if (at !== -1) found.add(parts.slice(0, at + 1).join("/"));
  }
  return [...found];
}

// Text the compiler holds against text decoded here: the two differ in how many marks stand for bytes that are not
// text, and in byte order marks.
function comparable(text) {
  return text.replace(/^\uFEFF+/, "").replace(/[\uD800-\uDFFF]/g, "\uFFFD").replace(/\uFFFD+/g, "\uFFFD");
}

function digest(bytes) {
  return crypto.createHash("sha256").update(bytes).digest("hex");
}

// Host callbacks that read files and answer questions about them here, recording
// each: a file read with the SHA-256 of the bytes the compiler got (null when
// it could not be read), a probe with its answer, a path with the one its links
// lead to. The rest is the compiler's.
function recordingFS(serverFS, record) {
  // The compiler may have gone on with the first answer to a lookup: a file generated during the scan answers
  // otherwise when asked again. The first answer is kept, and the difference marks the record: the reading used both.
  const keep = (map, key, value) => {
    if (!map.has(key)) map.set(key, value);
    else if (JSON.stringify(map.get(key)) !== JSON.stringify(value)) record.changed = true;
  };
  const callbacks = Object.fromEntries(FS_CALLBACKS.map((name) => [name, serverFS.useOS]));
  callbacks.readFile = (fileName) => {
    let bytes = null;
    try {
      bytes = fs.readFileSync(fileName);
    } catch {
      // not found, or unreadable: the compiler sees it as missing
    }
    keep(record.files, fileName, bytes && digest(bytes));
    return bytes ? decodeText(bytes) : undefined;
  };
  for (const [name, kind] of [["fileExists", "file"], ["directoryExists", "directory"]]) {
    callbacks[name] = (fileName) => {
      const exists = statKind(fileName) === kind;
      keep(record.probes, `${kind}\0${fileName}`, { path: fileName, kind, exists });
      return exists;
    };
  }
  callbacks.realpath = (fileName) => {
    let target = fileName;
    try {
      target = fs.realpathSync.native(fileName);
    } catch {
      // not there: the compiler keeps the name it asked about
    }
    keep(record.links, fileName, target);
    return target;
  };
  return callbacks;
}

// Host callbacks that give the compiler the text the helper and Python read
// from a file it would hold otherwise: it counts bytes that are not UTF-8 its
// own way, and its positions would not fit that text.
function decodingFS(serverFS, readSource) {
  const callbacks = Object.fromEntries(FS_CALLBACKS.map((name) => [name, serverFS.useOS]));
  callbacks.readFile = (fileName) => {
    const { text, rewritten } = readSource(fileName);
    return rewritten ? text : serverFS.useOS;
  };
  return callbacks;
}

// The options of a compiler that reads `files` among others. The callbacks only where it would hold one of those
// otherwise: they cost a round trip for every file the compiler reads.
function sourceOptions(ts, cwd, files, readSource) {
  const rewrite = ts.serverFS && files.some((file) => readSource(file).rewritten);
  return rewrite ? { cwd, fs: decodingFS(ts.serverFS, readSource) } : { cwd };
}

// The compiler and `configReads()`: what the config reader, the module resolution and the program looked up (the
// tsconfig, its `extends` chain and the package.json files with the digest of what was read, every existence probe
// and every link), so the caller can tell when another run would see other options or resolve another module. Asked
// once the last resolution is done. It gives null when the TypeScript package has no host filesystem API.
async function openCompiler(ts, req, failures, readSource) {
  // The config is read and modules are resolved by an API of their own: the options go into the one the compiler
  // owns, which builds the program. Neither reads a source through a callback.
  const record = { files: new Map(), probes: new Map(), links: new Map(), changed: false };
  const callbacks = recordingFS(ts.serverFS ?? {}, record);
  const reader = await ts.openApi(
    ts.serverFS ? { cwd: req.frontendRoot, fs: callbacks } : { cwd: req.frontendRoot },
  );
  let compiler;
  try {
    const options = await programOptions(ts, reader, req.tsconfig, failures);
    const source = sourceOptions(ts, req.frontendRoot, req.files.map((f) => f.path), readSource);
    const ask = programLookups(callbacks);
    // Before the program is built, so that a target generated while it is being built is recorded as absent.
    for (const { path: file } of req.files) {
      const text = readSource(file).text ?? ""; // unreadable: reported where the helper reads it
      ask(file, [...text.matchAll(REFERENCE_LINE)].map((match) => match[1] ?? match[2]));
    }
    compiler = await Compiler.open(ts, options, source, req.files, { api: reader, fs: callbacks, ask, record });
  } catch (err) {
    await reader.close().catch(() => {});
    throw err;
  }
  const configReads = () =>
    ts.serverFS
      ? {
          files: [...record.files].map(([file, sha256]) => ({ path: file, sha256 })),
          probes: [...record.probes.values()],
          links: [...record.links].map(([file, target]) => ({ path: file, target })),
        }
      : null;
  return { compiler, configReads };
}

// The config a `references` entry names: a file, or a directory's tsconfig.json.
function referencedConfig(from, ref) {
  const target = path.resolve(path.dirname(from), String(ref.path));
  return target.toLowerCase().endsWith(".json") ? target : path.join(target, "tsconfig.json");
}

// `configs` and every config they reference, however deep, each once and in
// the order found. A config that cannot be read is left in: opening it is what
// reports it.
async function withReferencedConfigs(api, configs) {
  const found = new Map();
  const queue = [...configs];
  while (queue.length > 0) {
    const file = queue.shift();
    const key = path.resolve(file);
    if (found.has(key)) continue;
    found.set(key, file);
    const read = await api.readConfigFile(file);
    const references = read.config && Array.isArray(read.config.references) ? read.config.references : [];
    for (const ref of references) {
      if (ref && typeof ref.path === "string") queue.push(referencedConfig(file, ref));
    }
  }
  return [...found.values()];
}

// The real projects of `configs`, with the libraries and packages their
// configs name: `{ api, projects: [{ project, config, names }] }`, a project
// with no files left out. Unlike the routes program this is not hermetic: a
// reference typed through the standard library or a package is found only in
// the program the config describes.
//
// Every referenced config is opened by name, because opening a solution file
// (`files: []` and `references`) alone yields one project with no files.
async function openProjects(ts, frontendRoot, configs, files, readSource) {
  const api = await ts.openApi(sourceOptions(ts, frontendRoot, files, readSource));
  try {
    const wanted = (await withReferencedConfigs(api, configs)).filter((file) => fs.existsSync(file));
    const snapshot = await api.createSnapshot({ openProjects: wanted });
    const configured = snapshot.getProjects().filter((project) => project.configFileName);
    const names = await Promise.all(configured.map((project) => project.program.getSourceFileNames()));
    const projects = configured
      .map((project, i) => ({ project, config: project.configFileName, names: names[i] }))
      .filter((entry) => entry.names.length > 0);
    return { api, projects, configs: wanted };
  } catch (err) {
    try {
      await api.close();
    } catch {
      // the compiler may already be gone
    }
    throw requestFailure(api, err);
  }
}

// A symbol as the extractors read it: `name`, `flags` and its declarations as
// nodes (the API hands out handles, resolved on first use).
class SymbolView {
  constructor(symbol) {
    this.symbol = symbol;
    this.name = symbol.name;
    this.flags = symbol.flags;
    this.resolved = null;
  }

  // The declarations need a request, so they are read with declarationNodes().
  // A synchronous read must fail: as a plain missing property it would be
  // undefined, and every `sym.declarations || []` would quietly see no
  // declarations at all.
  get declarations() {
    throw new Error(`SymbolView.declarations of ${this.name}: await declarationNodes() instead`);
  }

  // Of an overloaded function or method the implementation comes first: it is what runs, so it is what a reader
  // of "the declaration" means.
  async declarationNodes() {
    if (this.resolved === null) {
      const nodes = await Promise.all(this.symbol.declarations.map((handle) => handle.resolve()));
      const runs = nodes.find((node) => node?.body && node.kind === nodes[0]?.kind);
      this.resolved = runs && !nodes[0].body ? [runs, ...nodes.filter((node) => node !== runs)] : nodes;
    }
    return this.resolved;
  }
}

class CheckerView {
  constructor(ts, checker) {
    this.ts = ts;
    this.checker = checker;
    this.views = new WeakMap();
    this.atLocation = new Map(); // node -> SymbolView or undefined
    this.aliased = new WeakMap(); // an alias's SymbolView -> its target's
  }

  view(symbol) {
    if (!symbol) return undefined;
    let view = this.views.get(symbol);
    if (view === undefined) {
      view = new SymbolView(symbol);
      this.views.set(symbol, view);
    }
    return view;
  }

  // Resolves the symbols at `nodes` in one request, for getSymbolAtLocation to
  // answer from. Only a cache: a node left out is asked for on its own, and a
  // batch that fails caches nothing, so the failure surfaces at the node that
  // is read, as without the batch.
  async prefetchSymbols(nodes) {
    const missing = nodes.filter((node) => !this.atLocation.has(node));
    if (missing.length === 0) return;
    let symbols;
    try {
      symbols = await this.checker.getSymbolAtLocation(missing);
    } catch {
      return;
    }
    missing.forEach((node, i) => this.atLocation.set(node, this.view(symbols[i])));
  }

  async getSymbolAtLocation(node) {
    if (this.atLocation.has(node)) return this.atLocation.get(node);
    const view = this.view(await this.checker.getSymbolAtLocation(node));
    this.atLocation.set(node, view);
    return view;
  }

  async getShorthandAssignmentValueSymbol(node) {
    return this.view(await this.checker.getShorthandAssignmentValueSymbol(node));
  }

  async getPropertyOfType(type, name) {
    return this.view(await this.checker.getPropertyOfType(type, name));
  }

  // The target of an alias; the checker's unknown symbol has no declarations.
  async getAliasedSymbol(view) {
    let target = this.aliased.get(view);
    if (target === undefined) this.aliased.set(view, (target = this.view(await this.checker.getAliasedSymbol(view.symbol))));
    return target;
  }

  // One step along an alias. The compiler fails on a symbol with no declarations.
  async getImmediateAliasedSymbol(view) {
    return this.view(await this.checker.getImmediateAliasedSymbol(view.symbol));
  }

  async getExportsOfModule(view) {
    return (await this.checker.getExportsOfModule(view.symbol)).map((symbol) => this.view(symbol));
  }

  // `{ flags, getProperty(name) }` for the type at `node`.
  async getTypeAtLocation(node) {
    const type = await this.checker.getTypeAtLocation(node);
    return { flags: type.flags, getProperty: async (name) => this.view(await type.getProperty(name)) };
  }
}

// The transpiler cannot produce output for a declaration file (`a.d.ts`,
// `a.d.mts`, `a.d.json.ts`, even `a.d.d.ts`) and fails, but reports the same
// syntax errors under any other name, so one is given in place of the real one.
const DECLARATION_FILE_RE = /\.d(\.[^./\\]+)?\.([cm]?ts)$/i;

function transpileName(fileName) {
  const match = DECLARATION_FILE_RE.exec(fileName);
  return match ? `${path.dirname(fileName)}${path.sep}stack-intel-transpile.${match[2]}` : fileName;
}

// "... can only be used in TypeScript files" (8000-8999), which a JavaScript
// file with type annotations draws. TypeScript 6 raised these in a program's
// syntactic diagnostics, not as parse errors, and facts mode counts parse errors.
const JS_GRAMMAR_CODES = (code) => code >= 8000 && code < 9000;

// Parses `text` as `fileName` with no program. `syntaxDiagnostics` are the
// parser's own errors; a standalone source file does not carry them, so they
// come from a transpile of the same text, which reports only syntax errors.
// The two requests travel together.
async function parseStandalone(ts, api, fileName, text, scriptKind) {
  const [parsed, transpiled] = await Promise.allSettled([
    api.createSourceFile(fileName, text, { scriptKind }),
    api.transpileModule(text, { fileName: transpileName(fileName), reportDiagnostics: true }),
  ]);
  if (parsed.status === "rejected") throw requestFailure(api, parsed.reason);
  const retained = parsed.value;
  if (transpiled.status === "rejected") {
    // The transpile's failure is the one to report, also when the release fails after it (a dead compiler).
    await retained.dispose().catch(() => {});
    throw requestFailure(api, transpiled.reason);
  }
  const diagnostics = (transpiled.value.diagnostics || []).filter((d) => !JS_GRAMMAR_CODES(d.code));
  return { sf: retained.sourceFile, syntaxDiagnostics: diagnostics, dispose: () => retained.dispose() };
}

module.exports = {
  CheckerView,
  LoadError,
  loadTypeScript,
  isCompilerWriteError,
  isResolvable,
  killCompilers,
  openCompiler,
  openProjects,
  parseStandalone,
  recordingFS,
  requestFailure,
  wellFormed,
};
