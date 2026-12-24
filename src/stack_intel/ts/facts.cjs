"use strict";
// `facts` mode: per-file parse with no Program. Each file is read, parsed and
// handed to the JSX and declaration extractors; a failure in one file becomes
// that file's status and never stops the batch.

const { ProtocolError, lineColumn, readSourceText, scriptKindFor, wellFormed } = require("./common.cjs");
const { parseStandalone } = require("./tsapi.cjs");
const { extractJsx } = require("./jsx_facts.cjs");
const { extractDecls } = require("./decl_facts.cjs");

const FACTS_SCHEMA = 1;
const DEFAULT_SNIPPET_MAX = 500;
const DEFAULT_SIGNATURE_MAX = 300;
const WINDOW = 32;

function positiveInt(request, key, fallback) {
  if (!(key in request)) return fallback;
  const value = request[key];
  if (!Number.isInteger(value) || value < 1) {
    throw new ProtocolError(`${key} must be a positive integer, got ${JSON.stringify(value)}`);
  }
  return value;
}

// Tags whose elements carry their string attributes and nearest same-tag ancestor.
function attributeTags(request) {
  const tags = "attribute_tags" in request ? request.attribute_tags : [];
  if (!Array.isArray(tags) || !tags.every((t) => typeof t === "string" && t !== "")) {
    throw new ProtocolError("attribute_tags must be an array of non-empty tag names");
  }
  return new Set(tags);
}

// One line: the compiler process reports a failure with its Go stack.
function errorText(err) {
  const text = err && typeof err.message === "string" ? `${err.name || "Error"}: ${err.message}` : String(err);
  return text.split("\n", 1)[0];
}

// `parse_failed` may be the compiler's death and not this file's fault (see
// factsForFiles).
async function factsForFile(ts, session, filePath, ctx) {
  const out = {
    path: filePath,
    status: "ok",
    error: null,
    syntax_errors: 0,
    first_syntax_error: null,
    elements: [],
    decls: [],
  };
  const { text, readError, decodeError } = readSourceText(filePath);
  if (text === undefined) {
    out.status = "read_failed";
    out.error = wellFormed(readError);
    return out;
  }
  // A compiler that cannot start fails the request, not this file: every
  // other file would fail the same way, each after trying to start its own.
  const api = await session.api();
  let parsed;
  try {
    // UTF-16 text can hold a lone surrogate, which the compiler's JSON requests
    // reject; replacing it keeps every offset.
    parsed = await parseStandalone(ts, api, filePath, wellFormed(text), scriptKindFor(ts, filePath));
    const diags = parsed.syntaxDiagnostics;
    out.syntax_errors = diags.length;
    if (diags.length > 0) {
      const [line, column] = lineColumn(parsed.sf, diags[0].pos || 0);
      out.first_syntax_error = { line, column, message: wellFormed(diags[0].text) };
    }
  } catch (err) {
    // The parser itself failed, so there is no tree to extract from; that is
    // not an extractor failure.
    out.status = "parse_failed";
    out.error = wellFormed(errorText(err));
    out.syntax_errors = 0;
    out.first_syntax_error = null;
    return out;
  }
  try {
    const fileCtx = { ...ctx, path: filePath };
    out.elements = extractJsx(ts, parsed.sf, fileCtx);
    out.decls = extractDecls(ts, parsed.sf, fileCtx);
    // The facts still come from the text with U+FFFD in place of the bad bytes.
    if (decodeError !== null) {
      out.status = "decode_failed";
      out.error = decodeError;
    }
  } catch (err) {
    out.status = "extract_failed";
    out.error = wellFormed(errorText(err));
    out.elements = [];
    out.decls = [];
  } finally {
    // The facts are complete; a release that fails (a neighbour in the window
    // took the compiler down) loses nothing.
    await parsed.dispose().catch(() => {});
  }
  return out;
}

// One compiler process at a time, started by the first file that needs it.
class Session {
  constructor(ts) {
    this.ts = ts;
    this.opening = null;
  }

  api() {
    if (this.opening === null) this.opening = this.ts.openApi({ cwd: process.cwd() });
    return this.opening;
  }

  // The next api() starts a fresh compiler.
  async close() {
    const opening = this.opening;
    this.opening = null;
    if (opening === null) return;
    try {
      await (await opening).close();
    } catch {
      // the process may already be gone, or never started
    }
  }
}

// A parser crash takes the compiler process down, and then every request in
// flight fails with it, not only the one for the file that caused it. So the
// first failure stops the window from sending more, the requests in flight
// settle, and each file that failed is parsed again, alone, on a compiler
// that has not failed: only a file that fails alone is `parse_failed`.
async function factsForFiles(ts, session, files, ctx) {
  const out = Array.from({ length: files.length });
  let next = 0;
  while (next < files.length) {
    const failed = [];
    const worker = async () => {
      while (failed.length === 0 && next < files.length) {
        const i = next;
        next += 1;
        out[i] = await factsForFile(ts, session, files[i], ctx);
        if (out[i].status === "parse_failed") failed.push(i);
      }
    };
    await Promise.all(Array.from({ length: Math.min(WINDOW, files.length - next) }, worker));
    if (failed.length > 0) await session.close();
    for (const i of failed) {
      out[i] = await factsForFile(ts, session, files[i], ctx);
      if (out[i].status === "parse_failed") await session.close();
    }
  }
  return out;
}

async function run(ts, request) {
  const files = request.files;
  if (!Array.isArray(files) || !files.every((f) => typeof f === "string" && f !== "")) {
    throw new ProtocolError("files must be an array of non-empty path strings");
  }
  const ctx = {
    snippetMax: positiveInt(request, "snippet_max", DEFAULT_SNIPPET_MAX),
    signatureMax: positiveInt(request, "signature_max", DEFAULT_SIGNATURE_MAX),
    attributeTags: attributeTags(request),
  };
  const session = new Session(ts);
  try {
    return {
      protocol: 1,
      mode: "facts",
      typescript_version: ts.version,
      facts_schema: FACTS_SCHEMA,
      files: await factsForFiles(ts, session, files, ctx),
    };
  } finally {
    await session.close();
  }
}

module.exports = { run, FACTS_SCHEMA };
