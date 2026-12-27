//! Native planner observations and SQL operations for materialized rollups.

use polyglot_sql::{DialectType, Expression};
use pyo3::exceptions::PyValueError;
use pyo3::prelude::*;

use crate::core::{self, parse_semantic_expression};
use crate::error::{Result, SqlctxError};
use crate::semantic_input::{dialects, with_semantic_stack};
use crate::sql::SqlGenerator;

fn invalid(error: impl ToString) -> PyErr {
    PyValueError::new_err(error.to_string())
}

// Capture the very same compilation as SemanticLayer.compile, including
// request limits, segment binding and the layer's clock. Never re-plan.
#[pyfunction]
fn capture_rollup_plan(compile: &Bound<'_, PyAny>) -> PyResult<(String, String)> {
    let (sql, events) = crate::sql::explain::capture(|| Ok(compile.call0())).map_err(invalid)?;
    Ok((
        sql?.extract()?,
        serde_json::to_string(&events).map_err(invalid)?,
    ))
}

pub(super) fn duckdb_target(table: &str) -> Result<Box<polyglot_sql::expressions::TableRef>> {
    let invalid = || SqlctxError::Validation(format!("Expected a DuckDB table name: {table}"));
    // Reject a trailing clause or alias instead of silently publishing to
    // the first relation in a more complex FROM expression.
    let mut tokens = dialects::tokenize(table, DialectType::DuckDB).map_err(|_| invalid())?;
    if tokens
        .last()
        .is_some_and(|t| t.token_type == polyglot_sql::TokenType::Eof)
    {
        tokens.pop();
    }
    if !matches!(tokens.len(), 1 | 3 | 5)
        || tokens
            .iter()
            .skip(1)
            .step_by(2)
            .any(|token| token.token_type != polyglot_sql::TokenType::Dot)
    {
        return Err(invalid());
    }
    let Expression::Select(mut select) =
        dialects::parse(&format!("SELECT * FROM {table}"), DialectType::DuckDB)?
    else {
        return Err(invalid());
    };
    let mut from = select.from.take().ok_or_else(invalid)?;
    select.expressions.clear();
    select.leading_comments.clear();
    select.post_select_comments.clear();
    if *select != polyglot_sql::expressions::Select::new() {
        return Err(invalid());
    }
    if from.expressions.len() != 1 {
        return Err(invalid());
    }
    match from.expressions.remove(0) {
        Expression::Table(target) if target.alias.is_none() => Ok(target),
        _ => Err(invalid()),
    }
}

#[pyfunction]
fn duckdb_table_parts(
    py: Python<'_>,
    table: &str,
) -> PyResult<(Option<String>, Option<String>, String)> {
    py.detach(|| {
        with_semantic_stack(|| {
            let target = duckdb_target(table)?;
            Ok((
                target.catalog.map(|v| v.name),
                target.schema.map(|v| v.name),
                target.name.name,
            ))
        })
    })
    .map_err(invalid)
}

#[pyfunction]
fn duckdb_drop_catalog(py: Python<'_>, table: &str) -> PyResult<String> {
    py.detach(|| {
        with_semantic_stack(|| {
            let mut target = duckdb_target(table)?;
            target.catalog = None;
            dialects::configured(DialectType::DuckDB)
                .generate(&Expression::Table(target))
                .map_err(|e| SqlctxError::SqlGeneration(e.to_string()))
        })
    })
    .map_err(invalid)
}

#[pyfunction]
fn rollup_strict_watermark(py: Python<'_>, source: &str, column: &str) -> PyResult<bool> {
    py.detach(|| {
        with_semantic_stack(|| Ok(crate::runtime::strict_duckdb_watermark(source, column)))
    })
    .map_err(invalid)
}

#[pyfunction]
fn rollup_bind_source(sql: &str, owner: &str, table_source: bool) -> PyResult<String> {
    let mut marker = "__sqlctx_source".to_owned();
    while sql.contains(&marker) {
        marker.push('_');
    }
    let bound = core::replace_model_placeholder(sql, Some(&marker)).map_err(invalid)?;
    let qualified = if table_source {
        bound.replace(&format!("{marker}."), "")
    } else {
        bound
    };
    Ok(qualified.replace(&marker, owner))
}

