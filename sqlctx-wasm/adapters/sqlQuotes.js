// Shared by parameter interpolation, typed-query codegen, and predicate validation.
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

export function usesBackslashEscape(dialect) {
  return typeof dialect === "string" && BACKSLASH_ESCAPING_DIALECTS.has(dialect.toLowerCase());
}

// Return the exclusive end of a quoted token, or -1 outside a quoted token.
export function skipSqlQuoted(sql, index, backslashEscape = false) {
  const quote = sql[index];
  if (quote === "$") {
    const end = sql.indexOf("$", index + 1);
    if (end === -1) return -1;
    const tag = sql.slice(index, end + 1);
    if (!/^\$(?:[A-Za-z_][A-Za-z0-9_]*)?\$$/.test(tag)) return -1;
    const close = sql.indexOf(tag, end + 1);
    if (close === -1) throw new Error("Unterminated dollar-quoted SQL string");
    return close + tag.length;
  }
  if (quote !== "'" && quote !== '"' && quote !== "`") return -1;
  const escapeString = isEscapeString(sql, index);
  for (let j = index + 1; j < sql.length; j++) {
    if ((backslashEscape || escapeString) && sql[j] === "\\") {
      j++;
    } else if (sql[j] === quote) {
      if (sql[j + 1] !== quote) return j + 1;
      j++;
    }
  }
  throw new Error("Unterminated SQL string or identifier");
}

// PostgreSQL and DuckDB E'...' use escapes even when plain strings do not.
function isEscapeString(sql, index) {
  return sql[index] === "'" && (sql[index - 1] === "E" || sql[index - 1] === "e")
    && !/[\w$]/.test(sql[index - 2] ?? "");
}

// The generic WASM rewriter cannot round-trip embedded apostrophes in E strings.
// Use the equivalent hexadecimal escape in E strings only. Consume each escape
// as a pair so an escaped backslash stays distinct from an escaped apostrophe.
function quoteForWasm(sql, index, end) {
  const quoted = sql.slice(index, end);
  if (!isEscapeString(sql, index)) return quoted;
  const body = quoted.slice(1, -1).replace(/\\.|''/gs, (pair) =>
    pair === "\\'" || pair === "''" ? "\\x27" : pair,
  );
  return "'" + body + "'";
}

export function mapSqlTokens(sql, { formatParam, backslashEscape = false, forWasm = false }) {
  let out = "";
  let i = 0;

  while (i < sql.length) {
    const ch = sql[i];
    const next = sql[i + 1];

    const quotedEnd = skipSqlQuoted(sql, i, backslashEscape);
    if (quotedEnd !== -1) {
      out += forWasm ? quoteForWasm(sql, i, quotedEnd) : sql.slice(i, quotedEnd);
      i = quotedEnd;
      continue;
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
    if (formatParam && ch === "{" && next === "{") {
      const match = /^\{\{\s*(\w+)\s*\}\}/.exec(sql.slice(i));
      if (match) {
        out += formatParam(match[1]);
        i += match[0].length;
        continue;
      }
    }

    out += ch;
    i += 1;
  }

  return out;
}
