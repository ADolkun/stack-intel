"use strict";
// What the helper is doing, for the caller to quote when it stops a helper that has not answered.
//
// A request with `progress: true` gets one line on stderr, `progress {...}`, when the step changes
// and then twice a second:
//
//   at         now
//   doing      the step, and `since` when it began
//   asked      the compiler request that has waited longest for its answer, and `asked_at` when
//              it was sent; null when the compiler owes none
//   pinged_at  when the oldest ping the compiler has not answered was sent, or null
//   ponged_at  when the compiler last answered a ping, or null
//
// Times are milliseconds since the epoch. The line is written at once, not queued: a helper whose
// event loop then stops turning has still said where it was.

const fs = require("fs");

const EVERY_MS = 500;
const PING = "ping";

const state = { on: false, doing: "loading TypeScript", since: Date.now(), pongedAt: null };
const asked = new Set();
const pinged = new Set();

function oldest(entries) {
  for (const entry of entries) return entry;
  return null;
}

function report() {
  const request = oldest(asked);
  const ping = oldest(pinged);
  const line = {
    at: Date.now(),
    doing: state.doing,
    since: state.since,
    asked: request && request.name,
    asked_at: request && request.at,
    pinged_at: ping && ping.at,
    ponged_at: state.pongedAt,
  };
  try {
    fs.writeSync(2, `progress ${JSON.stringify(line)}\n`);
  } catch {
    // stderr is closed, or a pipe nobody empties: the caller goes without this line
  }
}

function start() {
  state.on = true;
  report();
  setInterval(report, EVERY_MS).unref();
}

// The text up to the first colon names the step; what follows counts within it
// (`reading the files: 3 of 40 files done`), and is reported with the next line.
function doing(text) {
  const step = (words) => words.split(":", 1)[0];
  const changed = step(text) !== step(state.doing);
  state.doing = text;
  if (!changed) return;
  state.since = Date.now();
  if (state.on) report();
}

function nameOf(type, params) {
  const method = typeof type === "string" ? type : type.method;
  const batch = params && Array.isArray(params.requests) ? params.requests : [];
  return batch.length === 0 ? method : `${method} (${batch.length}, the first ${batch[0].method})`;
}

// Records every request sent over `connection` until its answer arrives.
function watch(connection) {
  if (!state.on) return;
  const send = connection.sendRequest.bind(connection);
  connection.sendRequest = (type, ...rest) => {
    const answer = send(type, ...rest);
    const entry = { name: nameOf(type, rest[0]), at: Date.now() };
    const waiting = entry.name === PING ? pinged : asked;
    waiting.add(entry);
    answer.then(
      () => {
        waiting.delete(entry);
        if (waiting === pinged) state.pongedAt = Date.now();
      },
      () => waiting.delete(entry),
    );
    return answer;
  };
}

module.exports = { PING, doing, start, watch };
