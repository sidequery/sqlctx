// Smoke test for the typed-client runtime that needs no wasm build: exercises
// createClient / createSqlClient ref-checking + payload shaping, and the serve
// transport's semantic-SQL building + param interpolation, with fake executors.
//
// Run: node scripts/smoke_client.mjs  (or: bun run scripts/smoke_client.mjs)

import { createClient, createSqlClient } from "../client.js";
import { createServeTransport, interpolateParams } from "../adapters/serve.js";

function assert(condition, message) {
  if (!condition) {
    console.error(`FAIL: ${message}`);
    process.exit(1);
  }
}

const schema = {
  models: {
    orders: {
      dimensions: {
        status: { kind: "categorical", ts: "string" },
        field__name: { kind: "categorical", ts: "string" },
        ordered__at: { kind: "time", ts: "string", grains: ["month"] },
        created_at: { kind: "time", ts: "string", grains: ["day", "month"] },
      },
      metrics: {
        revenue: { agg: "sum", ts: "number" },
        order_count: { agg: "count", ts: "number" },
        sum__num: { agg: "sum", ts: "number" },
      },
    },
    returns: {
      dimensions: { status: { kind: "categorical", ts: "string" } },
      metrics: {},
    },
  },
  topMetrics: ["finance.revenue_per_order"],
};

// createClient: payload shaping + ref validation against the schema.
let captured = null;
const client = createClient(schema, {
  run: async (payload) => {
    captured = payload;
    return [{ revenue: 1, order_count: 2, status: "completed", created__month: "2024-01-01" }];
  },
});

const rows = await client.query({
  metrics: ["orders.revenue", "orders.order_count"],
  dimensions: ["orders.status", "orders.created_at__month"],
  limit: 10,
});
assert(rows.length === 1, "client.query returns executor rows");
assert(captured.metrics.length === 2 && captured.dimensions.length === 2, "payload carries metrics + dimensions");
assert(captured.limit === 10, "payload carries limit");

await client.query({
  metrics: ["finance.revenue_per_order"],
  dimensions: ["orders.status"],
});
assert(captured.metrics[0] === "finance.revenue_per_order", "top-level dotted metric is accepted");

let rejectedMetric = false;
try {
  await client.query({ metrics: ["orders.nope"] });
} catch {
  rejectedMetric = true;
}
assert(rejectedMetric, "unknown metric is rejected");

let rejectedDim = false;
try {
  await client.query({ metrics: ["orders.revenue"], dimensions: ["orders.created_at__year"] });
} catch {
  rejectedDim = true;
}
assert(rejectedDim, "grain outside the declared set is rejected");

// createSqlClient: forwards sql + params to the executor.
let capturedSql = null;
let capturedParams = null;
let capturedParamTypes = null;
const sqlClient = createSqlClient({
  run: async (sql, params, paramTypes) => {
    capturedSql = sql;
    capturedParams = params;
    capturedParamTypes = paramTypes;
    return [{ status: "completed", revenue: 5 }];
  },
  paramTypes: {
    "SELECT orders.status, orders.revenue FROM orders WHERE orders.region = {{ region }}": { region: "unquoted" },
  },
});
const sqlRows = await sqlClient.query("SELECT orders.status, orders.revenue FROM orders WHERE orders.region = {{ region }}", {
  region: "us",
});
assert(sqlRows.length === 1, "sqlClient.query returns executor rows");
assert(/FROM orders/.test(capturedSql), "sqlClient forwards the SQL");
assert(capturedParams.region === "us", "sqlClient forwards params");
assert(capturedParamTypes.region === "unquoted", "sqlClient forwards generated param type metadata");

// serve transport: builds a semantic SELECT and interpolates {{params}}.
const seen = [];
const serve = createServeTransport({
  query: async (sql) => {
    seen.push(sql);
    return [{ status: "completed", revenue: 9 }];
  },
});
await serve.run({ metrics: ["orders.revenue"], dimensions: ["orders.status"], filters: ["orders.status = 'completed'"], limit: 5 });
assert(/^SELECT orders\.status, orders\.revenue FROM orders/.test(seen[0]), `serve.run builds semantic SQL, got: ${seen[0]}`);
assert(/WHERE \(orders\.status = 'completed'\)/.test(seen[0]) && /LIMIT 5/.test(seen[0]), "serve.run adds WHERE + LIMIT");

// serve.run is best-effort: the structured client always sets skip_default_time_dimensions,
// which has no semantic-SQL equivalent, so serve ignores it rather than rejecting every query.
await serve.run({ metrics: ["orders.revenue"], dimensions: ["orders.status"], skip_default_time_dimensions: true });
assert(
  /^SELECT orders\.status, orders\.revenue FROM orders/.test(seen[1]),
  `serve.run should ignore skip_default_time_dimensions and still build SQL, got: ${seen[1]}`,
);

