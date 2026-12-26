//! Source-aware corrections for date expressions emitted by polyglot-sql.

use std::cell::Cell;

use polyglot_sql::expressions::Function;
use polyglot_sql::{DialectType, Expression};

use crate::error::{Result, SqlctxError};

/// Repair Snowflake DATEDIFF after the complete library transpile pipeline.
/// The source parser stores (end, start), but DuckDB's generic generator emits
/// that order unchanged and leaves the unit unquoted. Restrict this correction
/// to that exact generated shape; canonical quoted-unit calls are untouched.
pub(super) fn normalize_transpiled(
    sql: &str,
    source: DialectType,
    target: DialectType,
) -> Result<String> {
    if source == DialectType::DuckDB
        || target != DialectType::DuckDB
        || !sql
            .as_bytes()
            .windows(b"DATEDIFF".len())
            .any(|name| name.eq_ignore_ascii_case(b"DATEDIFF"))
    {
        return Ok(sql.to_owned());
    }
    let expression = super::dialects::parse(sql, target)?;
    let changed = Cell::new(false);
    let expression = polyglot_sql::traversal::transform_all(expression, &|node| {
        let Expression::Function(mut function) = node else {
            return Ok(node);
        };
        if function.name.eq_ignore_ascii_case("DATEDIFF") && function.args.len() == 3 {
            if let Some(unit) = generated_unit(&function.args[0]) {
                function.args.swap(1, 2);
                function.name = "DATE_DIFF".into();
                if source == DialectType::Snowflake && unit == "week" {
                    // Snowflake's default WEEK_START=0 (also 1) counts Monday
                    // boundaries. DuckDB counts complete seven-day spans unless
                    // both ends are truncated to their calendar weeks first.
                    for argument in &mut function.args[1..] {
                        let date = std::mem::replace(argument, Expression::null());
                        *argument = Expression::Function(Box::new(Function::new(
                            "DATE_TRUNC".to_owned(),
                            vec![Expression::string("week"), date],
                        )));
                    }
                }
                function.args[0] = Expression::string(unit);
                changed.set(true);
            }
        }
        Ok(Expression::Function(function))
    })
    .map_err(|error| SqlctxError::SqlGeneration(error.to_string()))?;
    if !changed.get() {
        return Ok(sql.to_owned());
    }
    polyglot_sql::generate(&expression, target)
        .map_err(|error| SqlctxError::SqlGeneration(error.to_string()))
}

fn generated_unit(expression: &Expression) -> Option<String> {
    let name = match expression {
        Expression::Column(column) if column.table.is_none() && !column.name.quoted => {
            &column.name.name
        }
        Expression::Identifier(identifier) if !identifier.quoted => &identifier.name,
        Expression::Var(variable) => &variable.this,
        _ => return None,
    };
    let unit = name.to_ascii_lowercase();
    matches!(
        unit.as_str(),
        "year"
            | "quarter"
            | "month"
            | "week"
            | "day"
            | "hour"
            | "minute"
            | "second"
            | "millisecond"
            | "microsecond"
            | "nanosecond"
    )
    .then_some(unit)
}

#[cfg(test)]
mod tests {
    use super::*;
    use polyglot_sql::expressions::DataType;

    fn transpile(sql: &str) -> String {
        let generated = polyglot_sql::Dialect::get(DialectType::Snowflake)
            .transpile(sql, DialectType::DuckDB)
            .unwrap();
        normalize_transpiled(&generated[0], DialectType::Snowflake, DialectType::DuckDB).unwrap()
    }

    fn projection(sql: &str) -> Expression {
        let Expression::Select(mut select) =
            polyglot_sql::parse_one(sql, DialectType::DuckDB).unwrap()
        else {
            panic!("expected SELECT");
        };
        select.expressions.remove(0)
    }

