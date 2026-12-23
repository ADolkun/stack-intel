// The helper, with every node of every file asked for its rename edges before the helper collects them: one outside
// the listed nodes that gives an edge is named. Reported as a failure of one file, so that the test sees it ran.
"use strict";
const path = require("path");

const helper = path.join(__dirname, "..", "src", "stack_intel", "ts");
const { walkNodesAsync } = require(path.join(helper, "common.cjs"));
const { RoutesAnalyzer } = require(path.join(helper, "routes.cjs"));

const collect = RoutesAnalyzer.prototype.collectRenameEdges;
RoutesAnalyzer.prototype.collectRenameEdges = async function () {
  const missed = new Set();
  for (const { sf } of this.sources) {
    const listed = new Set(this.fileFacts(sf).renameSites);
    await walkNodesAsync(this.ts, sf, async (node) => {
      if (listed.has(node)) return;
      const edges = [];
      await this.renameEdgesOf(node, sf, edges);
      if (edges.length > 0 || this.heldAs(node, sf).length > 0) missed.add(this.ts.SyntaxKind[node.kind]);
    });
  }
  this.failed(this.sourcesByPath[0], new Error(`rename edges from unlisted kinds: [${[...missed].sort().join(", ")}]`));
  return collect.call(this);
};

require(path.join(helper, "helper.cjs"));