await serve.run({
  metrics: ["orders.revenue"],
  filters: ["orders.region = 'US' OR orders.region = 'CA'", "orders.paid = TRUE"],
});
assert(
  seen.at(-1) === "SELECT orders.revenue FROM orders WHERE (orders.region = 'US' OR orders.region = 'CA') AND (orders.paid = TRUE)",
  "serve.run preserves conjunction of independent filters containing OR",
);

// serve.run fails fast on ungrouped — it would otherwise silently return grouped rows.
let rejectedUngrouped = false;
try {
  await serve.run({ metrics: ["orders.revenue"], dimensions: ["orders.status"], ungrouped: true });
} catch (error) {
  rejectedUngrouped = /ungrouped/.test(error.message);
}
assert(rejectedUngrouped, "serve.run should reject ungrouped queries instead of regrouping");

const seenWithSchema = [];
const serveWithSchema = createServeTransport({
  schema,
  query: async (sql) => {
    seenWithSchema.push(sql);
    return [];
  },
});
let rejectedTopMetricFrom = false;
try {
  await serveWithSchema.run({ metrics: ["finance.revenue_per_order"] });
} catch (error) {
  rejectedTopMetricFrom = /model-qualified field/.test(error.message);
}
assert(rejectedTopMetricFrom, "serve.run does not infer FROM from a top-level dotted metric");
await serveWithSchema.run({ metrics: ["finance.revenue_per_order"], dimensions: ["orders.status"] });
assert(
  /^SELECT orders\.status, finance\.revenue_per_order FROM orders/.test(seenWithSchema[0]),
  `serve.run uses a real model field to infer FROM, got: ${seenWithSchema[0]}`,
);

await serveWithSchema.run({
  dimensions: ["orders.status", "orders.field__name", "orders.ordered__at__month"],
  metrics: ["orders.sum__num"],
  order_by: ["sum__num desc nulls last", "orders.status ASC"],
});
assert(
  seenWithSchema.at(-1) === "SELECT orders.status, orders.field__name, orders.ordered__at__month, orders.sum__num FROM orders ORDER BY orders.sum__num DESC NULLS LAST, orders.status ASC",
  "resolve exact double-underscore fields, final time grains and projected aliases",
);
await serveWithSchema.run({ metrics: ["orders.revenue"], order_by: ["revenue DESC"] });
assert(seenWithSchema.at(-1).endsWith("ORDER BY orders.revenue DESC"), "bare projected metric order");

for (const dialect of [undefined, "postgres", "duckdb", "snowflake"]) {
  const transport = createServeTransport({ dialect, query: async (sql) => { seen.push(sql); return []; } });
  const contains = dialect === "snowflake"
    ? String.raw`CAST(orders.status AS VARCHAR) ILIKE '%50\\%%' ESCAPE '\\'`
    : String.raw`CAST(orders.status AS VARCHAR) ILIKE '%50\%%' ESCAPE '\'`;
  await transport.run({ metrics: ["orders.revenue"], filters: [contains] });
  assert(seen.at(-1).endsWith(`WHERE (${contains})`), `Contains filter preserved for ${dialect}`);
}
for (const prefix of ["e", "E"]) {
  const literal = String.raw`${prefix}'O\'Reilly {{ignored}}'`;
  const sql = `SELECT orders.revenue FROM orders WHERE orders.status = ${literal} AND orders.region = {{region}}`;
  await serve.runSql(sql, { region: "UK" });
  assert(seen.at(-1) === sql.replace("{{region}}", "'UK'"), "escape string preserves literal braces and later parameters");
}
assert(
  interpolateParams("period = {{periods}}", { periods: "2" }, { periods: "unquoted" }) === "period = 2",
  "numeric LookML unquoted values remain numeric",
);

await serve.runSql("SELECT orders.revenue FROM orders WHERE orders.created_at >= {{ start }}", { start: "2024-01-01" });
assert(/>= '2024-01-01'/.test(seen.at(-1)), `serve.runSql interpolates params, got: ${seen.at(-1)}`);

assert(interpolateParams("a = {{ n }}", { n: 3 }) === "a = 3", "numbers interpolate unquoted");
assert(interpolateParams("a = {{ b }}", { b: true }) === "a = TRUE", "booleans interpolate as TRUE/FALSE");
assert(interpolateParams("a = {{ s }}", { s: "x'y" }) === "a = 'x''y'", "strings are escaped");
assert(interpolateParams("a = {{ ident }}", { ident: "orders.status" }, { ident: "unquoted" }) === "a = orders.status", "unquoted params interpolate raw identifiers");

