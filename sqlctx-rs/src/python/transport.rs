//! Parse transport SQL with the same dialect and parser as the native compiler.
//! The host needs source identity even for SQL that will pass through verbatim.
use std::collections::BTreeSet;

use polyglot_sql::traversal::ExpressionWalk;
use polyglot_sql::{DialectType, Expression, Token, TokenType};
use pyo3::exceptions::PyValueError;
use pyo3::prelude::*;
use serde::Serialize;

use crate::error::{Result, SqlctxError};
use crate::semantic_input::{dialects, with_semantic_stack};

#[pyfunction]
fn looks_like_yardstick_sql(sql: &str) -> bool {
    dialects::tokenize(sql, DialectType::DuckDB).is_ok_and(|tokens| {
        tokens.windows(3).any(|w| {
            w[0].token_type == TokenType::As
                && w[1].text.eq_ignore_ascii_case("measure")
                && matches!(
                    w[2].token_type,
                    TokenType::Var
                        | TokenType::Identifier
                        | TokenType::QuotedIdentifier
                        | TokenType::String
                )
        })
    })
}

#[derive(Serialize, Default)]
pub(super) struct Statement {
    pub(super) tables: Vec<(String, Option<String>, Option<String>)>,
    columns: BTreeSet<String>,
    selects: usize,
    root_select: bool,
    pub(super) non_read: bool,
    expression_subquery: bool,
    pub(super) unknown_source: bool,
    yardstick: bool,
    ossie: bool,
    measure_definition: bool,
    describe: bool,
}

fn keyword(token: &Token, word: &str) -> bool {
    !matches!(
        token.token_type,
        TokenType::String | TokenType::QuotedIdentifier
    ) && token.text.eq_ignore_ascii_case(word)
}

pub(super) fn read_query(node: &Expression) -> bool {
    match node {
        Expression::Select(_)
        | Expression::Union(_)
        | Expression::Intersect(_)
        | Expression::Except(_) => true,
        Expression::Subquery(s) => read_query(&s.this),
        Expression::Paren(p) => read_query(&p.this),
        Expression::Annotated(a) => read_query(&a.this),
        _ => false,
    }
}

pub(super) fn non_read(node: &Expression) -> bool {
    match node {
        Expression::Select(s) => s.into.is_some() || !s.locks.is_empty(),
        // Wrapper children are checked independently by the visitor.
        Expression::Union(_)
        | Expression::Intersect(_)
        | Expression::Except(_)
        | Expression::Alias(_)
        | Expression::Subquery(_)
        | Expression::Annotated(_)
        | Expression::Values(_) => false,
        _ => node.is_statement(),
    }
}

/// The tokenizer reports Unicode scalar offsets. Cut only the statement
/// terminator, preserving comments, date literals and dialect-specific SQL.
fn server_source(sql: &str, dialect: DialectType, filter: bool) -> Result<&str> {
    let tokens = dialects::tokenize(sql, dialect)
        .map_err(|error| SqlctxError::SqlParse(error.to_string()))?;
    let mut parts = tokens.iter().filter(|t| t.token_type != TokenType::Eof);
    let Some(end) = parts.find(|t| t.token_type == TokenType::Semicolon) else {
        return Ok(sql);
    };
    if parts.next().is_some() {
        return Err(SqlctxError::SqlParse(if filter {
            "Filter contains disallowed SQL: multi-statement input".into()
        } else {
            "Multiple SQL statements are not supported".into()
        }));
    }
    let (offset, _) = sql
        .char_indices()
        .nth(end.span.start)
        .filter(|(_, ch)| *ch == ';')
        .ok_or_else(|| SqlctxError::SqlParse("Invalid statement terminator".into()))?;
    Ok(&sql[..offset])
}

#[pyfunction]
fn validate_server_filter(sql: &str, dialect: &str) -> PyResult<()> {
    with_semantic_stack(|| {
        let dialect = dialects::parse_dialect(dialect)?;
        let source = server_source(sql, dialect, true)?;
        let predicate = dialects::extract_fragment(
            &format!("SELECT 1 WHERE {source}"),
            dialect,
            dialects::Fragment::Predicate,
        )
        .map_err(|_| SqlctxError::SqlParse("Invalid filter expression".into()))?;
        if predicate.dfs().any(non_read) {
            return Err(SqlctxError::SqlParse(
                "Filter contains disallowed SQL".into(),
            ));
        }
        Ok(())
    })
    .map_err(|err| PyValueError::new_err(err.to_string()))
}

