//! Native parser hooks used while constructing declarations, before a graph exists.

use polyglot_sql::traversal::{is_aggregate, ExpressionWalk};
use polyglot_sql::Expression;
use pyo3::prelude::*;

use crate::runtime::MetricAggregation;
use crate::semantic_input::{dialects, with_semantic_stack};

/// Return the inferred aggregation and scalar input. A missing aggregation
/// inside a result marks an opaque complete aggregate rather than a formula.
#[pyfunction]
fn infer_metric_aggregation(sql: &str) -> Option<(Option<&'static str>, Option<String>)> {
    match crate::runtime::infer_metric_aggregation(sql)? {
        MetricAggregation::Simple(name, input) => Some((Some(name), input)),
        MetricAggregation::Complete => Some((None, None)),
    }
}

#[pyfunction]
fn metric_column_references(py: Python<'_>, sql: &str) -> Vec<(Option<String>, String)> {
    py.detach(|| {
        with_semantic_stack(|| {
            Ok(crate::core::semantic_column_references(sql)?
                .into_iter()
                .map(|column| (column.model, column.field))
                .collect())
        })
        .unwrap_or_default()
    })
}

#[pyfunction]
fn sql_has_aggregate(py: Python<'_>, sql: &str, dialect: &str) -> PyResult<Option<bool>> {
    let source = dialects::parse_dialect(dialect).map_err(|_| {
        pyo3::exceptions::PyValueError::new_err(format!("Unknown dialect '{dialect}'"))
    })?;
    Ok(py.detach(|| {
        with_semantic_stack(|| {
            let expression = dialects::extract_fragment(
                &format!("SELECT {sql}"),
                source,
                dialects::Fragment::Scalar,
            )?;
            Ok(expression.contains(|node| {
                is_aggregate(node)
                    // SQLGlot classifies these analytic functions as AggFunc.
                    // Match the function itself, since OVER also wraps ROW_NUMBER
                    // and arbitrary scalar calls that aren't valid measures.
                    || matches!(
                        node,
                        Expression::WithinGroup(_)
                            | Expression::Rank(_)
                            | Expression::DenseRank(_)
                            | Expression::PercentRank(_)
                            | Expression::CumeDist(_)
                            | Expression::NTile(_)
                            | Expression::Lag(_)
                            | Expression::Lead(_)
                            | Expression::FirstValue(_)
                            | Expression::LastValue(_)
                            | Expression::NthValue(_)
                    )
                    || matches!(node, Expression::Function(f) if !f.quoted && matches!(
                        f.name.to_ascii_lowercase().as_str(),
                        "entropy" | "geometric_mean" | "kurtosis" | "list" | "mode" | "product"
                            | "skewness" | "variance_pop" | "weighted_avg"
                    ))
            }))
        })
        .ok()
    }))
}

pub(super) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(infer_metric_aggregation, m)?)?;
    m.add_function(wrap_pyfunction!(metric_column_references, m)?)?;
    m.add_function(wrap_pyfunction!(sql_has_aggregate, m)?)?;
    Ok(())
}
