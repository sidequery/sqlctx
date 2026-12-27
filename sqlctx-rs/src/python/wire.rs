//! SQL metadata used by the PostgreSQL wire handler. The Python server owns
//! session settings and the catalog, while Polyglot owns SQL syntax.

use polyglot_sql::expressions::{Cast, DataType, ExplainTarget};
use polyglot_sql::traversal::ExpressionWalk;
use polyglot_sql::{DialectType, Expression, TokenType as T};
use pyo3::{exceptions::PyValueError, prelude::*};
use serde::Serialize;

use super::transport::{non_read, read_query, Statement};
use crate::error::SqlctxError;
use crate::semantic_input::{dialects, with_semantic_stack};

type WireToken = (&'static str, String, usize, usize);

/// Spans are Unicode character offsets, directly usable in Python slices.
#[pyfunction]
fn wire_tokens(sql: &str, dialect: &str) -> PyResult<Vec<WireToken>> {
    let source =
        dialects::parse_dialect(dialect).map_err(|e| PyValueError::new_err(e.to_string()))?;
    let tokens =
        dialects::tokenize(sql, source).map_err(|e| PyValueError::new_err(e.to_string()))?;
    Ok(tokens
        .into_iter()
        .filter_map(|t| {
            let kind = match t.token_type {
                T::Eof | T::BlockComment | T::LineComment => return None,
                T::Parameter => "parameter",
                T::Semicolon => "semicolon",
                T::Dot => "dot",
                T::LParen => "l_paren",
                T::As => "alias",
                T::Identifier | T::QuotedIdentifier | T::Var => "identifier",
                _ => "other",
            };
            Some((kind, t.text, t.span.start, t.span.end))
        })
        .collect())
}

fn wire_cast_sql(
    value: String,
    target: &str,
    dialect: &str,
) -> std::result::Result<String, String> {
    let dialect = dialects::parse_dialect(dialect).map_err(|e| e.to_string())?;
    let to = match target {
        "date" => DataType::Date,
        "double" => DataType::Double {
            precision: None,
            scale: None,
        },
        // BigQuery distinguishes local wall time from instants. Spark and
        // Databricks accept offset-bearing strings through TIMESTAMP. T-SQL
        // preserves offsets only via DATETIMEOFFSET.
        "timestamp" if dialect == DialectType::BigQuery => DataType::Custom {
            name: "DATETIME".into(),
        },
        "timestamptz" if dialect == DialectType::TSQL => DataType::Custom {
            name: "DATETIMEOFFSET".into(),
        },
        "timestamp" | "timestamptz" => DataType::Timestamp {
            precision: None,
            timezone: target == "timestamptz"
                && !matches!(dialect, DialectType::Spark | DialectType::Databricks),
        },
        _ => return Err("Unsupported wire parameter type".into()),
    };
    if matches!(
        dialect,
        DialectType::Redshift | DialectType::Doris | DialectType::StarRocks
    ) {
        let literal = super::consumption::format_sql_string_literal(&value, dialect)?;
        let cast_template = Expression::Cast(Box::new(Cast {
            this: Expression::null(),
            to,
            trailing_comments: vec![],
            double_colon_syntax: false,
            format: None,
            default: None,
            inferred_type: None,
        }));
        let rendered = dialects::emit(cast_template, DialectType::DuckDB, dialect)
            .map_err(|e| e.to_string())?;
        if let Some(rest) = rendered.strip_prefix("CAST(NULL AS ") {
            return Ok(format!("CAST({literal} AS {rest}"));
        }
        return Err("Unexpected wire cast template rendering".into());
    }
    let cast = Expression::Cast(Box::new(Cast {
        this: Expression::string(value),
        to,
        trailing_comments: vec![],
        double_colon_syntax: false,
        format: None,
        default: None,
        inferred_type: None,
    }));
    dialects::emit(cast, DialectType::DuckDB, dialect).map_err(|e| e.to_string())
}

#[pyfunction]
fn wire_cast(value: String, target: &str, dialect: &str) -> PyResult<String> {
    wire_cast_sql(value, target, dialect).map_err(PyValueError::new_err)
}

fn function(node: &Expression) -> Option<String> {
    let name = match node {
        Expression::Function(_) | Expression::AggregateFunction(_) => node.get_name(),
        Expression::MethodCall(method) => &method.method.name,
        Expression::Anonymous(call) => call.this.get_name(),
        Expression::CurrentSchema(_)
        | Expression::CurrentSchemas(_)
        | Expression::CurrentUser(_)
        | Expression::SessionUser(_)
        | Expression::Version(_) => node.variant_name(),
        _ => return None,
    };
    Some(name.rsplit('.').next()?.trim_matches('"').to_lowercase())
}

#[derive(Serialize, Default)]
struct WireStatement {
    read: bool,
    catalog_candidate: bool,
    tables: Vec<(String, Option<String>, Option<String>)>,
    functions: Vec<String>,
    labels: Vec<Option<String>>,
}

fn inspect(parsed: &Expression) -> WireStatement {
    let mut result = WireStatement::default();
    if !read_query(parsed) {
        result.read = match parsed {
            Expression::Explain(explain) => matches!(&explain.target,
                ExplainTarget::Statement(query) if read_query(query) && !query.dfs().any(non_read)),
            Expression::Values(_)
            | Expression::Describe(_)
            | Expression::Show(_)
            | Expression::Summarize(_) => !parsed.dfs().skip(1).any(non_read),
            _ => false,
        };
        return result;
    }
    let mut statement = Statement::default();
    statement.visit(parsed, &mut Vec::new(), true);
    result.read = !statement.non_read;
    if !result.read {
        return result;
    }
    // The catalog can answer pg_* table functions, but never route arbitrary
    // FROM functions to it just because a session function was projected.
    if statement.unknown_source {
        for node in parsed.dfs() {
            if let Expression::Select(s) = node {
                let sources = s
                    .from
                    .iter()
                    .flat_map(|f| f.expressions.iter())
                    .chain(s.joins.iter().map(|j| &j.this));
                for source in sources {
                    if matches!(
                        source,
                        Expression::Table(_) | Expression::Subquery(_) | Expression::Values(_)
                    ) {
                        continue;
                    }
                    let call = match source {
                        Expression::Alias(alias) => &alias.this,
                        _ => source,
                    };
                    if !function(call).is_some_and(|name| name.starts_with("pg_")) {
                        return result;
                    }
                }
            }
        }
    }
    result.catalog_candidate = true;
    result.tables = statement.tables;
    result.functions = parsed.dfs().filter_map(function).collect();
    if let Expression::Select(s) = parsed {
        result.labels = s.expressions.iter().map(function).collect();
    }
    result
}

#[pyfunction]
fn inspect_wire_sql(py: Python<'_>, sql: &str, dialect: &str) -> PyResult<String> {
    let info = py
        .detach(|| {
            with_semantic_stack(|| {
                let parsed = dialects::parse(sql, dialects::parse_dialect(dialect)?)?;
                if !parsed.is_statement() && !read_query(&parsed) {
                    return Err(SqlctxError::SqlParse(
                        "Syntax error or unsupported statement".into(),
                    ));
                }
                Ok(inspect(&parsed))
            })
        })
        .map_err(|e| PyValueError::new_err(e.to_string()))?;
    serde_json::to_string(&info).map_err(|e| PyValueError::new_err(e.to_string()))
}

pub(super) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(wire_tokens, m)?)?;
    m.add_function(wrap_pyfunction!(wire_cast, m)?)?;
    m.add_function(wrap_pyfunction!(inspect_wire_sql, m)?)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn wire_cast_tsql_timestamptz_uses_datetimeoffset() {
        let sql = wire_cast_sql("2024-01-01T12:00:00+02:00".into(), "timestamptz", "tsql").unwrap();
        assert!(sql.contains("DATETIMEOFFSET"), "{sql}");
    }

    #[test]
    fn wire_cast_escapes_redshift_doris_and_starrocks_literals() {
        let redshift = wire_cast_sql("' OR 1=1 --".into(), "date", "redshift").unwrap();
        assert!(
            redshift.starts_with("CAST(''' OR 1=1 --' AS "),
            "{redshift}"
        );
        let doris = wire_cast_sql(r"\' OR 1=1 --".into(), "date", "doris").unwrap();
        assert!(doris.starts_with(r"CAST('\\'' OR 1=1 --' AS "), "{doris}");
        let starrocks = wire_cast_sql(r"\' OR 1=1 --".into(), "date", "starrocks").unwrap();
        assert!(
            starrocks.starts_with(r"CAST('\\'' OR 1=1 --' AS "),
            "{starrocks}"
        );
    }
}
