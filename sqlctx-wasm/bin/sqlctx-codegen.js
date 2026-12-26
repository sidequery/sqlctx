#!/usr/bin/env node
// CLI counterpart to `sqlctx gen types` / `sqlctx gen sql`, running the wasm in Node.
//
//   sqlctx-codegen types <models.yml> [--no-yaml] [--out <file>]
//   sqlctx-codegen sql   <models.yml> <source.ts...> [--call <name>] [--out <file>]

import { mkdirSync, readFileSync, writeFileSync } from "node:fs";
import { dirname } from "node:path";

const USAGE = [
  "Usage:",
  "  sqlctx-codegen types <models.yml> [--no-yaml] [--out <file>]",
  "  sqlctx-codegen sql   <models.yml> <source.ts...> [--call <name>] [--out <file>]",
].join("\n");

function fail(message) {
  process.stderr.write(`${message}\n`);
  process.exit(1);
}

function requireFlagValue(rest, index, flag) {
  const next = rest[index + 1];
  if (next === undefined || next === "" || next.startsWith("-")) {
    fail(`Missing value for ${flag}\n${USAGE}`);
  }
  return next;
}

function emit(rendered, out, label) {
  if (out) {
    mkdirSync(dirname(out), { recursive: true });
    writeFileSync(out, rendered);
    process.stderr.write(`${label} written to ${out}\n`);
  } else {
    process.stdout.write(rendered);
  }
}

const [, , command, ...rest] = process.argv;

if (!command || command === "--help" || command === "-h") {
  process.stdout.write(`${USAGE}\n`);
  process.exit(command ? 0 : 1);
}

if (rest.includes("--help") || rest.includes("-h")) {
  process.stdout.write(`${USAGE}\n`);
  process.exit(0);
}

if (command !== "types" && command !== "sql") {
  fail(`Unknown command: ${command}\n${USAGE}`);
}

let models = null;
let out = null;
let includeYaml = true;
let call = "query";
const sources = [];

if (command === "types") {
  for (let i = 0; i < rest.length; i += 1) {
    const arg = rest[i];
    if (arg === "--no-yaml") {
      includeYaml = false;
    } else if (arg === "--out" || arg === "-o") {
      out = requireFlagValue(rest, i, arg);
      i += 1;
    } else if (!arg.startsWith("-") && models === null) {
      models = arg;
    } else {
      fail(`Unexpected argument: ${arg}\n${USAGE}`);
    }
  }
  if (!models) fail(`Missing <models.yml>\n${USAGE}`);
} else {
  for (let i = 0; i < rest.length; i += 1) {
    const arg = rest[i];
    if (arg === "--out" || arg === "-o") {
      out = requireFlagValue(rest, i, arg);
      i += 1;
    } else if (arg === "--call") {
      call = requireFlagValue(rest, i, arg);
      i += 1;
    } else if (arg.startsWith("-")) {
      fail(`Unexpected argument: ${arg}\n${USAGE}`);
    } else if (models === null) {
      models = arg;
    } else {
      sources.push(arg);
    }
  }
  if (!models) fail(`Missing <models.yml>\n${USAGE}`);
  if (!sources.length) fail(`Missing <source.ts...>\n${USAGE}`);
}

try {
  const { extractSqlLiterals, generateClientSchema, generateSqlTypes } = await import("../codegen.js");
  const wasmUrl = readFileSync(new URL("../wasm/sqlctx_bg.wasm", import.meta.url));
  if (command === "types") {
    emit(await generateClientSchema(readFileSync(models, "utf8"), { includeYaml, wasmUrl }), out, "Client schema");
  } else {
    const literals = extractSqlLiterals(
      sources.map((path) => readFileSync(path, "utf8")),
      { call },
    );
    if (!literals.length) fail(`No \`${call}(...)\` semantic SQL literals found`);
    emit(await generateSqlTypes(readFileSync(models, "utf8"), literals, { wasmUrl }), out, `Typed query bindings (${literals.length})`);
  }
} catch (error) {
  fail(error instanceof Error ? error.message : String(error));
}
