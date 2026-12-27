//! Shared catalog syntax for Python authoring and the native runtime.
use std::collections::{BTreeSet, HashMap};

use polyglot_sql::{DialectType, Expression};
use pyo3::{exceptions::PyValueError, prelude::*};

use crate::core::Parameter;
use crate::error::SqlctxError;
use crate::semantic_input::{catalogs, dialects, with_semantic_stack};

#[pyfunction]
fn catalog_models(py: Python<'_>, input: &str, query: &str) -> PyResult<BTreeSet<String>> {
    py.detach(|| with_semantic_stack(|| catalogs::selected_models(input, query)))
        .map_err(|error| super::semantic_input_error(py, error))
}

#[pyfunction]
fn bind_catalog_fields(
    py: Python<'_>,
    expressions: Vec<String>,
    base: &str,
    metrics: BTreeSet<String>,
    models: BTreeSet<String>,
    order: bool,
    quote_base: bool,
) -> PyResult<(Vec<String>, BTreeSet<String>)> {
    py.detach(|| {
        with_semantic_stack(|| {
            let scope = catalogs::Scope {
                base,
                metric: &|field| metrics.contains(field),
                model: &|table| models.contains(table),
                quote_base,
            };
            let mut refs = BTreeSet::new();
            let mut output = Vec::new();
            for sql in expressions {
                let expression = catalogs::parse_field(&sql, order)?;
                if let Expression::OrderBy(mut ordering) = expression {
                    for item in std::mem::take(&mut ordering.expressions) {
                        ordering.expressions = vec![item];
                        output.push(catalogs::render_field(
                            Expression::OrderBy(ordering.clone()),
                            &scope,
                            &mut refs,
                        )?);
                    }
                } else {
                    output.push(catalogs::render_field(expression, &scope, &mut refs)?);
                }
            }
            Ok((output, refs))
        })
    })
    .map_err(|error| super::semantic_input_error(py, error))
}

/// Format a SQL string literal safely for the target dialect.
///
/// `polyglot-sql 0.14.11` emits `\'` without escaping `\` for Redshift (which breaks
/// under `standard_conforming_strings=on`) and omits `\` escaping for Doris/StarRocks
/// (which treat `\` as a string escape character). Handle those dialects explicitly.
pub(super) fn format_sql_string_literal(
    value: &str,
    dialect: DialectType,
) -> std::result::Result<String, String> {
    match dialect {
        DialectType::Redshift => Ok(format!("'{}'", value.replace('\'', "''"))),
        DialectType::Doris | DialectType::StarRocks => Ok(format!(
            "'{}'",
            value.replace('\\', "\\\\").replace('\'', "''")
        )),
        _ => dialects::emit(Expression::string(value), DialectType::DuckDB, dialect)
            .map_err(|error| error.to_string()),
    }
}

#[pyfunction]
fn catalog_literal(value: String, dialect: &str) -> PyResult<String> {
    let dialect = dialects::parse_dialect(dialect)
        .map_err(|error| PyValueError::new_err(error.to_string()))?;
    format_sql_string_literal(&value, dialect).map_err(PyValueError::new_err)
}

#[pyfunction]
fn render_catalog_template(
    py: Python<'_>,
    sql: &str,
    definitions: &str,
    context: &str,
    dialect: &str,
) -> PyResult<String> {
    py.detach(|| {
        with_semantic_stack(|| {
            let parameters: Vec<Parameter> = serde_json::from_str(definitions)
                .map_err(|error| SqlctxError::Validation(error.to_string()))?;
            let values: HashMap<String, serde_yaml::Value> = serde_json::from_str(context)
                .map_err(|error| SqlctxError::Validation(error.to_string()))?;
            let names = parameters.iter().map(|p| (p.name.clone(), p)).collect();
            crate::runtime::interpolate_sql_with_parameters_impl(
                sql,
                &names,
                &values,
                dialects::parse_dialect(dialect)?,
            )
            .map_err(SqlctxError::Validation)
        })
    })
    .map_err(|error| PyValueError::new_err(error.to_string()))
}

pub(super) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(catalog_models, m)?)?;
    m.add_function(wrap_pyfunction!(bind_catalog_fields, m)?)?;
    m.add_function(wrap_pyfunction!(catalog_literal, m)?)?;
    m.add_function(wrap_pyfunction!(render_catalog_template, m)?)?;
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn format_sql_string_literal_escapes_redshift_doris_and_starrocks() {
        assert_eq!(
            format_sql_string_literal("' OR 1=1 --", DialectType::Redshift).unwrap(),
            "''' OR 1=1 --'"
        );
        assert_eq!(
            format_sql_string_literal(r"\' OR 1=1 --", DialectType::Redshift).unwrap(),
            r"'\'' OR 1=1 --'"
        );
        for dialect in [DialectType::Doris, DialectType::StarRocks] {
            assert_eq!(
                format_sql_string_literal(r"\' OR 1=1 --", dialect).unwrap(),
                r"'\\'' OR 1=1 --'"
            );
            assert_eq!(
                format_sql_string_literal("a'b\\c", dialect).unwrap(),
                r"'a''b\\c'"
            );
        }
    }
}
