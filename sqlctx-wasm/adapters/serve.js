// Transport that talks to a running `sqlctx serve` (PostgreSQL wire protocol)
// instance via a caller-provided SQL executor. `sqlctx serve` accepts
// *semantic* SQL and rewrites it server-side, so the SQL client sends queries
// through unchanged; the structured client builds a semantic SELECT.
//
// This is a server-side transport (browsers cannot speak the PG wire protocol).
// Provide `query` by wrapping a PG driver, e.g. with `pg`:
//   const pool = new Pool({ connectionString: "postgres://localhost:5433/sqlctx" });
//   const t = createServeTransport({ query: (sql) => pool.query(sql).then((r) => r.rows) });
//   const sqlClient = createSqlClient({ run: t.runSql });
//
// `run` (structured) is best-effort: the typed client's skip_default_time_dimensions flag has
// no semantic-SQL equivalent, so the server's own default-time-dimension behavior applies to
// the result. For exact typed-row semantics use createSqlClient for generated SQL types, or the
// wasm transport for createClient.

import { interpolateParams } from "./params.js";
import { skipSqlQuoted, usesBackslashEscape } from "./sqlQuotes.js";

export { interpolateParams };

const IDENTIFIER_RE = /^[A-Za-z_][A-Za-z0-9_]*$/;
const FIELD_REF_RE = /^[A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)*$/;
const ORDER_BY_RE = /^([A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)*)(?:\s+(ASC|DESC))?(?:\s+NULLS\s+(FIRST|LAST))?$/i;
const FORBIDDEN_FILTER_KEYWORDS = new Set([
  "SELECT",
  "UNION",
  "INTERSECT",
  "EXCEPT",
  "INSERT",
  "UPDATE",
  "DELETE",
  "DROP",
  "CREATE",
  "ALTER",
  "TRUNCATE",
  "MERGE",
  "COPY",
  "LOAD",
  "ATTACH",
  "DETACH",
  "PRAGMA",
  "EXEC",
  "EXECUTE",
  "CALL",
  "GRANT",
  "REVOKE",
  "INTO",
  "WITH",
  "VALUES",
  "SHOW",
  "DESCRIBE",
  "EXPLAIN",
]);

function hasOwn(obj, key) {
  return obj != null && typeof obj === "object" && Object.hasOwn(obj, key);
}

function isKnownModelField(ref, schema, kind) {
  const dot = ref.indexOf(".");
  if (dot === -1) return false;
  const modelName = ref.slice(0, dot);
  if (!hasOwn(schema.models, modelName)) return false;
  const model = schema.models[modelName];
  const rawField = ref.slice(dot + 1);
  if (rawField.includes(".")) return false;
  // A double underscore may be part of an imported field's actual name.
  if (kind !== "dimension" && hasOwn(model.metrics, rawField)) return true;
  if (kind === "metric") return false;
  if (hasOwn(model.dimensions, rawField)) return true;
  const sep = rawField.lastIndexOf("__");
  if (sep <= 0) return false;
  const fieldName = rawField.slice(0, sep);
  if (!hasOwn(model.dimensions, fieldName)) return false;
  const dim = model.dimensions[fieldName];
  const grain = rawField.slice(sep + 2);
  return Array.isArray(dim?.grains) ? dim.grains.includes(grain) : dim?.kind === "time" && IDENTIFIER_RE.test(grain);
}

function isModelQualifiedRef(ref, schema) {
  if (typeof ref !== "string" || !FIELD_REF_RE.test(ref) || !ref.includes(".")) return false;
  if (!schema) return true;
  return isKnownModelField(ref, schema, "any");
}

function validateRef(ref, schema, kind) {
  if (typeof ref !== "string" || !FIELD_REF_RE.test(ref)) {
    throw new Error(`Invalid semantic field reference: ${String(ref)}`);
  }
  if (!schema) return ref;
  if (isKnownModelField(ref, schema, kind)) return ref;
  if (kind !== "dimension" && Array.isArray(schema.topMetrics) && schema.topMetrics.includes(ref)) {
    return ref;
  }
  throw new Error(`Unknown semantic ${kind} reference: ${ref}`);
}

function validateOrderByItem(item, schema, refs) {
  if (typeof item !== "string") {
    throw new Error(`Invalid order_by entry: ${String(item)}`);
  }
  const match = ORDER_BY_RE.exec(item.trim());
  if (!match) {
    throw new Error(`Invalid order_by expression: ${item}`);
  }
  let ref = match[1];
  if (schema && !ref.includes(".")) {
    // A bare ORDER BY can refer to a selected output. Dotted top-level
    // metrics keep their full output names, just as in the typed client.
    const selected = refs.filter((field) =>
      field === ref || (!schema.topMetrics?.includes(field) && field.endsWith("." + ref)),
    );
    if (selected.length > 1) throw new Error(`Ambiguous order_by reference: ${ref}`);
    if (selected.length === 1) ref = selected[0];
  }
  validateRef(ref, schema, "any");
  const direction = match[2] ? ` ${match[2].toUpperCase()}` : "";
  const nulls = match[3] ? ` NULLS ${match[3].toUpperCase()}` : "";
  return `${ref}${direction}${nulls}`;
}

