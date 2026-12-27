// Shared SQL parameter interpolation for the wasm and serve transports.

import { mapSqlTokens, usesBackslashEscape } from "./sqlQuotes.js";

const UNQUOTED_IDENTIFIER_RE = /^[A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)*$/;
const STRICT_NUMBER_RE = /^-?(?:\d+(?:\.\d+)?|\.\d+)(?:[eE][+-]?\d+)?$/;
const SQL_KEYWORDS = new Set([
  "ALL",
  "ALTER",
  "AND",
  "ANY",
  "AS",
  "ATTACH",
  "BETWEEN",
  "BY",
  "CALL",
  "CASE",
  "COPY",
  "CREATE",
  "CROSS",
  "DATABASE",
  "DELETE",
  "DESC",
  "DESCRIBE",
  "DETACH",
  "DISTINCT",
  "DROP",
  "ELSE",
  "END",
  "EXCEPT",
  "EXEC",
  "EXECUTE",
  "EXISTS",
  "EXPLAIN",
  "FALSE",
  "FROM",
  "FULL",
  "GRANT",
  "GROUP",
  "HAVING",
  "IN",
  "INNER",
  "INSERT",
  "INTERSECT",
  "INTO",
  "IS",
  "JOIN",
  "LEFT",
  "LIKE",
  "LIMIT",
  "LOAD",
  "MERGE",
  "NOT",
  "NULL",
  "OFFSET",
  "ON",
  "OR",
  "ORDER",
  "OUTER",
  "PRAGMA",
  "REVOKE",
  "RIGHT",
  "SCHEMA",
  "SELECT",
  "SET",
  "SHOW",
  "SOME",
  "TABLE",
  "THEN",
  "TRUE",
  "TRUNCATE",
  "UNION",
  "UPDATE",
  "USING",
  "VALUES",
  "WHEN",
  "WHERE",
  "WITH",
]);

function escapeSqlString(text, dialect) {
  if (text.includes("\0")) {
    throw new Error("SQL string parameter must not contain NUL bytes");
  }
  const escaped = usesBackslashEscape(dialect)
    ? text.replace(/\\/g, "\\\\").replace(/'/g, "''")
    : text.replace(/'/g, "''");
  return `'${escaped}'`;
}

function unquotedLiteral(value) {
  if (typeof value !== "string") {
    throw new Error(`Unquoted SQL param must be a string identifier, got ${typeof value}`);
  }
  // LookML unquoted choices can be numeric strings (e.g. a period count).
  if (STRICT_NUMBER_RE.test(value)) return formatNumberLiteral(value);
  if (!UNQUOTED_IDENTIFIER_RE.test(value)) {
    throw new Error(`Unquoted SQL param must be a valid SQL identifier: ${value}`);
  }
  for (const segment of value.split(".")) {
    if (SQL_KEYWORDS.has(segment.toUpperCase())) {
      throw new Error(`Unquoted SQL param cannot use reserved SQL keyword: ${segment}`);
    }
  }
  return value;
}

function formatNumberLiteral(value) {
  if (typeof value === "bigint") return value.toString();
  if (typeof value === "number") {
    if (!Number.isFinite(value)) {
      throw new Error(`SQL numeric param must be finite: ${String(value)}`);
    }
    return String(value);
  }
  if (typeof value === "string") {
    const trimmed = value.trim();
    if (!STRICT_NUMBER_RE.test(trimmed)) {
      throw new Error(`Invalid SQL numeric param: ${value}`);
    }
    if (!Number.isFinite(Number(trimmed))) {
      throw new Error(`SQL numeric param is out of finite range: ${value}`);
    }
    return trimmed;
  }
  throw new Error(`Expected numeric SQL param, got ${typeof value}`);
}

function formatYesNoLiteral(value) {
  if (typeof value === "boolean") return value ? "TRUE" : "FALSE";
  if (typeof value === "string") {
    const normalized = value.trim().toLowerCase();
    if (normalized === "true" || normalized === "yes") return "TRUE";
    if (normalized === "false" || normalized === "no") return "FALSE";
  }
  throw new Error(`Expected boolean SQL param, got ${typeof value}`);
}

function formatDateLiteral(value, dialect) {
  if (value instanceof Date) {
    if (!Number.isFinite(value.getTime())) {
      throw new Error("SQL date param must be a valid Date");
    }
    return escapeSqlString(value.toISOString(), dialect);
  }
  if (typeof value === "string") {
    return escapeSqlString(value, dialect);
  }
  throw new Error(`Expected Date or ISO string SQL param, got ${typeof value}`);
}

function sqlLiteral(value, type, dialect) {
  if (value == null) return "NULL";
  if (type === "unquoted") return unquotedLiteral(value);
  if (type === "number") return formatNumberLiteral(value);
  if (type === "yesno") return formatYesNoLiteral(value);
  if (type === "date") return formatDateLiteral(value, dialect);
  if (type === "string") {
    if (typeof value !== "string") {
      throw new Error(`Expected string SQL param, got ${typeof value}`);
    }
    return escapeSqlString(value, dialect);
  }
  if (type !== undefined) {
    throw new Error(`Unsupported SQL param type: ${String(type)}`);
  }
  if (typeof value === "bigint") return value.toString();
  if (typeof value === "number") {
    if (!Number.isFinite(value)) {
      throw new Error(`SQL numeric param must be finite: ${String(value)}`);
    }
    return String(value);
  }
  if (typeof value === "boolean") return value ? "TRUE" : "FALSE";
  if (value instanceof Date) return formatDateLiteral(value, dialect);
  if (typeof value === "string") return escapeSqlString(value, dialect);
  throw new Error(`Unsupported SQL param value type: ${typeof value}`);
}

/**
 * Substitute unquoted `{{ name }}` placeholders with escaped SQL literals while
 * leaving SQL string literals, quoted identifiers, and comments untouched.
 * Intended for trusted, developer-authored queries — prefer native bind
 * parameters whenever the target driver supports them.
 */
export function interpolateParams(sql, params, paramTypes = {}, options = {}) {
  const dialect = options?.dialect;
  return mapSqlTokens(sql, {
    backslashEscape: usesBackslashEscape(dialect),
    formatParam(name) {
      if (!params || typeof params !== "object" || !Object.hasOwn(params, name)) {
        throw new Error(`Missing SQL param: ${name}`);
      }
      const declaredType =
        paramTypes && typeof paramTypes === "object" && Object.hasOwn(paramTypes, name)
          ? paramTypes[name]
          : undefined;
      return sqlLiteral(params[name], declaredType, dialect);
    },
  });
}
