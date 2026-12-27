// Transport that compiles/rewrites queries with the in-browser Rust wasm and
// executes the resulting SQL with a caller-provided runner (e.g. DuckDB-WASM).
//
// Usage:
//   import { createWasmTransport } from "sqlctx-wasm/adapters/wasm";
//   const duck = await createDuckDBRuntime(demoData);            // your DuckDB-WASM wrapper
//   const t = await createWasmTransport({ models: SCHEMA_YAML, execute: (sql) => duck.queryRows(sql).then(r => r.rows) });
//   const client = createClient(schema, { run: t.run });
//   const sqlClient = createSqlClient({ run: t.runSql });

import { createSqlctxRuntime } from "../index.js";
import { interpolateParams } from "./params.js";

export { interpolateParams };

/**
 * @param {object} opts
 * @param {string} opts.models  sqlctx YAML model definitions (the generated SCHEMA_YAML).
 * @param {(sql: string) => Promise<Record<string, unknown>[]>} opts.execute  Runs SQL, returns rows.
 * @param {string|URL} [opts.wasmUrl]  Override the wasm binary location.
 * @param {string} [opts.dialect]  Optional target SQL dialect for string literal escaping in `runSql`.
 */
export async function createWasmTransport({ models, execute, wasmUrl, dialect } = {}) {
  if (typeof models !== "string") throw new Error("createWasmTransport requires { models } as a YAML string");
  if (typeof execute !== "function") throw new Error("createWasmTransport requires { execute } as a SQL runner");
  const runtime = await createSqlctxRuntime(wasmUrl ? { wasmUrl } : {});
  return {
    runtime,
    async run(query) {
      return execute(runtime.compile(models, query));
    },
    async runSql(sql, params, paramTypes) {
      const text = params != null || sql.includes("{{") ? interpolateParams(sql, params, paramTypes, { dialect }) : sql;
      return execute(runtime.rewrite(models, text));
    },
  };
}