function validateFilterPass(filter, backslashEscape) {
  let depth = 0;
  let i = 0;
  while (i < filter.length) {
    const ch = filter[i];
    const next = filter[i + 1];

    const quotedEnd = skipSqlQuoted(filter, i, backslashEscape);
    if (quotedEnd !== -1) {
      i = quotedEnd;
      continue;
    }

    if ((ch === "-" && next === "-") || (ch === "/" && next === "*") || (ch === "*" && next === "/")) {
      throw new Error(`SQL comments are not allowed in filter expression: ${filter}`);
    }
    if (ch === ";") {
      throw new Error(`Statement terminators are not allowed in filter expression: ${filter}`);
    }
    if (ch === "(") {
      depth += 1;
      i += 1;
      continue;
    }
    if (ch === ")") {
      depth -= 1;
      if (depth < 0) {
        throw new Error(`Unbalanced closing parenthesis in filter expression: ${filter}`);
      }
      i += 1;
      continue;
    }
    if (/[A-Za-z_]/.test(ch)) {
      let j = i + 1;
      while (j < filter.length && /[A-Za-z0-9_]/.test(filter[j])) j += 1;
      const word = filter.slice(i, j).toUpperCase();
      if (FORBIDDEN_FILTER_KEYWORDS.has(word)) {
        throw new Error(`Disallowed SQL keyword '${word}' in filter expression: ${filter}`);
      }
      i = j;
      continue;
    }
    i += 1;
  }
  if (depth !== 0) {
    throw new Error(`Unbalanced parentheses in filter expression: ${filter}`);
  }
}

/**
 * Validate a boolean filter predicate before wrapping it in `WHERE (...)`.
 * Rejects unbalanced parentheses, statement terminators, SQL comments,
 * unterminated literals, NUL bytes, and subquery/DDL/DML keywords using the
 * same input dialect as parameter interpolation.
 */
function validateFilterExpression(filter, dialect) {
  if (typeof filter !== "string" || !filter.trim()) {
    throw new Error("Filter expression must be a non-empty string");
  }
  if (filter.includes("\0")) {
    throw new Error("Filter expression must not contain NUL bytes");
  }
  validateFilterPass(filter, usesBackslashEscape(dialect));
  return filter;
}

function buildSemanticSql(query, schema, dialect) {
  // `skip_default_time_dimensions` is a structured-compile flag with no semantic-SQL
  // equivalent, so it is ignored here (see the best-effort note at the top of the file).
  // `ungrouped` DOES change row cardinality (raw rows vs grouped aggregate) and cannot be
  // expressed in semantic SQL, so fail fast rather than silently return grouped results.
  if (query.ungrouped) {
    throw new Error(
      "serve transport cannot execute ungrouped queries: semantic SQL always groups aggregates, " +
        "so the server would return different rows than requested. Use the wasm transport or " +
        "createSqlClient for ungrouped results.",
    );
  }
  const dimensions = (query.dimensions || []).map((ref) => validateRef(ref, schema, "dimension"));
  const metrics = (query.metrics || []).map((ref) => validateRef(ref, schema, "metric"));
  const refs = [...dimensions, ...metrics];
  if (!refs.length) throw new Error("query requires at least one metric or dimension");
  const qualified = refs.find((ref) => isModelQualifiedRef(ref, schema));
  if (!qualified) {
    throw new Error("serve transport needs a model-qualified field (e.g. orders.revenue) to infer FROM");
  }
  const fromModel = qualified.split(".")[0];
  if (!IDENTIFIER_RE.test(fromModel) || (schema && !hasOwn(schema.models, fromModel))) {
    throw new Error(`Invalid FROM model: ${fromModel}`);
  }
  let sql = `SELECT ${refs.join(", ")} FROM ${fromModel}`;
  if (query.filters && query.filters.length) {
    const validatedFilters = query.filters.map((filter) => `(${validateFilterExpression(filter, dialect)})`);
    sql += ` WHERE ${validatedFilters.join(" AND ")}`;
  }
  if (query.order_by && query.order_by.length) {
    const validatedOrder = query.order_by.map((item) => validateOrderByItem(item, schema, refs));
    sql += ` ORDER BY ${validatedOrder.join(", ")}`;
  }
  if (query.limit != null) {
    if (typeof query.limit !== "number" || !Number.isSafeInteger(query.limit) || query.limit < 0) {
      throw new Error(`query.limit must be a non-negative safe integer, got ${String(query.limit)}`);
    }
    sql += ` LIMIT ${query.limit}`;
  }
  return sql;
}

/**
 * @param {object} opts
 * @param {(sql: string) => Promise<Record<string, unknown>[]>} opts.query  Sends SQL to the server, returns rows.
 * @param {object} [opts.schema] Generated typed-client schema. When provided,
 * top-level dotted metric names are not mistaken for model-qualified fields.
 * @param {string} [opts.dialect] Input SQL dialect for filter validation and parameter quoting (default standard SQL).
 */
export function createServeTransport({ query, schema, dialect } = {}) {
  if (typeof query !== "function") {
    throw new Error("createServeTransport requires { query } as (sql) => Promise<rows>");
  }
  return {
    async run(structuredQuery) {
      return query(buildSemanticSql(structuredQuery, schema, dialect));
    },
    async runSql(sql, params, paramTypes) {
      const text = params != null || sql.includes("{{") ? interpolateParams(sql, params, paramTypes, { dialect }) : sql;
      return query(text);
    },
  };
}