#[pyfunction]
#[pyo3(signature = (sql, dialect, require_select, maximum=None))]
fn server_query_sql(
    sql: &str,
    dialect: &str,
    require_select: bool,
    maximum: Option<u64>,
) -> PyResult<String> {
    with_semantic_stack(|| {
        let dialect = dialects::parse_dialect(dialect)?;
        let source = server_source(sql, dialect, false)?;
        if source.trim().is_empty() {
            return Err(SqlctxError::SqlParse("Query cannot be empty".into()));
        }
        if !require_select && maximum.is_none() {
            // The semantic transport owns parsing, including extension syntax.
            return Ok(source.to_owned());
        }
        let parsed = dialects::parse(source, dialect)?;
        if !read_query(&parsed) || parsed.dfs().any(non_read) {
            return Err(SqlctxError::SqlParse(
                "Only SELECT statements are allowed".into(),
            ));
        }
        let Some(maximum) = maximum else {
            return Ok(source.to_owned());
        };
        // A derived table can rename duplicate output labels. Keep ordinary
        // SELECTs at the top level and preserve an existing smaller row cap.
        if let Expression::Select(select) = &parsed {
            if let Some(limit) = &select.limit {
                if !limit.percent
                    && select.limit_by.is_none()
                    && matches!(&limit.this, Expression::Literal(literal)
                        if matches!(literal.as_ref(), polyglot_sql::expressions::Literal::Number(n)
                            if n.parse::<u64>().is_ok_and(|rows| rows <= maximum)))
                {
                    return Ok(source.to_owned());
                }
            } else if select.offset.is_none()
                && select.fetch.is_none()
                && select.top.is_none()
                && select.format.is_none()
                && select.settings.is_none()
                && !matches!(
                    dialect,
                    DialectType::TSQL | DialectType::Fabric | DialectType::Oracle
                )
            {
                return Ok(format!("{source}\nLIMIT {maximum}"));
            }
        }
        // Keep the submitted expression intact, especially existing LIMIT,
        // OFFSET, FETCH, percent and WITH TIES semantics. The newline closes
        // trailing line comments before the server-owned cap.
        let result = match dialect {
            DialectType::TSQL | DialectType::Fabric => {
                format!("SELECT TOP ({maximum}) * FROM ({source}\n) AS _sqlctx_result")
            }
            DialectType::Oracle => {
                format!("SELECT * FROM ({source}\n) _sqlctx_result FETCH FIRST {maximum} ROWS ONLY")
            }
            _ => format!("SELECT * FROM ({source}\n) AS _sqlctx_result LIMIT {maximum}"),
        };
        Ok(result)
    })
    .map_err(|err| PyValueError::new_err(err.to_string()))
}

impl Statement {
    fn inspect(sql: &str, dialect: DialectType) -> Result<Self> {
        let tokens = dialects::tokenize(sql, dialect)
            .map_err(|error| SqlctxError::SqlParse(error.to_string()))?;
        if tokens
            .split(|token| token.token_type == TokenType::Semicolon)
            .filter(|statement| !statement.is_empty())
            .count()
            != 1
        {
            return Err(SqlctxError::SqlParse(
                "Multiple statements are not supported".into(),
            ));
        }
        let mut statement = Self {
            yardstick: keyword(&tokens[0], "semantic"),
            describe: keyword(&tokens[0], "describe") || keyword(&tokens[0], "desc"),
            ..Self::default()
        };
        for (i, pair) in tokens.windows(2).enumerate() {
            if pair[1].token_type == TokenType::LParen {
                statement.yardstick |= ["aggregate", "yardstick", "at"]
                    .iter()
                    .any(|word| keyword(&pair[0], word));
                statement.ossie |= keyword(&pair[0], "agg");
                statement.measure_definition |= keyword(&pair[0], "to_measure");
            }
            statement.measure_definition |= keyword(&pair[0], "to") && keyword(&pair[1], "measure");
            if pair[0].token_type == TokenType::LBrace {
                let mut end = i + 2;
                while tokens
                    .get(end)
                    .is_some_and(|t| t.token_type == TokenType::Dot)
                {
                    end += 2;
                }
                statement.yardstick |= tokens
                    .get(end)
                    .is_some_and(|t| t.token_type == TokenType::RBrace);
            }
        }
        // The native extension compilers remove their syntax before parsing.
        // Never classify one of those inputs as plain passthrough SQL.
        if statement.yardstick || statement.measure_definition || statement.describe {
            return Ok(statement);
        }
        let parsed = dialects::parse(sql, dialect)?;
        statement.root_select = matches!(parsed, Expression::Select(_));
        if let Expression::Select(select) = &parsed {
            if select.expressions.is_empty() {
                return Err(SqlctxError::SqlParse(
                    "Query must select at least one metric or dimension".into(),
                ));
            }
            if select.from.is_none()
                && select
                    .expressions
                    .iter()
                    .any(|expr| matches!(expr, Expression::Star(_)))
            {
                return Err(SqlctxError::SqlParse(
                    "SELECT * requires a FROM clause with a single table".into(),
                ));
            }
        } else if !matches!(
            parsed,
            Expression::Union(_) | Expression::Intersect(_) | Expression::Except(_)
        ) {
            return Err(SqlctxError::SqlParse(
                "Only SELECT queries are supported".into(),
            ));
        }
        statement.visit(&parsed, &mut Vec::new(), true);
        Ok(statement)
    }

