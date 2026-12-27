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
fn server_source(sql: &str, dialect: DialectType, filter: bool) -> Result<(&str, Vec<Token>)> {
    let mut tokens = dialects::tokenize(sql, dialect)
        .map_err(|error| SqlctxError::SqlParse(error.to_string()))?;
    if tokens
        .last()
        .is_some_and(|t| t.token_type == TokenType::Eof)
    {
        tokens.pop();
    }
    let Some(index) = tokens
        .iter()
        .position(|t| t.token_type == TokenType::Semicolon)
    else {
        return Ok((sql, tokens));
    };
    if index + 1 != tokens.len() {
        return Err(SqlctxError::SqlParse(if filter {
            "Filter contains disallowed SQL: multi-statement input".into()
        } else {
            "Multiple SQL statements are not supported".into()
        }));
    }
    let (offset, _) = sql
        .char_indices()
        .nth(tokens[index].span.start)
        .filter(|(_, ch)| *ch == ';')
        .ok_or_else(|| SqlctxError::SqlParse("Invalid statement terminator".into()))?;
    tokens.truncate(index);
    Ok((&sql[..offset], tokens))
}

#[pyfunction]
fn validate_server_filter(py: Python<'_>, sql: &str, dialect: &str) -> PyResult<()> {
    py.detach(|| {
        with_semantic_stack(|| {
            let dialect = dialects::parse_dialect(dialect)?;
            let (source, _) = server_source(sql, dialect, true)?;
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
    })
    .map_err(|err| PyValueError::new_err(err.to_string()))
}

/// Avoid a derived table for ordinary pagination. DuckDB renames duplicate
/// output columns in subqueries, changing the Arrow schema sent to clients.
fn cap_query(
    source: &str,
    tokens: &[Token],
    parsed: &Expression,
    dialect: DialectType,
    maximum: u64,
) -> Option<String> {
    use polyglot_sql::expressions::Literal;
    use TokenType as T;

    let unsupported_set_limit = |limit: Option<&Expression>| match limit {
        Some(Expression::Fetch(_)) => true,
        Some(Expression::Limit(l)) => l.percent,
        _ => false,
    };
    let (limit, offset) = match parsed {
        Expression::Select(s)
            if s.limit_by.is_none()
                && s.fetch.is_none()
                && s.top.is_none()
                && s.format.is_none()
                && s.settings.is_none()
                && !s.limit.as_ref().is_some_and(|l| l.percent) =>
        {
            (s.limit.as_ref().map(|l| &l.this), s.offset.is_some())
        }
        // ClickHouse applies a trailing LIMIT to the last set operand only.
        _ if dialect == DialectType::ClickHouse => return None,
        Expression::Union(s) if !unsupported_set_limit(s.limit.as_deref()) => {
            (s.limit.as_deref(), s.offset.is_some())
        }
        Expression::Intersect(s) if !unsupported_set_limit(s.limit.as_deref()) => {
            (s.limit.as_deref(), s.offset.is_some())
        }
        Expression::Except(s) if !unsupported_set_limit(s.limit.as_deref()) => {
            (s.limit.as_deref(), s.offset.is_some())
        }
        _ => return None,
    };
    if limit.is_none() && !offset {
        return Some(format!("{source}\nLIMIT {maximum}"));
    }

    // Edit only an unambiguous top-level clause. Keep the original quoting,
    // comments, nested row limits and dialect-specific syntax intact.
    let mut depth = 0usize;
    let mut limit_at = None;
    let mut offset_at = None;
    for (i, token) in tokens.iter().enumerate() {
        match token.token_type {
            T::LParen => depth += 1,
            T::RParen => depth = depth.checked_sub(1)?,
            T::Limit if depth == 0 => limit_at = Some(i),
            T::Offset if depth == 0 => offset_at = Some(i),
            _ => {}
        }
    }
    let byte = |token: &Token| source.char_indices().nth(token.span.start).map(|(i, _)| i);
    let Some(limit) = limit else {
        let start = byte(&tokens[offset_at?])?;
        return Some(format!(
            "{}LIMIT {maximum} {}",
            &source[..start],
            &source[start..]
        ));
    };
    let count = match limit {
        Expression::Limit(l) if !l.percent => &l.this,
        other => other,
    };
    let Literal::Number(n) = crate::core::literal(count)? else {
        return None;
    };
    if n.parse::<u64>().ok()? <= maximum {
        return Some(source.to_owned());
    }
    let index = limit_at? + 1;
    let token = tokens.get(index)?;
    if token.token_type != T::Number
        || token.text != *n
        || tokens
            .get(index + 1)
            .is_some_and(|t| t.token_type != T::Offset)
    {
        return None;
    }
    let start = byte(token)?;
    let rest = source[start..].strip_prefix(n.as_str())?;
    Some(format!("{}{maximum}{rest}", &source[..start]))
}

#[pyfunction]
#[pyo3(signature = (sql, dialect, require_select, maximum=None))]
fn server_query_sql(
    py: Python<'_>,
    sql: &str,
    dialect: &str,
    require_select: bool,
    maximum: Option<u64>,
) -> PyResult<String> {
    py.detach(|| {
        with_semantic_stack(|| {
            let dialect = dialects::parse_dialect(dialect)?;
            let (source, tokens) = server_source(sql, dialect, false)?;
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
            if !matches!(
                dialect,
                DialectType::TSQL | DialectType::Fabric | DialectType::Oracle
            ) {
                if let Some(capped) = cap_query(source, &tokens, &parsed, dialect, maximum) {
                    return Ok(capped);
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
                    format!(
                        "SELECT * FROM ({source}\n) _sqlctx_result FETCH FIRST {maximum} ROWS ONLY"
                    )
                }
                _ => format!("SELECT * FROM ({source}\n) AS _sqlctx_result LIMIT {maximum}"),
            };
            Ok(result)
        })
    })
    .map_err(|err| PyValueError::new_err(err.to_string()))
}

impl Statement {
    fn inspect(sql: &str, dialect: DialectType) -> Result<Self> {
        let mut tokens = dialects::tokenize(sql, dialect)
            .map_err(|error| SqlctxError::SqlParse(error.to_string()))?;
        if tokens
            .last()
            .is_some_and(|t| t.token_type == TokenType::Eof)
        {
            tokens.pop();
        }
        // Inspect the sole non-empty statement, including after a leading terminator.
        let mut statements = tokens
            .split(|token| token.token_type == TokenType::Semicolon)
            .filter(|statement| !statement.is_empty());
        let (Some(stmt_tokens), None) = (statements.next(), statements.next()) else {
            return Err(SqlctxError::SqlParse(
                "Multiple statements are not supported".into(),
            ));
        };
        let mut statement = Self {
            yardstick: keyword(&stmt_tokens[0], "semantic"),
            describe: keyword(&stmt_tokens[0], "describe") || keyword(&stmt_tokens[0], "desc"),
            ..Self::default()
        };
        for (i, pair) in stmt_tokens.windows(2).enumerate() {
            if pair[1].token_type == TokenType::LParen {
                statement.yardstick |= crate::sql::rewriter::MEASURE_TABLE_FUNCTIONS
                    .iter()
                    .chain(["aggregate", "at"].iter())
                    .any(|word| keyword(&pair[0], word));
                statement.ossie |= keyword(&pair[0], "agg");
                statement.measure_definition |= keyword(&pair[0], "to_measure");
            }
            statement.measure_definition |= keyword(&pair[0], "to") && keyword(&pair[1], "measure");
            if pair[0].token_type == TokenType::LBrace {
                let mut end = i + 2;
                while stmt_tokens
                    .get(end)
                    .is_some_and(|t| t.token_type == TokenType::Dot)
                {
                    end += 2;
                }
                statement.yardstick |= stmt_tokens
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
        if statement.tables.is_empty() && !is_safe_table_free_query(&parsed) {
            statement.unknown_source = true;
        }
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
                    self.unknown_source |=
                        source && !matches!(child, Expression::Table(_) | Expression::Subquery(_));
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

fn is_allowed_table_free_function(name: &str) -> bool {
    matches!(
        name.to_ascii_lowercase().as_str(),
        "version"
            | "current_database"
            | "current_schema"
            | "current_schemas"
            | "current_user"
            | "current_catalog"
            | "current_date"
            | "current_time"
            | "current_timestamp"
            | "now"
            | "lower"
            | "upper"
            | "coalesce"
            | "nullif"
            | "ifnull"
            | "nvl"
            | "abs"
            | "round"
            | "ceil"
            | "ceiling"
            | "floor"
            | "length"
            | "char_length"
            | "character_length"
            | "substring"
            | "substr"
            | "trim"
            | "ltrim"
            | "rtrim"
            | "concat"
            | "concat_ws"
            | "replace"
            | "left"
            | "right"
            | "reverse"
            | "date_trunc"
            | "extract"
            | "year"
            | "month"
            | "day"
            | "hour"
            | "minute"
            | "second"
            | "greatest"
            | "least"
            | "typeof"
            | "pg_typeof"
    )
}

fn is_safe_table_free_query(node: &Expression) -> bool {
    match node {
        Expression::Select(s) => {
            s.with.is_none()
                && s.from.is_none()
                && s.joins.is_empty()
                && s.into.is_none()
                && s.locks.is_empty()
                && s.lateral_views.is_empty()
                && node.children().into_iter().all(is_safe_table_free_expr)
        }
        Expression::Union(s) => {
            s.with.is_none()
                && is_safe_table_free_query(&s.left)
                && is_safe_table_free_query(&s.right)
                && s.limit.as_deref().is_none_or(is_safe_table_free_expr)
                && s.offset.as_deref().is_none_or(is_safe_table_free_expr)
        }
        Expression::Intersect(s) => {
            s.with.is_none()
                && is_safe_table_free_query(&s.left)
                && is_safe_table_free_query(&s.right)
                && s.limit.as_deref().is_none_or(is_safe_table_free_expr)
                && s.offset.as_deref().is_none_or(is_safe_table_free_expr)
        }
        Expression::Except(s) => {
            s.with.is_none()
                && is_safe_table_free_query(&s.left)
                && is_safe_table_free_query(&s.right)
                && s.limit.as_deref().is_none_or(is_safe_table_free_expr)
                && s.offset.as_deref().is_none_or(is_safe_table_free_expr)
        }
        Expression::Subquery(s) => {
            is_safe_table_free_query(&s.this)
                && s.order_by.as_ref().is_none_or(|o| {
                    o.expressions
                        .iter()
                        .all(|ord| is_safe_table_free_expr(&ord.this))
                })
                && s.limit
                    .as_ref()
                    .is_none_or(|l| is_safe_table_free_expr(&l.this))
                && s.offset
                    .as_ref()
                    .is_none_or(|o| is_safe_table_free_expr(&o.this))
        }
        Expression::Paren(p) => is_safe_table_free_query(&p.this),
        Expression::Annotated(a) => is_safe_table_free_query(&a.this),
        _ => false,
    }
}

fn is_safe_table_free_expr(node: &Expression) -> bool {
    match node {
        Expression::Literal(_)
        | Expression::Boolean(_)
        | Expression::Null(_)
        | Expression::Identifier(_)
        | Expression::DataType(_)
        | Expression::CurrentDate(_)
        | Expression::CurrentTime(_)
        | Expression::CurrentTimestamp(_)
        | Expression::CurrentUser(_)
        | Expression::CurrentSchema(_) => true,
        Expression::Function(func) => {
            let allowed_qualifier = func.qualified_name.is_empty()
                || (func.qualified_name.len() == 1
                    && func.qualified_name[0]
                        .name
                        .eq_ignore_ascii_case("pg_catalog")
                    && func.name.eq_ignore_ascii_case("version"));
            allowed_qualifier
                && is_allowed_table_free_function(&func.name)
                && func.args.iter().all(is_safe_table_free_expr)
        }
        Expression::Anonymous(anon) => {
            is_allowed_table_free_function(anon.this.get_name())
                && anon.expressions.iter().all(is_safe_table_free_expr)
        }
        Expression::MethodCall(method) => {
            let pg_catalog_prefix = match &method.this {
                Expression::Identifier(id) => id.name.eq_ignore_ascii_case("pg_catalog"),
                Expression::Column(col) => {
                    col.table.is_none() && col.name.name.eq_ignore_ascii_case("pg_catalog")
                }
                _ => false,
            };
            pg_catalog_prefix
                && method.method.name.eq_ignore_ascii_case("version")
                && method.args.is_empty()
        }
        Expression::Alias(_)
        | Expression::Paren(_)
        | Expression::Annotated(_)
        | Expression::Cast(_)
        | Expression::TryCast(_)
        | Expression::SafeCast(_)
        | Expression::Where(_)
        | Expression::Having(_)
        | Expression::OrderBy(_)
        | Expression::Ordered(_)
        | Expression::Limit(_)
        | Expression::Offset(_)
        | Expression::Case(_)
        | Expression::Add(_)
        | Expression::Sub(_)
        | Expression::Mul(_)
        | Expression::Div(_)
        | Expression::Mod(_)
        | Expression::Neg(_)
        | Expression::Not(_)
        | Expression::And(_)
        | Expression::Or(_)
        | Expression::Eq(_)
        | Expression::Neq(_)
        | Expression::Lt(_)
        | Expression::Lte(_)
        | Expression::Gt(_)
        | Expression::Gte(_)
        | Expression::Is(_)
        | Expression::Between(_)
        | Expression::In(_)
        | Expression::Like(_)
        | Expression::ILike(_)
        | Expression::Concat(_)
        | Expression::DPipe(_)
        | Expression::BitwiseAnd(_)
        | Expression::BitwiseOr(_)
        | Expression::BitwiseXor(_)
        | Expression::Coalesce(_)
        | Expression::NullIf(_)
        | Expression::Abs(_)
        | Expression::Round(_)
        | Expression::Ceil(_)
        | Expression::Floor(_)
        | Expression::Lower(_)
        | Expression::Upper(_)
        | Expression::Length(_)
        | Expression::Substring(_)
        | Expression::Trim(_)
        | Expression::Replace(_)
        | Expression::Left(_)
        | Expression::Right(_)
        | Expression::Reverse(_)
        | Expression::DateTrunc(_)
        | Expression::Extract(_)
        | Expression::Year(_)
        | Expression::Month(_)
        | Expression::Day(_)
        | Expression::Greatest(_)
        | Expression::Least(_)
        | Expression::Interval(_)
        | Expression::Tuple(_)
        | Expression::Array(_) => node.children().into_iter().all(is_safe_table_free_expr),
        _ => false,
    }
}

#[pyfunction]
fn inspect_transport_sql(py: Python<'_>, sql: &str, dialect: &str) -> PyResult<String> {
    let statement = py
        .detach(|| {
            with_semantic_stack(|| Statement::inspect(sql, dialects::parse_dialect(dialect)?))
        })
        .map_err(|err| PyValueError::new_err(err.to_string()))?;
    serde_json::to_string(&statement).map_err(|err| PyValueError::new_err(err.to_string()))
}

pub(super) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(validate_server_filter, m)?)?;
    m.add_function(wrap_pyfunction!(server_query_sql, m)?)?;
    m.add_function(wrap_pyfunction!(looks_like_yardstick_sql, m)?)?;
    m.add_function(wrap_pyfunction!(inspect_transport_sql, m)?)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn table_free_passthrough_allows_constants_and_rejects_dangerous_functions_and_ctes() {
        for safe_sql in [
            "SELECT 1",
            "SELECT 1 AS n",
            "SELECT 1 AS n UNION SELECT 2 AS n",
            "SELECT current_database()",
            "SELECT pg_catalog.version()",
            "SELECT LOWER('ABC')",
            "SELECT CAST('2024-01-01' AS DATE)",
            "SELECT CASE WHEN 1 = 1 THEN 'ok' ELSE 'no' END",
        ] {
            let stmt = Statement::inspect(safe_sql, DialectType::DuckDB).unwrap();
            assert!(
                !stmt.unknown_source,
                "expected safe passthrough for: {safe_sql}"
            );
        }

        for unsafe_sql in [
            "SELECT getenv('SQLCTX_API_AUTH_TOKEN')",
            "SELECT pg_read_file('/etc/passwd')",
            "SELECT query_to_xml('SELECT 1', true, true, '')",
            "SELECT readfile('/etc/passwd')",
            "SELECT current_setting('ssl_key_file')",
            "WITH c AS (SELECT pg_read_file('/etc/passwd')) SELECT * FROM c",
            "SELECT * FROM (VALUES (pg_read_file('/etc/passwd'))) t(x)",
            "SELECT * FROM read_csv('/etc/passwd')",
        ] {
            let stmt = Statement::inspect(unsafe_sql, DialectType::DuckDB).unwrap();
            assert!(
                stmt.unknown_source,
                "expected unknown_source=true to block: {unsafe_sql}"
            );
        }

        // Bare VALUES is rejected outright by Statement::inspect.
        assert!(
            Statement::inspect("VALUES (pg_read_file('/etc/passwd'))", DialectType::DuckDB)
                .is_err()
        );
    }

    #[test]
    fn leading_semicolon_does_not_hide_describe_or_yardstick() {
        let stmt = Statement::inspect("; DESCRIBE orders", DialectType::DuckDB).unwrap();
        assert!(stmt.describe);
    }
}
