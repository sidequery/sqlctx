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

fn duckdb_target(table: &str) -> Result<Box<polyglot_sql::expressions::TableRef>> {
    let invalid = || SqlctxError::Validation(format!("Expected a DuckDB table name: {table}"));
    // Reject a trailing clause or alias instead of silently publishing to
    // the first relation in a more complex FROM expression.
    let tokens = dialects::tokenize(table, DialectType::DuckDB).map_err(|_| invalid())?;
    if !matches!(tokens.len(), 1 | 3 | 5)
        || tokens
            .iter()
            .skip(1)
            .step_by(2)
            .any(|token| token.token_type != polyglot_sql::TokenType::Dot)
    {
        return Err(invalid());
    }
    let Expression::Select(select) =
        dialects::parse(&format!("SELECT * FROM {table}"), DialectType::DuckDB)?
    else {
        return Err(invalid());
    };
    let mut from = select.from.ok_or_else(invalid)?;
    if from.expressions.len() != 1 {
        return Err(invalid());
    }
    match from.expressions.remove(0) {
        Expression::Table(target) if target.alias.is_none() => Ok(target),
        _ => Err(invalid()),
    }
}

#[pyfunction]
fn duckdb_table_parts(table: &str) -> PyResult<(Option<String>, Option<String>, String)> {
    with_semantic_stack(|| {
        let target = duckdb_target(table)?;
        Ok((
            target.catalog.map(|v| v.name),
            target.schema.map(|v| v.name),
            target.name.name,
        ))
    })
    .map_err(invalid)
}

#[pyfunction]
fn duckdb_drop_catalog(table: &str) -> PyResult<String> {
    with_semantic_stack(|| {
        let mut target = duckdb_target(table)?;
        target.catalog = None;
        dialects::configured(DialectType::DuckDB)
            .generate(&Expression::Table(target))
            .map_err(|e| SqlctxError::SqlGeneration(e.to_string()))
    })
    .map_err(invalid)
}

#[pyfunction]
fn rollup_strict_watermark(source: &str, column: &str) -> PyResult<bool> {
    with_semantic_stack(|| Ok(crate::runtime::strict_duckdb_watermark(source, column)))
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

#[pyfunction]
fn rollup_filter_columns(sql: &str) -> PyResult<Vec<String>> {
    with_semantic_stack(|| {
        Ok(core::outer_semantic_column_references(sql)?
            .into_iter()
            .map(|column| column.field)
            .collect())
    })
    .map_err(invalid)
}

#[pyfunction]
fn rollup_bucket_filter(sql: &str, field: &str, grain: &str) -> PyResult<bool> {
    with_semantic_stack(|| {
        Ok(SqlGenerator::rollup_predicate(
            &parse_semantic_expression(sql)?,
            Some((field, grain)),
        ))
    })
    .map_err(invalid)
}

#[pyfunction]
fn rollup_normalized_input(model: &str, sql: &str) -> PyResult<(String, bool)> {
    with_semantic_stack(|| {
        let normalized = core::preaggregation_source_expression(
            &core::Model::new(model, "id"),
            sql,
            None,
            DialectType::DuckDB,
        )?;
        let nonnull =
            SqlGenerator::preaggregation_nonnull_input(&parse_semantic_expression(&normalized)?);
        Ok((normalized, nonnull))
    })
    .map_err(invalid)
}

/// Reject incomplete replacement buckets before modifying the rollup.
#[pyfunction]
fn rollup_replacement_watermark(py: Python<'_>, source: &str, column: &str) -> PyResult<bool> {
    py.detach(|| {
        with_semantic_stack(|| crate::runtime::classify_duckdb_watermark(source, column, true))
    })
    .map_err(invalid)
}

pub(super) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(capture_rollup_plan, m)?)?;
    m.add_function(wrap_pyfunction!(duckdb_table_parts, m)?)?;
    m.add_function(wrap_pyfunction!(duckdb_drop_catalog, m)?)?;
    m.add_function(wrap_pyfunction!(rollup_strict_watermark, m)?)?;
    m.add_function(wrap_pyfunction!(rollup_replacement_watermark, m)?)?;
    m.add_function(wrap_pyfunction!(rollup_bind_source, m)?)?;
    m.add_function(wrap_pyfunction!(rollup_filter_columns, m)?)?;
    m.add_function(wrap_pyfunction!(rollup_bucket_filter, m)?)?;
    m.add_function(wrap_pyfunction!(rollup_normalized_input, m)?)?;
    Ok(())
}