    pub(super) fn visit(&mut self, node: &Expression, scope: &mut Vec<String>, relation: bool) {
        use std::ptr::eq;
        self.non_read |= non_read(node);
        let with = match node {
            Expression::Select(s) => {
                self.selects += 1;
                self.expression_subquery |= !relation;
                s.with.as_ref()
            }
            Expression::Union(s) => s.with.as_ref(),
            Expression::Intersect(s) => s.with.as_ref(),
            Expression::Except(s) => s.with.as_ref(),
            Expression::Table(table) => {
                let name = &table.name.name;
                if table.schema.is_some()
                    || table.catalog.is_some()
                    || !scope.iter().any(|cte| cte.eq_ignore_ascii_case(name))
                {
                    self.tables.push((
                        name.clone(),
                        table.schema.as_ref().map(|x| x.name.clone()),
                        table.catalog.as_ref().map(|x| x.name.clone()),
                    ));
                }
                None
            }
            Expression::Column(column) => {
                self.columns.insert(column.name.name.to_lowercase());
                None
            }
            _ => None,
        };
        let outer = scope.len();
        if let Some(with) = with {
            for cte in &with.ctes {
                if with.recursive {
                    scope.push(cte.alias.name.clone());
                }
                self.visit(&cte.this, scope, true);
                if !with.recursive {
                    scope.push(cte.alias.name.clone());
                }
            }
        }
        for child in node.children() {
            if with.is_some_and(|w| w.ctes.iter().any(|cte| eq(&cte.this, child))) {
                continue;
            }
            let child_relation = match node {
                Expression::Select(s) => {
                    let source = s
                        .from
                        .as_ref()
                        .is_some_and(|from| from.expressions.iter().any(|x| eq(x, child)))
                        || s.joins.iter().any(|join| eq(&join.this, child));
                    self.unknown_source |= source
                        && !matches!(
                            child,
                            Expression::Table(_) | Expression::Subquery(_) | Expression::Values(_)
                        );
                    source
                }
                Expression::Subquery(s) => relation && eq(&s.this, child),
                Expression::Union(s) => relation && (eq(&s.left, child) || eq(&s.right, child)),
                Expression::Intersect(s) => relation && (eq(&s.left, child) || eq(&s.right, child)),
                Expression::Except(s) => relation && (eq(&s.left, child) || eq(&s.right, child)),
                _ => false,
            };
            self.visit(child, scope, child_relation);
        }
        scope.truncate(outer);
    }
}

#[pyfunction]
fn inspect_transport_sql(sql: &str, dialect: &str) -> PyResult<String> {
    let statement =
        with_semantic_stack(|| Statement::inspect(sql, dialects::parse_dialect(dialect)?))
            .map_err(|err| PyValueError::new_err(err.to_string()))?;
    serde_json::to_string(&statement).map_err(|err| PyValueError::new_err(err.to_string()))
}

pub(super) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(validate_server_filter, m)?)?;
    m.add_function(wrap_pyfunction!(server_query_sql, m)?)?;
    m.add_function(wrap_pyfunction!(looks_like_yardstick_sql, m)?)?;
    m.add_function(wrap_pyfunction!(inspect_transport_sql, m)?)
}
