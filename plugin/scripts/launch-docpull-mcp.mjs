#!/usr/bin/env node

import { spawn } from "node:child_process";

// Plugins load the smaller core and project toolsets unless the user picked one.
const args = process.argv.slice(2);
const picked = args.some((arg) => arg === "--toolset" || arg.startsWith("--toolset="));
const toolset = picked || process.env.DOCPULL_MCP_TOOLSET ? [] : ["--toolset", "core,project"];

const child = spawn("docpull", ["mcp", ...toolset, ...args], {
  stdio: "inherit",
});

child.on("error", (error) => {
  if (error.code === "ENOENT" || error.code === "EACCES") {
    console.error("pipx install 'docpull[mcp]==6.11.0'");
    process.exitCode = 127;
    return;
  }

  console.error(`DocPull could not start: ${error.message}`);
  process.exitCode = 1;
});

child.on("exit", (code, signal) => {
  if (signal) {
    process.kill(process.pid, signal);
    return;
  }

  process.exitCode = code ?? 1;
});