    fn date_function<'a>(expression: &'a Expression, name: &str, unit: &str) -> &'a [Expression] {
        let Expression::Function(function) = expression else {
            panic!("expected {name}, got {expression:?}");
        };
        assert!(function.name.eq_ignore_ascii_case(name));
        let Some(polyglot_sql::expressions::Literal::String(actual_unit)) =
            crate::core::literal(&function.args[0])
        else {
            panic!("expected quoted date unit");
        };
        assert!(actual_unit.eq_ignore_ascii_case(unit));
        &function.args[1..]
    }

    fn date_column(expression: &Expression, name: &str) {
        // The library may insert DATE casts around these date-valued inputs.
        let expression = if let Expression::Cast(cast) = expression {
            assert_eq!(cast.to, DataType::Date);
            &cast.this
        } else {
            expression
        };
        let Expression::Column(column) = expression else {
            panic!("expected date column");
        };
        assert_eq!(column.name.name, name);
        assert!(column.table.is_none());
    }

    #[test]
    fn source_aliases_and_endpoint_order_are_normalized() {
        for unit in ["day", "'DD'", "month", "'MM'"] {
            let sql = transpile(&format!("SELECT DATEDIFF({unit}, start_date, end_date)"));
            let expected_unit = if unit == "day" || unit == "'DD'" {
                "day"
            } else {
                "month"
            };
            let expression = projection(&sql);
            let arguments = date_function(&expression, "DATE_DIFF", expected_unit);
            assert_eq!(arguments.len(), 2);
            date_column(&arguments[0], "start_date");
            date_column(&arguments[1], "end_date");
        }
    }

    #[test]
    fn week_uses_calendar_boundaries_and_nested_functions_are_visited() {
        let sql = transpile("SELECT COALESCE(DATEDIFF(wk, start_date, end_date), 0)");
        let Expression::Coalesce(coalesce) = projection(&sql) else {
            panic!("expected COALESCE");
        };
        assert_eq!(coalesce.expressions.len(), 2);
        let arguments = date_function(&coalesce.expressions[0], "DATE_DIFF", "week");
        assert_eq!(arguments.len(), 2);
        for (argument, column) in arguments.iter().zip(["start_date", "end_date"]) {
            let truncated = date_function(argument, "DATE_TRUNC", "week");
            assert_eq!(truncated.len(), 1);
            date_column(&truncated[0], column);
        }
        assert_eq!(coalesce.expressions[1], Expression::number(0));
    }

    #[test]
    fn quoted_units_and_other_dialect_paths_are_not_changed() {
        let canonical = "SELECT DATEDIFF('day', start_date, end_date)";
        assert_eq!(
            normalize_transpiled(canonical, DialectType::Snowflake, DialectType::DuckDB).unwrap(),
            canonical
        );
        let generated = "SELECT DATEDIFF(DAY, end_date, start_date)";
        for (source, target) in [
            (DialectType::DuckDB, DialectType::DuckDB),
            (DialectType::Snowflake, DialectType::PostgreSQL),
        ] {
            assert_eq!(
                normalize_transpiled(generated, source, target).unwrap(),
                generated
            );
        }
        let once =
            normalize_transpiled(generated, DialectType::Snowflake, DialectType::DuckDB).unwrap();
        assert_eq!(
            normalize_transpiled(&once, DialectType::Snowflake, DialectType::DuckDB).unwrap(),
            once
        );
    }

    #[test]
    fn tsql_redshift_and_bigquery_datediff_normalized_to_duckdb() {
        let generated = "SELECT DATEDIFF(DAY, end_date, start_date)";
        for source in [
            DialectType::TSQL,
            DialectType::Redshift,
            DialectType::BigQuery,
        ] {
            let normalized =
                normalize_transpiled(generated, source, DialectType::DuckDB).unwrap();
            let expression = projection(&normalized);
            let arguments = date_function(&expression, "DATE_DIFF", "day");
            assert_eq!(arguments.len(), 2);
            date_column(&arguments[0], "start_date");
            date_column(&arguments[1], "end_date");
        }
    }
}
