// The helper, which after its analysis also reports every node kind of TypeScript's and whether a source holds one.
// Reported as a failure of one file, without marking the file as failed, so a real failure of it is still reported.
"use strict";
const path = require("path");

const helper = path.join(__dirname, "..", "src", "stack_intel", "ts");
const { walkNodes } = require(path.join(helper, "common.cjs"));
const { RoutesAnalyzer } = require(path.join(helper, "routes.cjs"));

const analyze = RoutesAnalyzer.prototype.analyze;
RoutesAnalyzer.prototype.analyze = async function () {
  await analyze.call(this);
  const met = new Set();
  for (const { sf } of this.sources) walkNodes(this.ts, sf, (node) => void met.add(node.kind));
  const kinds = Object.entries(this.ts.SyntaxKind)
    .filter(([name, value]) => typeof value === "number" && !/^(First|Last|Count$)/.test(name))
    .map(([name, value]) => [name, value, met.has(value)]);
  this.failures.push({ file: this.sourcesByPath[0].path, step: "extract calls", message: `syntax kinds: ${JSON.stringify(kinds)}` });
};

require(path.join(helper, "helper.cjs"));
