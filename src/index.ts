#!/usr/bin/env node
import "./stdout-guard.js";   // console.log / info / debug to stderr: stdout carries only the protocol (#56)
import "./env-load.js";
import "./net-defaults.js";   // 2 s per address on a dual-stack connect (src/net-defaults.ts)   // .env into the environment before any module reads it (src/env-load.ts)

import { McpServer } from "@modelcontextprotocol/sdk/server/mcp.js";
import { StdioServerTransport } from "@modelcontextprotocol/sdk/server/stdio.js";
import { resolveTiers } from "./config.js";
import { verifyProblems } from "./verify/config.js";
import { evidenceMapEnabled } from "./evidencemap.js";
import { evmapModels } from "./rank.js";
import { abandonAll } from "./race.js";
import { connected, log, migrateLogName } from "./log.js";
import { migrateWalls } from "./walls.js";
import { startStats } from "./stats.js";
import { BROKEN_INSTRUCTIONS, buildLabel, INSTRUCTIONS, localBuild, pkg, registerTools } from "./tools.js";
import { LIBRARY_PROBLEM } from "./layout.js";
import { devFeatures } from "./devfeatures.js";
import { dataciteProblems } from "./datacite.js";

const server = new McpServer(
  { name: pkg.name, version: pkg.version },
  { instructions: LIBRARY_PROBLEM ? BROKEN_INSTRUCTIONS(LIBRARY_PROBLEM) : INSTRUCTIONS },
);
registerTools(server);
// Nothing below can be written either: say it where the client's log shows it, and serve fh_info.
if (LIBRARY_PROBLEM) {
  console.error(`evidence-mcp: ${LIBRARY_PROBLEM} — only fh_info is offered`);
  await server.connect(new StdioServerTransport());
} else {
startStats({ name: pkg.name, version: localBuild ?? pkg.version });   // this process's cache counters, published as <library>/.servers/<host>-<pid>.json for the TUI
migrateLogName();
migrateWalls();
log("startup", null, buildLabel);   // the package and its version, or "local source" with its commit and build time
for (const f of devFeatures()) log("startup", null, f);   // before the problems: a "startup" line clears the TUI's open startup alerts
// Exiting while downloads run: each open request gets its "abandoned" line (src/race.ts).
process.on("exit", abandonAll);
for (const problem of [...resolveTiers().problems, ...verifyProblems(), ...(evidenceMapEnabled() ? evmapModels().problems : []), ...dataciteProblems()]) log("startup", null, `!! ${problem}`);   // a misconfigured source list or decision model, said once, where the TUI shows it

const transport = new StdioServerTransport();
// A turn later: a client that sends "initialized" without waiting for the answer to "initialize" is read first.
server.server.oninitialized = () => { setImmediate(() => { const c = server.server.getClientVersion(); connected(c?.name, c?.version); }); };
await server.connect(transport);
}
