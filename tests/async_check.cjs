"use strict";
// Finds promises the helper's code would lose: after the move to the async
// compiler API a missed `await` no longer throws, it hands a promise (always
// truthy) to code that expects a value.
//
//   node async_check.cjs <helper dir> <typescript dir> <file>...
//
// The files are read as one unit and matched by name: a call makes a promise
// when it is a request to the compiler, or calls a function that is declared
// `async` or returns such a call. Prints the findings as a JSON array of
// {file, line, what, source}.

const fs = require("fs");
const path = require("path");

const [helperDir, tsDir, ...files] = process.argv.slice(2);
const { loadTypeScript, scriptKindFor } = require(path.join(helperDir, "common.cjs"));
const { parseStandalone } = require(path.join(helperDir, "tsapi.cjs"));

// These call their callback synchronously, so a promise it returns is taken as a value.
const SYNC_CONSUMERS = new Set([
  "map",
  "forEach",
  "filter",
  "some",
  "every",
  "reduce",
  "find",
  "findIndex",
  "flatMap",
  "sort",
  "from",
  "walkNodes",
  "forEachChild",
]);

// The names the helper holds the compiler's client objects under. A method
// called on one is a request, whatever its name, except the few that answer
// from what the client already has.
const CLIENT_RECEIVERS = new Set(["program", "api", "resolver", "snapshot", "project", "checker", "handle"]);
const LOCAL_CLIENT_METHODS = new Set(["getCanonicalFileName", "getProgram", "getProject"]);
// Built-ins whose methods share a name with a function of the helper (`JSON.parse`).
const BUILTINS = new Set(["JSON", "Math", "Object", "Array", "Number", "String", "Buffer", "path", "fs"]);

