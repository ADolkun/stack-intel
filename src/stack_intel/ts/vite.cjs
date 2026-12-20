"use strict";
// `vite` mode: the directory a Vite config writes its build to. The config is parsed, never run, and read only
// along one path: `export default`, an optional `defineConfig(...)`, an object literal (or an arrow returning
// one), its `build` object, and the literal `outDir` there. Anything that could make another directory the
// real one, or that this reading cannot follow, gives `out_dir: null` and says why. A third-party plugin is
// trusted not to move `outDir`; an inline plugin object with a `config` hook is not.

const path = require("path");
const { ProtocolError, scriptKindFor, wellFormed } = require("./common.cjs");
const { parseStandalone } = require("./tsapi.cjs");

const VITE_SCHEMA = 1;
const PATH_MODULES = new Set(["node:path", "path"]);
const URL_MODULES = new Set(["node:url", "url"]);
const VITE_MODULES = new Set(["vite", "vitest/config"]);
// The names the reading relies on, with what each may be imported as; any other import of one refuses.
const ALLOWED_IMPORTS = {
  path: [PATH_MODULES, ["default", "*"]],
  resolve: [PATH_MODULES, ["resolve"]],
  join: [PATH_MODULES, ["join"]],
  dirname: [PATH_MODULES, ["dirname"]],
  fileURLToPath: [URL_MODULES, ["fileURLToPath"]],
  URL: [URL_MODULES, ["URL"]],
  defineConfig: [VITE_MODULES, ["defineConfig"]],
};
const WATCHED = new Set(["__dirname", ...Object.keys(ALLOWED_IMPORTS)]);
const PLUGIN_HOOKS = new Set(["config", "configResolved", "configEnvironment"]);

class Unreadable extends Error {}

function refuse(why) {
  throw new Unreadable(why);
}

function unwrapAll(ts, node) {
  let n = node;
  while (
    n &&
    (ts.isParenthesizedExpression(n) ||
      ts.isAsExpression(n) ||
      ts.isSatisfiesExpression(n) ||
      ts.isNonNullExpression(n) ||
      ts.isTypeAssertionExpression(n))
  ) {
    n = n.expression;
  }
  return n;
}

function walk(ts, node, visit) {
  visit(node);
  ts.forEachChild(node, (child) => {
    walk(ts, child, visit);
  });
}

function boundNames(ts, name, out) {
  if (ts.isIdentifier(name)) out.push(name.text);
  else if (ts.isObjectBindingPattern(name) || ts.isArrayBindingPattern(name)) {
    for (const element of name.elements) if (!ts.isOmittedExpression(element)) boundNames(ts, element.name, out);
  }
}

function allowedImport(local, from, imported) {
  const rule = ALLOWED_IMPORTS[local];
  return !!rule && rule[0].has(from) && rule[1].includes(imported);
}

// What the file imports under the names the reading relies on. A name imported from anywhere else, or as
// something else, refuses.
function importsOf(ts, sf) {
  const imports = new Map();
  for (const stmt of sf.statements) {
    if (!ts.isImportDeclaration(stmt) || !stmt.importClause || !ts.isStringLiteral(stmt.moduleSpecifier)) continue;
    const from = stmt.moduleSpecifier.text;
    const clause = stmt.importClause;
    const add = (local, imported, typeOnly) => {
      if (!WATCHED.has(local)) return;
      if (typeOnly || !allowedImport(local, from, imported)) refuse(`${local} is imported from somewhere this reading does not trust`);
      imports.set(local, { from, imported });
    };
    if (clause.name) add(clause.name.text, "default", clause.isTypeOnly);
    const bindings = clause.namedBindings;
    if (bindings && ts.isNamespaceImport(bindings)) add(bindings.name.text, "*", clause.isTypeOnly);
    else if (bindings) {
      for (const el of bindings.elements) {
        add(el.name.text, el.propertyName ? el.propertyName.text : el.name.text, clause.isTypeOnly || el.isTypeOnly);
      }
    }
  }
  return imports;
}

function noMergeConfig(ts, sf) {
  walk(ts, sf, (node) => {
    if (ts.isIdentifier(node) && node.text === "mergeConfig") refuse("the config uses mergeConfig");
  });
}

function isImportMetaUrl(ts, node) {
  const n = unwrapAll(ts, node);
  return (
    ts.isPropertyAccessExpression(n) &&
    n.name.text === "url" &&
    n.expression.kind === ts.SyntaxKind.MetaProperty &&
    n.expression.name.text === "meta"
  );
}

function pathMember(ts, imports, callee, member) {
  const c = unwrapAll(ts, callee);
  if (ts.isIdentifier(c)) return importedFrom(imports, c.text, PATH_MODULES, member) && c.text === member;
  if (ts.isPropertyAccessExpression(c) && ts.isIdentifier(c.expression) && c.name.text === member) {
    const entry = imports.get(c.expression.text);
    return !!entry && PATH_MODULES.has(entry.from) && ["default", "*"].includes(entry.imported);
  }
  return false;
}

