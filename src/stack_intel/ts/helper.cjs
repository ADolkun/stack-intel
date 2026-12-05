"use strict";
// TypeScript helper entry point (protocol 1), on the TypeScript 7 API.
//
//   node helper.cjs < request.json      (or: bun helper.cjs < request.json)
//
// Reads one JSON request from stdin and writes one JSON document to stdout.
// A rejected request exits 2 with a one-line {"protocol_error": "..."}; per-file
// failures are reported in the response and never change the exit code.

const fs = require("fs");
const path = require("path");
const { ProtocolError, loadTypeScript } = require("./common.cjs");
const { isCompilerWriteError, killCompilers } = require("./tsapi.cjs");

const PROTOCOL = 1;
const MODES = { facts: "facts.cjs", routes: "routes.cjs" };

// Writes `text` and exits with `code` once the stream has taken it. Every path
// out of the helper ends here: a compiler process or a request still pending
// would otherwise keep the event loop, and so the helper, alive until the
// caller's timeout. The callback runs after the text has reached the pipe, so
// exiting there cuts nothing off. The compilers are killed and not only
// closed: one busy with a request would outlive the helper.
function finish(code, stream, text) {
  stream.write(text, () => {
    killCompilers();
    process.exit(code);
  });
}

function fail(err) {
  finish(1, process.stderr, `helper: request failed: ${(err && err.stack) || err}\n`);
}

function loadMode(mode) {
  const file = path.join(__dirname, MODES[mode]);
  if (!fs.existsSync(file)) {
    throw new ProtocolError(`mode ${JSON.stringify(mode)} is not available: ${file} not found`);
  }
  return require(file);
}

async function handle(raw) {
  let request;
  try {
    request = JSON.parse(raw);
  } catch (err) {
    throw new ProtocolError(`request is not valid JSON (${err.message})`);
  }
  if (request === null || typeof request !== "object" || Array.isArray(request)) {
    throw new ProtocolError("request must be a JSON object");
  }
  if (request.protocol !== PROTOCOL) {
    throw new ProtocolError(`unsupported protocol ${JSON.stringify(request.protocol)}, expected ${PROTOCOL}`);
  }
  if (!Object.prototype.hasOwnProperty.call(MODES, request.mode)) {
    throw new ProtocolError(`unknown mode ${JSON.stringify(request.mode)}, expected "facts" or "routes"`);
  }
  const ts = await loadTypeScript(request.typescript_dir, { withFS: request.mode === "routes" });
  return loadMode(request.mode).run(ts, request);
}

function main() {
  // An error no request code awaits (a stream error, a stray rejection) leaves like any other failure.
  process.on("uncaughtException", fail);
  process.on("unhandledRejection", (err) => {
    if (!isCompilerWriteError(err)) fail(err);
  });
  // `once` drops the listener, so sending the signal again ends the helper the way the sender asked.
  for (const signal of ["SIGINT", "SIGTERM", "SIGHUP"]) {
    process.once(signal, () => {
      killCompilers();
      process.kill(process.pid, signal);
    });
  }
  const chunks = [];
  process.stdin.on("data", (chunk) => chunks.push(chunk));
  process.stdin.on("error", (err) => {
    finish(1, process.stderr, `helper: could not read request from stdin: ${err.message}\n`);
  });
  process.stdin.on("end", async () => {
    let text;
    try {
      text = JSON.stringify(await handle(Buffer.concat(chunks).toString("utf8")));
    } catch (err) {
      if (err instanceof ProtocolError) finish(2, process.stdout, `${JSON.stringify({ protocol_error: err.message })}\n`);
      else fail(err);
      return;
    }
    finish(0, process.stdout, text);
  });
}

main();
