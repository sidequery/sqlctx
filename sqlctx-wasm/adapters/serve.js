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
  const sep = rawField.indexOf("__");
  const fieldName = sep === -1 ? rawField : rawField.slice(0, sep);
  const grain = sep === -1 ? null : rawField.slice(sep + 2);
  if (kind !== "dimension" && grain === null && hasOwn(model.metrics, fieldName)) return true;
  if (kind !== "metric" && hasOwn(model.dimensions, fieldName)) {
    if (grain === null) return true;
    const dim = model.dimensions[fieldName];
    return Array.isArray(dim?.grains) ? dim.grains.includes(grain) : IDENTIFIER_RE.test(grain);
  }
  return false;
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

function validateOrderByItem(item, schema) {
  if (typeof item !== "string") {
    throw new Error(`Invalid order_by entry: ${String(item)}`);
  }
  const match = ORDER_BY_RE.exec(item.trim());
  if (!match) {
    throw new Error(`Invalid order_by expression: ${item}`);
  }
  const ref = validateRef(match[1], schema, "any");
  const direction = match[2] ? ` ${match[2].toUpperCase()}` : "";
  const nulls = match[3] ? ` NULLS ${match[3].toUpperCase()}` : "";
  return `${ref}${direction}${nulls}`;
}

function matchDollarQuoteTag(sql, index) {
  if (sql[index] !== "$") return null;
  const end = sql.indexOf("$", index + 1);
  if (end === -1) return null;
  const tag = sql.slice(index, end + 1);
  return /^\$(?:[A-Za-z_][A-Za-z0-9_]*)?\$$/.test(tag) ? tag : null;
}

function validateFilterPass(filter, backslashEscape) {
  let depth = 0;
  let i = 0;
  while (i < filter.length) {
    const ch = filter[i];
    const next = filter[i + 1];

    if (ch === "'" || ch === '"' || ch === "`") {
      const quote = ch;
      let j = i + 1;
      let closed = false;
      while (j < filter.length) {
        if (backslashEscape && filter[j] === "\\" && j + 1 < filter.length) {
          j += 2;
          continue;
        }
        if (filter[j] === quote) {
          if (filter[j + 1] === quote) {
            j += 2;
            continue;
          }
          j += 1;
          closed = true;
          break;
        }
        j += 1;
      }
      if (!closed) {
        throw new Error(`Unterminated string or identifier in filter: ${filter}`);
      }
      i = j;
      continue;
    }

    if (ch === "$") {
      const tag = matchDollarQuoteTag(filter, i);
      if (tag) {
        const close = filter.indexOf(tag, i + tag.length);
        if (close === -1) {
          throw new Error(`Unterminated dollar-quoted string in filter: ${filter}`);
        }
        i = close + tag.length;
        continue;
      }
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
 * unterminated literals, NUL bytes, and subquery/DDL/DML keywords under both
 * standard-SQL and backslash-escaping lexing rules.
 */
function validateFilterExpression(filter) {
  if (typeof filter !== "string" || !filter.trim()) {
    throw new Error("Filter expression must be a non-empty string");
  }
  if (filter.includes("\0")) {
    throw new Error("Filter expression must not contain NUL bytes");
  }
  validateFilterPass(filter, false);
  validateFilterPass(filter, true);
  return filter;
}

function buildSemanticSql(query, schema) {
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
    const validatedFilters = query.filters.map((filter) => `(${validateFilterExpression(filter)})`);
    sql += ` WHERE ${validatedFilters.join(" AND ")}`;
  }
  if (query.order_by && query.order_by.length) {
    const validatedOrder = query.order_by.map((item) => validateOrderByItem(item, schema));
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
 * @param {string} [opts.dialect] Optional target SQL dialect for string literal escaping in `runSql`.
 */
export function createServeTransport({ query, schema, dialect } = {}) {
  if (typeof query !== "function") {
    throw new Error("createServeTransport requires { query } as (sql) => Promise<rows>");
  }
  return {
    async run(structuredQuery) {
      return query(buildSemanticSql(structuredQuery, schema));
    },
    async runSql(sql, params, paramTypes) {
      const text = params != null || sql.includes("{{") ? interpolateParams(sql, params, paramTypes, { dialect }) : sql;
      return query(text);
    },
  };
}