// `const __dirname = dirname(fileURLToPath(import.meta.url))`, or `path.dirname(...)`: the config file's directory.
function isDirnameIdiom(ts, stmt, imports) {
  if (!ts.isVariableStatement(stmt) || stmt.declarationList.declarations.length !== 1) return false;
  if (!(stmt.declarationList.flags & ts.NodeFlags.Const)) return false;
  const decl = stmt.declarationList.declarations[0];
  const init = decl.initializer && unwrapAll(ts, decl.initializer);
  if (!ts.isIdentifier(decl.name) || decl.name.text !== "__dirname" || !init || !ts.isCallExpression(init)) return false;
  if (!pathMember(ts, imports, init.expression, "dirname") || init.arguments.length !== 1) return false;
  const inner = unwrapAll(ts, init.arguments[0]);
  return (
    ts.isCallExpression(inner) &&
    ts.isIdentifier(unwrapAll(ts, inner.expression)) &&
    importedFrom(imports, unwrapAll(ts, inner.expression).text, URL_MODULES, "fileURLToPath") &&
    inner.arguments.length === 1 &&
    isImportMetaUrl(ts, inner.arguments[0])
  );
}

// Top level: imports, types, the one `export default` and the `__dirname` idiom, so nothing else can change what
// the names mean or the process the config runs in.
function checkTopLevel(ts, sf, imports) {
  for (const stmt of sf.statements) {
    const ok =
      ts.isImportDeclaration(stmt) ||
      ts.isInterfaceDeclaration(stmt) ||
      ts.isTypeAliasDeclaration(stmt) ||
      (ts.isExportAssignment(stmt) && !stmt.isExportEquals) ||
      isDirnameIdiom(ts, stmt, imports);
    if (!ok) refuse("the config has a top-level statement this reading does not follow");
  }
}

function importedFrom(imports, local, modules, imported) {
  const entry = imports.get(local);
  return !!entry && modules.has(entry.from) && (imported === undefined || entry.imported === imported);
}

function exportedConfig(ts, sf, imports) {
  const defaults = sf.statements.filter((s) => ts.isExportAssignment(s) && !s.isExportEquals);
  if (defaults.length !== 1) refuse("the config has no single `export default`");
  let expr = unwrapAll(ts, defaults[0].expression);
  if (ts.isCallExpression(expr)) {
    const callee = unwrapAll(ts, expr.expression);
    const ok = ts.isIdentifier(callee) && importedFrom(imports, callee.text, VITE_MODULES, "defineConfig");
    if (!ok || expr.arguments.length !== 1) refuse("the default export is a call other than defineConfig(...)");
    expr = unwrapAll(ts, expr.arguments[0]);
  }
  if (ts.isArrowFunction(expr) || ts.isFunctionExpression(expr)) {
    const names = [];
    for (const param of expr.parameters) boundNames(ts, param.name, names);
    if (ts.isFunctionExpression(expr) && expr.name) names.push(expr.name.text);
    const hit = names.find((name) => WATCHED.has(name));
    if (hit) refuse(`${hit} is a parameter or the name of the config function`);
    let body = expr.body;
    if (ts.isBlock(body)) {
      const only = body.statements.length === 1 ? body.statements[0] : undefined;
      if (!only || !ts.isReturnStatement(only) || !only.expression) refuse("the config function is not a single return");
      body = only.expression;
    }
    expr = unwrapAll(ts, body);
  }
  if (!ts.isObjectLiteralExpression(expr)) refuse("the default export is not an object literal");
  return expr;
}

// The properties of an object literal by name; a spread, shorthand, method, computed or quoted key refuses.
function properties(ts, object, where) {
  const out = new Map();
  for (const prop of object.properties) {
    if (!ts.isPropertyAssignment(prop) || !ts.isIdentifier(prop.name)) refuse(`${where} has a key this reading cannot follow`);
    if (out.has(prop.name.text)) refuse(`${where} sets ${prop.name.text} twice`);
    out.set(prop.name.text, prop.initializer);
  }
  return out;
}

function objectValue(ts, node, where) {
  const value = unwrapAll(ts, node);
  if (!ts.isObjectLiteralExpression(value)) refuse(`${where} is not an object literal`);
  return value;
}

function checkRollup(ts, build) {
  for (const key of ["rollupOptions", "rolldownOptions"]) {
    if (!build.has(key)) continue;
    const options = properties(ts, objectValue(ts, build.get(key), `build.${key}`), `build.${key}`);
    if (options.has("output")) {
      const output = properties(ts, objectValue(ts, options.get("output"), `build.${key}.output`), `build.${key}.output`);
      if (output.has("dir") || output.has("file")) refuse(`build.${key}.output sets where it writes`);
    }
  }
}

function literalText(ts, node) {
  const n = unwrapAll(ts, node);
  return n && (ts.isStringLiteral(n) || ts.isNoSubstitutionTemplateLiteral(n)) ? n.text : undefined;
}

function plain(text) {
  if (text === "" || text.startsWith("/") || /[\\:]/.test(text)) refuse("a path that is empty, absolute or not plain");
  return text;
}