function analyze(ts, sources) {
  const isFunction = (n) =>
    ts.isArrowFunction(n) || ts.isFunctionExpression(n) || ts.isFunctionDeclaration(n) || ts.isMethodDeclaration(n);
  const isAsync = (fn) => (fn.modifiers || []).some((m) => m.kind === ts.SyntaxKind.AsyncKeyword);
  const walk = (node, visit) => {
    if (visit(node) === false) return;
    ts.forEachChild(node, (child) => walk(child, visit));
  };
  // The name a function is called by: its own, or the variable, property or class field it is the value of.
  const nameOf = (fn) => {
    if (fn.name && ts.isIdentifier(fn.name)) return fn.name.text;
    const parent = fn.parent;
    const named =
      parent && (ts.isVariableDeclaration(parent) || ts.isPropertyAssignment(parent) || ts.isPropertyDeclaration(parent));
    return named && parent.initializer === fn && ts.isIdentifier(parent.name) ? parent.name.text : null;
  };
  // The last name of `a`, `a.b` or `this.a.b`.
  const lastName = (expr) => {
    if (ts.isIdentifier(expr)) return expr.text;
    return ts.isPropertyAccessExpression(expr) ? expr.name.text : null;
  };
  const calleeName = (call) => lastName(call.expression);
  const receiverName = (call) =>
    ts.isPropertyAccessExpression(call.expression) ? lastName(call.expression.expression) : null;

  const functions = [];
  for (const { sf } of sources) {
    walk(sf, (n) => {
      if (isFunction(n)) functions.push(n);
    });
  }
  const asyncNames = new Set();
  for (const fn of functions) if (isAsync(fn) && nameOf(fn)) asyncNames.add(nameOf(fn));
  const isAsyncCall = (n) => {
    if (!ts.isCallExpression(n)) return false;
    const name = calleeName(n);
    const receiver = receiverName(n);
    if (CLIENT_RECEIVERS.has(receiver)) return !LOCAL_CLIENT_METHODS.has(name);
    if (BUILTINS.has(receiver)) return false;
    // A node's own getSourceFile() takes no argument and reads the tree; the program's takes a file name.
    if (name === "getSourceFile" && n.arguments.length === 0) return false;
    return asyncNames.has(name);
  };
  // `f`, `this.f` or `this.f.bind(this)` where f is async: a callback handed over by reference.
  const isAsyncReference = (expr) => {
    if (ts.isCallExpression(expr)) {
      return calleeName(expr) === "bind" && asyncNames.has(receiverName(expr));
    }
    return asyncNames.has(lastName(expr));
  };
  const returnsAsyncCall = (fn) => {
    const body = ts.bodyOf(fn);
    if (!body) return false;
    if (!ts.isBlock(body)) return isAsyncCall(body);
    let found = false;
    walk(body, (n) => {
      if (n !== body && isFunction(n)) return false;
      if (ts.isReturnStatement(n) && n.expression && isAsyncCall(n.expression)) found = true;
      return true;
    });
    return found;
  };
  for (let grew = true; grew; ) {
    grew = false;
    for (const fn of functions) {
      const name = nameOf(fn);
      if (name && !asyncNames.has(name) && returnsAsyncCall(fn)) {
        asyncNames.add(name);
        grew = true;
      }
    }
  }

  // Through parentheses and the branches of `a ? b : c`, to where the value goes.
  const destination = (node) => {
    let child = node;
    let parent = node.parent;
    while (parent && (ts.isParenthesizedExpression(parent) || (ts.isConditionalExpression(parent) && parent.condition !== child))) {
      child = parent;
      parent = parent.parent;
    }
    return { child, parent };
  };
  const isPromiseCombinator = (call) =>
    ts.isCallExpression(call) &&
    ts.isPropertyAccessExpression(call.expression) &&
    ts.isIdentifier(call.expression.expression) &&
    call.expression.expression.text === "Promise";
  const givenToPromise = (node) => {
    const { child, parent } = destination(node);
    return Boolean(parent) && isPromiseCombinator(parent) && parent.arguments.includes(child);
  };
  const makesPromise = (fn) => {
    if (isAsync(fn)) return true;
    const body = ts.bodyOf(fn);
    return !ts.isBlock(body) ? isAsyncCall(body) : returnsAsyncCall(fn);
  };
  const kept = (call) => {
    const { child, parent } = destination(call);
    if (!parent) return false;
    if (ts.isAwaitExpression(parent) || ts.isReturnStatement(parent)) return true;
    if (ts.isArrowFunction(parent) && ts.bodyOf(parent) === child) return true;
    if (ts.isArrayLiteralExpression(parent) && givenToPromise(parent)) return true;
    return ts.isPropertyAccessExpression(parent) && ["then", "catch", "finally"].includes(parent.name.text);
  };

  const findings = [];
  for (const { file, sf } of sources) {
    const report = (node, what) => {
      const line = sf.text.slice(0, node.getStart(sf)).split("\n").length;
      const source = node.getText(sf).split("\n")[0].slice(0, 100);
      findings.push({ file: path.basename(file), line, what, source });
    };
    walk(sf, (n) => {
      if (!ts.isCallExpression(n)) return true;
      if (SYNC_CONSUMERS.has(calleeName(n)) && !givenToPromise(n)) {
        for (const arg of n.arguments) {
          const inline = ts.isArrowFunction(arg) || ts.isFunctionExpression(arg);
          if (inline ? makesPromise(arg) : isAsyncReference(arg)) {
            report(n, `the callback given to ${calleeName(n)} returns a promise that nothing awaits`);
          }
        }
      }
      if (isAsyncCall(n) && !kept(n)) report(n, "the promise of this call is neither awaited nor returned");
      return true;
    });
  }
  return findings;
}

async function main() {
  const ts = await loadTypeScript(tsDir);
  const api = await ts.openApi({ cwd: process.cwd() });
  const sources = [];
  for (const file of files) {
    const text = fs.readFileSync(file, "utf8");
    sources.push({ file, sf: (await parseStandalone(ts, api, file, text, scriptKindFor(ts, file))).sf });
  }
  const findings = analyze(ts, sources);
  await api.close();
  return findings;
}

main().then(
  (findings) => process.stdout.write(JSON.stringify(findings), () => process.exit(0)),
  (err) => process.stderr.write(`${(err && err.stack) || err}\n`, () => process.exit(1)),
);
