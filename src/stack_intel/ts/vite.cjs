"use strict";
// `vite` mode: the directory a Vite config writes its build to. The config is parsed, never run, and read only
// along one path: `export default`, an optional `defineConfig(...)`, an object literal (or an arrow returning
// one), its `build` object, and the literal `outDir` there. Anything that could make another directory the
// real one, or that this reading cannot follow, gives `out_dir: null` and says why.

const path = require("path");
const { ProtocolError, scriptKindFor, wellFormed } = require("./common.cjs");
const { parseStandalone } = require("./tsapi.cjs");

const VITE_SCHEMA = 1;
const PATH_MODULES = new Set(["node:path", "path"]);
const URL_MODULES = new Set(["node:url", "url"]);
const WATCHED = new Set(["__dirname", "path", "resolve", "join", "fileURLToPath", "URL", "defineConfig"]);
const DECLARING = [
  "VariableDeclaration",
  "Parameter",
  "BindingElement",
  "FunctionDeclaration",
  "FunctionExpression",
  "ClassDeclaration",
  "ClassExpression",
  "EnumDeclaration",
  "ModuleDeclaration",
  "ImportEqualsDeclaration",
];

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

// What the file imports under the names the reading relies on, and a refusal for any other declaration of them.
function importsAndShadows(ts, sf) {
  const imports = new Map();
  const kinds = DECLARING.map((name) => ts.SyntaxKind[name]);
  walk(ts, sf, (node) => {
    if (ts.isIdentifier(node) && node.text === "mergeConfig") refuse("the config uses mergeConfig");
    if (ts.isImportDeclaration(node) && node.importClause && ts.isStringLiteral(node.moduleSpecifier)) {
      const from = node.moduleSpecifier.text;
      const clause = node.importClause;
      const add = (local, imported) => {
        if (WATCHED.has(local)) imports.set(local, { from, imported });
      };
      if (clause.name) add(clause.name.text, "default");
      const bindings = clause.namedBindings;
      if (bindings && ts.isNamespaceImport(bindings)) add(bindings.name.text, "*");
      else if (bindings) {
        for (const el of bindings.elements) add(el.name.text, el.propertyName ? el.propertyName.text : el.name.text);
      }
      return;
    }
    if (kinds.includes(node.kind) && node.name) {
      const names = [];
      boundNames(ts, node.name, names);
      const hit = names.find((n) => WATCHED.has(n));
      if (hit) refuse(`${hit} is declared in the config`);
    }
  });
  return imports;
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
    const ok = ts.isIdentifier(callee) && importedFrom(imports, callee.text, new Set(["vite"]), "defineConfig");
    if (!ok || expr.arguments.length !== 1) refuse("the default export is a call other than defineConfig(...)");
    expr = unwrapAll(ts, expr.arguments[0]);
  }
  if (ts.isArrowFunction(expr) || ts.isFunctionExpression(expr)) {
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

function isImportMetaUrl(ts, node) {
  const n = unwrapAll(ts, node);
  return (
    ts.isPropertyAccessExpression(n) &&
    n.name.text === "url" &&
    n.expression.kind === ts.SyntaxKind.MetaProperty &&
    n.expression.name.text === "meta"
  );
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

function readOutDir(ts, sf) {
  const imports = importsAndShadows(ts, sf);
  const top = properties(ts, exportedConfig(ts, sf, imports), "the config");
  if (top.has("root")) refuse("the config sets root");
  if (top.has("environments")) refuse("the config sets environments");
  if (!top.has("build")) return null;
  const build = properties(ts, objectValue(ts, top.get("build"), "build"), "build");
  if (!build.has("outDir")) return null;
  checkRollup(ts, build);
  const empties = build.has("emptyOutDir") && unwrapAll(ts, build.get("emptyOutDir")).kind === ts.SyntaxKind.TrueKeyword;
  if (!empties) refuse("build.emptyOutDir is not the literal true");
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