// params.js security & type regressions
assert(
  interpolateParams("a = {{ s }}", { s: "a\\' OR 1=1" }, {}, { dialect: "snowflake" }) === "a = 'a\\\\'' OR 1=1'",
  "backslash-escaping dialects escape backslashes",
);
assert(
  interpolateParams("a = '{{ s }}' AND b = {{ s }}", { s: "x" }) === "a = '{{ s }}' AND b = 'x'",
  "placeholders inside SQL string literals are not substituted",
);
assert(
  interpolateParams("/* {{ s }} */ -- {{ s }}\nSELECT {{ s }}", { s: "x" }) === "/* {{ s }} */ -- {{ s }}\nSELECT 'x'",
  "placeholders inside SQL comments are not substituted",
);
assert(
  interpolateParams("a = {{ n }}", { n: 9007199254740993n }) === "a = 9007199254740993",
  "BigInt formats as exact numeric literal",
);
assert(
  interpolateParams("a = {{ d }}", { d: new Date("2025-02-03T04:05:06.000Z") }, { d: "date" }) === "a = '2025-02-03T04:05:06.000Z'",
  "Date formats as ISO-8601 literal",
);
assert(
  interpolateParams("a = {{ u }}", { u: null }, { u: "unquoted" }) === "a = NULL",
  "null checked before unquoted",
);
for (const [label, fn] of [
  ["prototype lookup in params", () => interpolateParams("a = {{ toString }}", {})],
  ["NUL byte in string", () => interpolateParams("a = {{ s }}", { s: "abc\0def" })],
  ["NaN number", () => interpolateParams("a = {{ n }}", { n: Number.NaN })],
  ["Infinity number", () => interpolateParams("a = {{ n }}", { n: Number.POSITIVE_INFINITY })],
  ["unquoted SQL keyword", () => interpolateParams("a = {{ u }}", { u: "SELECT" }, { u: "unquoted" })],
  ["unquoted malformed number", () => interpolateParams("a = {{ u }}", { u: "2.3.4" }, { u: "unquoted" })],
  ["unquoted non-finite number", () => interpolateParams("a = {{ u }}", { u: "1e500" }, { u: "unquoted" })],
  ["unquoted double dot", () => interpolateParams("a = {{ u }}", { u: "a..b" }, { u: "unquoted" })],
  ["paramType mismatch number", () => interpolateParams("a = {{ n }}", { n: "1 OR 1=1" }, { n: "number" })],
  ["paramType mismatch yesno", () => interpolateParams("a = {{ b }}", { b: "maybe" }, { b: "yesno" })],
]) {
  let threw = false;
  try {
    fn();
  } catch {
    threw = true;
  }
  assert(threw, `interpolateParams must reject ${label}`);
}

// serve.js SQLi & validation regressions
for (const [label, run] of [
  ["malicious ref", () => serve.run({ metrics: ["orders.revenue; DROP TABLE orders"] })],
  ["prototype ref against schema", () => serveWithSchema.run({ metrics: ["orders.toString"] })],
  ["malicious order_by", () => serve.run({ metrics: ["orders.revenue"], order_by: ["orders.revenue DESC; DROP TABLE orders"] })],
  ["ambiguous order", () => serveWithSchema.run({ dimensions: ["orders.status", "returns.status"], order_by: ["status"] })],
  ["unselected bare order", () => serveWithSchema.run({ metrics: ["orders.revenue"], order_by: ["status"] })],
  ["unavailable grain", () => serveWithSchema.run({ dimensions: ["orders.ordered__at__year"] })],
  ["negative limit", () => serve.run({ metrics: ["orders.revenue"], limit: -1 })],
  ["float limit", () => serve.run({ metrics: ["orders.revenue"], limit: 1.5 })],
  ["string limit", () => serve.run({ metrics: ["orders.revenue"], limit: "5" })],
  ["NaN limit", () => serve.run({ metrics: ["orders.revenue"], limit: Number.NaN })],
  ["filter breakout", () => serve.run({ metrics: ["orders.revenue"], filters: ["1=1) UNION SELECT * FROM secret --"] })],
  ["filter backslash differential", () => serve.run({ metrics: ["orders.revenue"], filters: ["orders.status = 'a\\' ) UNION SELECT 1 --'"] })],
  ["missing params in runSql with placeholder", () => serve.runSql("SELECT orders.revenue FROM orders WHERE orders.status = {{ status }}")],
]) {
  let threw = false;
  try {
    await run();
  } catch {
    threw = true;
  }
  assert(threw, `serve transport must reject ${label}`);
}

console.log("SMOKE_CLIENT_OK");
