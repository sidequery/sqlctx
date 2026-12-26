// Vite plugin: regenerate the typed-client schema (and optional sqlx query types) from a
// semantic-layer YAML whenever it changes, so the "build step" is invisible — types stay
// fresh on dev-server start and on edits, with no manual `gen types` command.
//
// It writes a REAL .ts file (not a virtual module) on purpose: TypeScript's checker does not
// run Vite's resolver, so only an on-disk file gives the editor/tsc the `as const` literal
// types. The plugin just automates writing it.
//
//   // vite.config.ts
//   import { sqlctx } from "sqlctx-wasm/vite";
//   export default { plugins: [sqlctx({ models: "models.yml", output: "src/sqlctx.generated.ts" })] };
//
//   // app.ts
//   import { schema } from "./sqlctx.generated";        // full autocomplete, always fresh
//   import { createClient } from "sqlctx-wasm/client";

import { existsSync, mkdirSync, readFileSync, readdirSync, realpathSync, statSync, writeFileSync } from "node:fs";
import { dirname, isAbsolute, join, relative, resolve } from "node:path";
import { fileURLToPath } from "node:url";

import { extractSqlLiterals, generateClientSchema, generateSqlTypes } from "./codegen.js";

const IGNORED_DIRS = new Set(["node_modules", ".git"]);

function listTsSources(sources, exclude, root) {
  const files = [];
  const visitedDirs = new Set();
  const visit = (entry) => {
    const path = resolve(root, entry);
    if (!existsSync(path)) return;
    let stat;
    try {
      stat = statSync(path);
    } catch {
      return;
    }
    if (stat.isDirectory()) {
      let realDir;
      try {
        realDir = realpathSync(path);
      } catch {
        return;
      }
      if (visitedDirs.has(realDir)) return;
      visitedDirs.add(realDir);
      for (const child of readdirSync(path)) {
        if (IGNORED_DIRS.has(child)) continue;
        visit(join(path, child));
      }
    } else if ((path.endsWith(".ts") || path.endsWith(".tsx")) && !path.endsWith(".d.ts") && !exclude.has(path)) {
      files.push(path);
    }
  };
  for (const source of sources) visit(source);
  return files;
}

function isWithinPath(candidate, target) {
  if (candidate === target) return true;
  const rel = relative(target, candidate);
  return rel !== "" && !rel.startsWith("..") && !isAbsolute(rel);
}

/**
 * @param {object} options
 * @param {string} options.models  Path to the semantic-layer YAML (watched).
 * @param {string} [options.output="src/sqlctx.client.generated.ts"]  Where to write the schema module.
 * @param {boolean} [options.includeYaml=true]  Embed `SCHEMA_YAML` (for the wasm transport).
 * @param {{ sources: string[], output: string, call?: string }} [options.sql]  Optional sqlx query-type codegen.
 * @param {string|URL|Uint8Array|ArrayBuffer} [options.wasmUrl]  Override the wasm binary location or bytes.
 * @returns {import("vite").Plugin}
 */
export function sqlctx(options = {}) {
  const { models, output = "src/sqlctx.client.generated.ts", includeYaml = true, sql, wasmUrl } = options;
  if (!models) throw new Error("vite-plugin-sqlctx: `models` (path to the semantic-layer YAML) is required");

  let root = process.cwd();
  let wasmBytes;
  let inFlight = null;
  let pendingRun = false;

  const resolveFromRoot = (target) => resolve(root, target);
  const currentOutputs = () => {
    const set = new Set([resolveFromRoot(output)]);
    if (sql) set.add(resolveFromRoot(sql.output));
    return set;
  };

  function loadWasm() {
    if (!wasmBytes) {
      if (wasmUrl instanceof Uint8Array) {
        wasmBytes = wasmUrl;
      } else if (wasmUrl instanceof ArrayBuffer) {
        wasmBytes = new Uint8Array(wasmUrl);
      } else if (wasmUrl instanceof URL) {
        wasmBytes = readFileSync(wasmUrl.protocol === "file:" ? fileURLToPath(wasmUrl) : wasmUrl);
      } else if (typeof wasmUrl === "string") {
        wasmBytes = readFileSync(resolveFromRoot(wasmUrl));
      } else {
        wasmBytes = readFileSync(fileURLToPath(new URL("./wasm/sqlctx_bg.wasm", import.meta.url)));
      }
    }
    return wasmBytes;
  }

  function writeIfChanged(path, content) {
    mkdirSync(dirname(path), { recursive: true });
    if (!existsSync(path) || readFileSync(path, "utf8") !== content) writeFileSync(path, content);
  }

  async function generateOnce() {
    const modelsPath = resolveFromRoot(models);
    const modelsYaml = readFileSync(modelsPath, "utf8");
    const bytes = loadWasm();
    const outputs = currentOutputs();
    writeIfChanged(resolveFromRoot(output), await generateClientSchema(modelsYaml, { includeYaml, wasmUrl: bytes }));
    if (sql) {
      const sources = listTsSources(sql.sources, outputs, root).map((file) => readFileSync(file, "utf8"));
      const literals = extractSqlLiterals(sources, { call: sql.call });
      writeIfChanged(resolveFromRoot(sql.output), await generateSqlTypes(modelsYaml, literals, { wasmUrl: bytes }));
    }
  }

  async function generate() {
    if (inFlight) {
      pendingRun = true;
      return inFlight;
    }
    inFlight = (async () => {
      do {
        pendingRun = false;
        await generateOnce();
      } while (pendingRun);
    })();
    try {
      await inFlight;
    } finally {
      inFlight = null;
    }
  }

  return {
    name: "vite-plugin-sqlctx",
    configResolved(resolvedConfig) {
      if (resolvedConfig?.root) root = resolvedConfig.root;
    },
    async buildStart() {
      await generate();
    },
    configureServer(server) {
      if (server.config?.root) root = server.config.root;
      const modelsPath = resolveFromRoot(models);
      const sourcePaths = (sql?.sources ?? []).map((entry) => resolveFromRoot(entry));
      server.watcher.add(modelsPath);
      for (const sourcePath of sourcePaths) {
        server.watcher.add(sourcePath);
      }
      const onChange = async (file) => {
        const changed = resolve(file);
        if (currentOutputs().has(changed)) return; // never react to our own generated files
        const isModel = changed === modelsPath;
        const isSqlSource =
          Boolean(sql) &&
          (changed.endsWith(".ts") || changed.endsWith(".tsx")) &&
          !changed.endsWith(".d.ts") &&
          sourcePaths.some((sourcePath) => isWithinPath(changed, sourcePath));
        if (!isModel && !isSqlSource) return;
        try {
          await generate();
        } catch (error) {
          const message = error instanceof Error ? error.message : String(error);
          server.config.logger.error(`[sqlctx] codegen failed: ${message}`);
        }
      };
      server.watcher.on("change", onChange);
      server.watcher.on("add", onChange);
      server.watcher.on("unlink", onChange);
    },
  };
}

export default sqlctx;