function urlText(ts, node) {
  const n = unwrapAll(ts, node);
  if (!ts.isNewExpression(n) || !ts.isIdentifier(n.expression) || n.expression.text !== "URL") return undefined;
  const args = n.arguments || [];
  const text = args.length === 2 ? literalText(ts, args[0]) : undefined;
  if (text === undefined || !isImportMetaUrl(ts, args[1])) return undefined;
  if (/[?#%]/.test(text)) refuse("a URL with ?, # or %");
  return plain(text);
}

function pathCallee(ts, imports, callee) {
  const c = unwrapAll(ts, callee);
  if (ts.isIdentifier(c)) {
    for (const name of ["resolve", "join"]) if (importedFrom(imports, c.text, PATH_MODULES, name)) return name;
    return undefined;
  }
  if (ts.isPropertyAccessExpression(c) && ts.isIdentifier(c.expression) && ["resolve", "join"].includes(c.name.text)) {
    const entry = imports.get(c.expression.text);
    if (entry && PATH_MODULES.has(entry.from) && ["default", "*"].includes(entry.imported)) return c.name.text;
  }
  return undefined;
}

function outDirOf(ts, node, imports) {
  const n = unwrapAll(ts, node);
  const text = literalText(ts, n);
  if (text !== undefined) return plain(text);
  if (ts.isCallExpression(n)) {
    const callee = unwrapAll(ts, n.expression);
    if (ts.isIdentifier(callee) && importedFrom(imports, callee.text, URL_MODULES, "fileURLToPath")) {
      const url = n.arguments.length === 1 ? urlText(ts, n.arguments[0]) : undefined;
      if (url !== undefined) return url;
    } else if (pathCallee(ts, imports, callee)) {
      const [anchor, ...rest] = n.arguments;
      const first = anchor && unwrapAll(ts, anchor);
      const segments = rest.map((arg) => literalText(ts, arg));
      if (first && ts.isIdentifier(first) && first.text === "__dirname" && segments.length && segments.every((s) => s !== undefined)) {
        return segments.map(plain).join("/");
      }
    }
  } else if (ts.isPropertyAccessExpression(n) && n.name.text === "pathname") {
    const url = urlText(ts, n.expression);
    if (url !== undefined) return url;
  }
  return refuse("outDir is not a form this reading follows");
}

function checkPlugins(ts, plugins) {
  walk(ts, plugins, (node) => {
    if (!ts.isObjectLiteralExpression(node)) return;
    for (const prop of node.properties) {
      const name = prop.name;
      if (name && ts.isComputedPropertyName(name)) refuse("an inline plugin has a computed key");
      const text = name && (ts.isIdentifier(name) || ts.isStringLiteral(name)) ? name.text : undefined;
      if (text !== undefined && PLUGIN_HOOKS.has(text)) refuse(`an inline plugin has a ${text} hook`);
    }
  });
}

function readOutDir(ts, sf) {
  noMergeConfig(ts, sf);
  const imports = importsOf(ts, sf);
  checkTopLevel(ts, sf, imports);
  const top = properties(ts, exportedConfig(ts, sf, imports), "the config");
  if (top.has("root")) refuse("the config sets root");
  if (top.has("environments")) refuse("the config sets environments");
  if (top.has("plugins")) checkPlugins(ts, top.get("plugins"));
  if (!top.has("build")) return null;
  const build = properties(ts, objectValue(ts, top.get("build"), "build"), "build");
  if (!build.has("outDir")) return null;
  checkRollup(ts, build);
  const isTrue = (key) => build.has(key) && unwrapAll(ts, build.get(key)).kind === ts.SyntaxKind.TrueKeyword;
  if (!isTrue("emptyOutDir")) refuse("build.emptyOutDir is not the literal true");
  if (build.has("write") && !isTrue("write")) refuse("build.write is not the literal true");
  const relative = path.posix.normalize(outDirOf(ts, build.get("outDir"), imports));
  return relative.replace(/\/+$/, "") || ".";
}

async function run(ts, request) {
  const { name, text } = request;
  if (typeof name !== "string" || name === "" || typeof text !== "string") {
    throw new ProtocolError("name and text must be strings, name non-empty");
  }
  const response = { protocol: 1, mode: "vite", vite_schema: VITE_SCHEMA, out_dir: null, reason: "" };
  const api = await ts.openApi({ cwd: process.cwd() });
  try {
    const parsed = await parseStandalone(ts, api, name, wellFormed(text), scriptKindFor(ts, name));
    try {
      if (parsed.syntaxDiagnostics.length > 0) refuse("the config has syntax errors");
      response.out_dir = readOutDir(ts, parsed.sf);
      if (response.out_dir === null) response.reason = "the config sets no outDir";
    } catch (err) {
      if (!(err instanceof Unreadable)) throw err;
      response.reason = err.message;
    } finally {
      await parsed.dispose().catch(() => {});
    }
  } finally {
    await api.close().catch(() => {});
  }
  return response;
}

module.exports = { run, VITE_SCHEMA };