// Preserve the supported single-column lookup form. All other subqueries
// need binding information that the rollup matcher does not have.
fn simple_membership_lookup(predicate: &Expression) -> bool {
    let Expression::In(set) = predicate else {
        return false;
    };
    let (Expression::Column(outer), Some(Expression::Select(query))) = (&set.this, &set.query)
    else {
        return false;
    };
    let [Expression::Column(inner)] = query.expressions.as_slice() else {
        return false;
    };
    if inner.table.is_some() || inner.name.name != outer.name.name {
        return false;
    }
    let mut select = query.as_ref().clone();
    let Some(from) = select.from.take() else {
        return false;
    };
    select.expressions.clear();
    matches!(from.expressions.as_slice(), [Expression::Table(_)])
        && select == polyglot_sql::expressions::Select::new()
}

#[pyfunction]
fn rollup_filter_columns(py: Python<'_>, sql: &str) -> PyResult<Vec<String>> {
    py.detach(|| with_semantic_stack(|| checked_filter_columns(sql)))
        .map_err(invalid)
}

fn checked_filter_columns(sql: &str) -> Result<Vec<String>> {
    use polyglot_sql::traversal::ExpressionWalk;
    let parsed = parse_semantic_expression(sql)?;
    if !simple_membership_lookup(&parsed)
        && parsed.dfs().any(|node| {
            matches!(
                node,
                Expression::Select(_)
                    | Expression::Subquery(_)
                    | Expression::Union(_)
                    | Expression::Intersect(_)
                    | Expression::Except(_)
            )
        })
    {
        return Err(SqlctxError::Validation(
            "Subquery predicates cannot be matched to rollups".into(),
        ));
    }
    Ok(core::outer_semantic_column_references(sql)?
        .into_iter()
        .map(|column| column.field)
        .collect())
}

#[pyfunction]
fn rollup_bucket_filter(py: Python<'_>, sql: &str, field: &str, grain: &str) -> PyResult<bool> {
    py.detach(|| {
        with_semantic_stack(|| {
            Ok(SqlGenerator::rollup_predicate(
                &parse_semantic_expression(sql)?,
                Some((field, grain)),
            ))
        })
    })
    .map_err(invalid)
}

#[pyfunction]
fn rollup_normalized_input(py: Python<'_>, model: &str, sql: &str) -> PyResult<(String, bool)> {
    py.detach(|| {
        with_semantic_stack(|| {
            let normalized = core::preaggregation_source_expression(
                &core::Model::new(model, "id"),
                sql,
                None,
                DialectType::DuckDB,
            )?;
            let nonnull = SqlGenerator::preaggregation_nonnull_input(&parse_semantic_expression(
                &normalized,
            )?);
            Ok((normalized, nonnull))
        })
    })
    .map_err(invalid)
}

pub(super) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(capture_rollup_plan, m)?)?;
    m.add_function(wrap_pyfunction!(duckdb_table_parts, m)?)?;
    m.add_function(wrap_pyfunction!(duckdb_drop_catalog, m)?)?;
    m.add_function(wrap_pyfunction!(rollup_strict_watermark, m)?)?;
    m.add_function(wrap_pyfunction!(rollup_bind_source, m)?)?;
    m.add_function(wrap_pyfunction!(rollup_filter_columns, m)?)?;
    m.add_function(wrap_pyfunction!(rollup_bucket_filter, m)?)?;
    m.add_function(wrap_pyfunction!(rollup_normalized_input, m)?)?;
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn rollup_filter_keeps_outer_columns_and_rejects_unsupported_subqueries() {
        let columns = with_semantic_stack(|| {
            checked_filter_columns("status IN (SELECT status FROM allowed_statuses)")
        })
        .unwrap();
        assert_eq!(columns, vec!["status"]);
        for predicate in [
            "sku = (SELECT max(sku) FROM catalog)",
            "status IN (SELECT status FROM allowed_statuses WHERE id = orders.id)",
        ] {
            assert!(with_semantic_stack(|| checked_filter_columns(predicate)).is_err());
        }
    }
}
