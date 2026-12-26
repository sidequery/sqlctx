// Shared SQL parameter interpolation for the wasm and serve transports.

const BACKSLASH_ESCAPING_DIALECTS = new Set([
  "clickhouse",
  "bigquery",
  "snowflake",
  "spark",
  "databricks",
  "mysql",
  "mariadb",
  "hive",
  "doris",
  "starrocks",
  "singlestore",
]);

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

function usesBackslashEscape(dialect) {
  return typeof dialect === "string" && BACKSLASH_ESCAPING_DIALECTS.has(dialect.toLowerCase());
}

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

function matchDollarQuoteTag(sql, index) {
  if (sql[index] !== "$") return null;
  const end = sql.indexOf("$", index + 1);
  if (end === -1) return null;
  const tag = sql.slice(index, end + 1);
  return /^\$(?:[A-Za-z_][A-Za-z0-9_]*)?\$$/.test(tag) ? tag : null;
}

/**
 * Substitute unquoted `{{ name }}` placeholders with escaped SQL literals while
 * leaving SQL string literals, quoted identifiers, and comments untouched.
 * Intended for trusted, developer-authored queries — prefer native bind
 * parameters whenever the target driver supports them.
 */
export function interpolateParams(sql, params, paramTypes = {}, options = {}) {
  const dialect = options?.dialect;
  const backslashEscape = usesBackslashEscape(dialect);
  let out = "";
  let i = 0;

  while (i < sql.length) {
    const ch = sql[i];
    const next = sql[i + 1];

    // Single-quoted string literal
    if (ch === "'") {
      let j = i + 1;
      while (j < sql.length) {
        if (backslashEscape && sql[j] === "\\" && j + 1 < sql.length) {
          j += 2;
          continue;
        }
        if (sql[j] === "'") {
          if (sql[j + 1] === "'") {
            j += 2;
            continue;
          }
          j += 1;
          break;
        }
        j += 1;
      }
      out += sql.slice(i, j);
      i = j;
      continue;
    }

    // Double-quoted or backtick-quoted identifier
    if (ch === '"' || ch === "`") {
      const quote = ch;
      let j = i + 1;
      while (j < sql.length) {
        if (backslashEscape && sql[j] === "\\" && j + 1 < sql.length) {
          j += 2;
          continue;
        }
        if (sql[j] === quote) {
          if (sql[j + 1] === quote) {
            j += 2;
            continue;
          }
          j += 1;
          break;
        }
        j += 1;
      }
      out += sql.slice(i, j);
      i = j;
      continue;
    }

    // Dollar-quoted string literal (Postgres / DuckDB)
    if (ch === "$") {
      const tag = matchDollarQuoteTag(sql, i);
      if (tag) {
        const close = sql.indexOf(tag, i + tag.length);
        const end = close === -1 ? sql.length : close + tag.length;
        out += sql.slice(i, end);
        i = end;
        continue;
      }
    }

    // Line comment
    if (ch === "-" && next === "-") {
      const newline = sql.indexOf("\n", i + 2);
      const end = newline === -1 ? sql.length : newline + 1;
      out += sql.slice(i, end);
      i = end;
      continue;
    }

    // Block comment (supports nesting)
    if (ch === "/" && next === "*") {
      let j = i + 2;
      let depth = 1;
      while (j < sql.length && depth > 0) {
        if (sql[j] === "/" && sql[j + 1] === "*") {
          depth += 1;
          j += 2;
        } else if (sql[j] === "*" && sql[j + 1] === "/") {
          depth -= 1;
          j += 2;
        } else {
          j += 1;
        }
      }
      out += sql.slice(i, j);
      i = j;
      continue;
    }

    // Unquoted {{ name }} placeholder
    if (ch === "{" && next === "{") {
      const match = /^\{\{\s*(\w+)\s*\}\}/.exec(sql.slice(i));
      if (match) {
        const name = match[1];
        if (!params || typeof params !== "object" || !Object.hasOwn(params, name)) {
          throw new Error(`Missing SQL param: ${name}`);
        }
        const declaredType =
          paramTypes && typeof paramTypes === "object" && Object.hasOwn(paramTypes, name)
            ? paramTypes[name]
            : undefined;
        out += sqlLiteral(params[name], declaredType, dialect);
        i += match[0].length;
        continue;
      }
    }

    out += ch;
    i += 1;
  }

  return out;
}
