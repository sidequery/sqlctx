//! Shared state SQL for rollup builds and lambda fresh-source legs.

use super::{Aggregation, MetricType, Model, PreAggregation, PreAggregationType};
use crate::error::{Result, SqlctxError};

impl Aggregation {
    /// These columns hold the final result for one group, not a mergeable state.
    pub(crate) fn requires_exact_rollup_grain(&self) -> bool {
        matches!(
            self,
            Self::CountDistinct
                | Self::ApproxCountDistinct
                | Self::Median
                | Self::Stddev
                | Self::StddevPop
                | Self::Variance
                | Self::VariancePop
        )
    }
}

/// Quote a SQL alias when it is not a plain ASCII identifier (`[A-Za-z_][A-Za-z0-9_]*`).
fn quote_alias_if_needed(name: &str) -> String {
    let mut chars = name.chars();
    let is_plain = chars
        .next()
        .is_some_and(|first| first.is_ascii_alphabetic() || first == '_')
        && chars.all(|ch| ch.is_ascii_alphanumeric() || ch == '_');
    if is_plain {
        name.to_owned()
    } else {
        format!("\"{}\"", name.replace('"', "\"\""))
    }
}

pub(crate) fn materialization_sql(
    model: &Model,
    preagg: &PreAggregation,
    invariant_filters: &[String],
    partition_filter: Option<&str>,
) -> Result<String> {
    let unsupported = |feature: &str| SqlctxError::UnsupportedSemanticFeatures {
        capabilities: vec![format!("preaggregation.materialization.{feature}")],
    };
    let source_expression =
        |sql: &str| self::source_expression(model, sql, None, polyglot_sql::DialectType::DuckDB);
    let mut filters = invariant_filters
        .iter()
        .filter(|sql| !sql.trim().is_empty())
        .map(|sql| source_expression(sql).map(|predicate| format!("({predicate})")))
        .collect::<Result<Vec<_>>>()?;
    if let Some(predicate) = partition_filter {
        filters.push(format!("({predicate})"));
    }
    let where_clause = if filters.is_empty() {
        String::new()
    } else {
        format!("\nWHERE {}", filters.join(" AND "))
    };
    let from_clause = if let Some(model_sql) = model.sql.as_ref() {
        format!("({model_sql}) AS t")
    } else {
        model
            .table
            .clone()
            .ok_or_else(|| unsupported("missing_source"))?
    };
    if preagg.preagg_type == PreAggregationType::OriginalSql {
        let base = match &model.sql {
            Some(sql) if filters.is_empty() => sql.clone(),
            _ => format!("SELECT * FROM {from_clause}{where_clause}"),
        };
        let Some(sql) = &preagg.sql else {
            return Ok(base);
        };
        let raw_alias = format!("{}__base", model.name);
        let alias = quote_alias_if_needed(&raw_alias);
        let scoped = model.sql.is_some() || !filters.is_empty();
        let bound =
            replace_model_placeholder(sql, Some(if scoped { &alias } else { &from_clause }))?;
        if bound == *sql && !filters.is_empty() {
            return Err(unsupported("unscoped_original_sql"));
        }
        return Ok(if scoped && bound != *sql {
            format!("WITH {alias} AS (\n{base}\n)\n{bound}")
        } else {
            bound
        });
    }
    if !preagg.has_unique_output_names() {
        return Err(unsupported("output_alias_collision"));
    }
    if preagg.sql.is_some() {
        return Err(unsupported("type_or_custom_sql"));
    }
    if preagg.time_dimension.is_some() != preagg.granularity.is_some() {
        return Err(unsupported("incomplete_time_grain"));
    }

    let mut select_exprs = Vec::new();
    let mut group_by_positions = Vec::new();
    if let (Some(time_dimension), Some(granularity)) =
        (preagg.time_dimension.as_ref(), preagg.granularity.as_ref())
    {
        if !matches!(
            granularity.as_str(),
            "year" | "quarter" | "month" | "week" | "day" | "hour" | "minute" | "second"
        ) {
            return Err(unsupported("time_grain"));
        }
        let time_dim = model.get_dimension(time_dimension).ok_or_else(|| {
            SqlctxError::Validation(format!("Unknown rollup time dimension '{time_dimension}'"))
        })?;
        if time_dim.window.is_some() {
            return Err(unsupported("window_dimension"));
        }
        let expression = source_expression(time_dim.sql_expr())?;
        let time_alias = quote_alias_if_needed(&format!("{time_dimension}_{granularity}"));
        select_exprs.push(format!(
            "DATE_TRUNC('{granularity}', {expression}) as {time_alias}"
        ));
        group_by_positions.push(select_exprs.len().to_string());
    }
    for dim_name in preagg.dimensions.iter().flatten() {
        let dim = model.get_dimension(dim_name).ok_or_else(|| {
            SqlctxError::Validation(format!("Unknown rollup dimension '{dim_name}'"))
        })?;
        if dim.window.is_some() {
            return Err(unsupported("window_dimension"));
        }
        let dim_alias = quote_alias_if_needed(dim_name);
        select_exprs.push(format!(
            "{} as {dim_alias}",
            source_expression(dim.sql_expr())?
        ));
        group_by_positions.push(select_exprs.len().to_string());
    }
    for measure_name in preagg.measures.iter().flatten() {
        let measure = model.get_metric(measure_name).ok_or_else(|| {
            SqlctxError::Validation(format!("Unknown rollup measure '{measure_name}'"))
        })?;
        // Derived and complete expressions carry no stored state.
        if measure.agg.is_none() {
            continue;
        }
        if measure.r#type != MetricType::Simple
            || measure.sql_is_complete
            || measure.non_additive_dimension.is_some()
            || measure.window.is_some()
            || measure.window_expression.is_some()
            || measure.window_frame.is_some()
            || measure.window_order.is_some()
            || measure.grain_to_date.is_some()
            || measure.offset_window.is_some()
        {
            return Err(unsupported("measure_state"));
        }
        let aggregate = match measure.agg.as_ref() {
            Some(Aggregation::Sum | Aggregation::Avg) => "SUM",
            Some(Aggregation::CountDistinct) => "COUNT",
            Some(Aggregation::Expression) | None => return Err(unsupported("measure_aggregation")),
            Some(agg) => agg.as_sql(),
        };
        let count_rows = measure.agg == Some(Aggregation::Count)
            && measure
                .sql
                .as_deref()
                .is_none_or(|sql| sql.trim().is_empty() || sql.trim() == "*");
        let mut expression = if count_rows {
            "*".to_owned()
        } else {
            source_expression(measure.sql_expr())?
        };
        if !measure.filters.is_empty() {
            let predicates = measure
                .filters
                .iter()
                .map(|filter| {
                    let predicate =
                        source_expression(filter).or_else(|error| -> Result<String> {
                            // Public builds historically accept physical subquery filters.
                            // Routing still requires strict row-scope proof before reuse.
                            let physical =
                                replace_model_placeholder(filter, None).map_err(|_| error)?;
                            super::parse_semantic_expression(&physical)?;
                            Ok(physical)
                        })?;
                    Ok(format!("({predicate})"))
                })
                .collect::<Result<Vec<_>>>()?;
            let input = if count_rows { "1" } else { &expression };
            expression = format!(
                "CASE WHEN {} THEN {input} ELSE NULL END",
                predicates.join(" AND ")
            );
        }
        if measure.agg == Some(Aggregation::CountDistinct) {
            expression = format!("DISTINCT {expression}");
        }
        let measure_alias = quote_alias_if_needed(&format!("{measure_name}_raw"));
        select_exprs.push(format!("{aggregate}({expression}) as {measure_alias}"));
    }
    if select_exprs.is_empty() {
        return Err(unsupported("empty_rollup"));
    }
    let mut sql = format!(
        "SELECT\n  {}\nFROM {from_clause}{where_clause}",
        select_exprs.join(",\n  ")
    );
    if !group_by_positions.is_empty() {
        sql.push_str(&format!("\nGROUP BY {}", group_by_positions.join(", ")));
    }
    Ok(sql)
}

/// Rewrite only actual placeholder tokens, leaving literal and subquery text intact.
pub(crate) fn replace_model_placeholder(sql: &str, owner: Option<&str>) -> Result<String> {
    replace_model_placeholder_in_dialect(sql, owner, polyglot_sql::DialectType::DuckDB)
}

pub(crate) fn replace_model_placeholder_in_dialect(
    sql: &str,
    owner: Option<&str>,
    dialect: polyglot_sql::DialectType,
) -> Result<String> {
    use polyglot_sql::{dialects::Dialect, TokenType};
    if !sql.contains("{model}") {
        return Ok(sql.to_owned());
    }
    let tokens = Dialect::get(dialect)
        .tokenize(sql)
        .map_err(|error| SqlctxError::SqlParse(error.to_string()))?;
    // Token spans are character offsets, including for Unicode input.
    let mut characters: Vec<char> = sql.chars().collect();
    for index in (0..tokens.len().saturating_sub(2)).rev() {
        let window = &tokens[index..index + 3];
        if window[0].token_type != TokenType::LBrace
            || window[1].text != "model"
            || window[2].token_type != TokenType::RBrace
            || characters[window[0].span.start..window[2].span.end]
                .iter()
                .collect::<String>()
                != "{model}"
        {
            continue;
        }
        let mut end = window[2].span.end;
        if owner.is_none() {
            if let Some(dot) = tokens
                .get(index + 3)
                .filter(|token| token.token_type == TokenType::Dot)
            {
                end = dot.span.end;
            } else {
                return Err(SqlctxError::SqlParse(
                    "Expected column after model placeholder".into(),
                ));
            }
        }
        characters.splice(window[0].span.start..end, owner.unwrap_or("").chars());
    }
    Ok(characters.into_iter().collect())
}

/// Bind only physical columns; tokenized placeholders never touch literal text.
pub(crate) fn source_expression(
    model: &Model,
    sql: &str,
    alias: Option<&str>,
    dialect: polyglot_sql::DialectType,
) -> Result<String> {
    use polyglot_sql::{expressions::Identifier, Expression};
    let placeholder_owner = format!("\"{}\"", model.name.replace('"', "\"\""));
    let source = replace_model_placeholder(sql, Some(&placeholder_owner))?;
    let expression = super::parse_semantic_expression(&source)?;
    // A bare source column has no nested expression or qualifier to rebind.
    if alias.is_none()
        && matches!(&expression, Expression::Column(column) if !column.join_mark && column.table.is_none())
    {
        return crate::semantic_input::dialects::configured(dialect)
            .generate(&expression)
            .map_err(|error| SqlctxError::SqlGeneration(error.to_string()));
    }
    super::validate_row_expression(&expression, "preaggregation.source_scope")?;
    fn bind(value: &mut serde_json::Value, model: &Model, alias: Option<&str>) -> Result<()> {
        match value {
            serde_json::Value::Object(fields)
                if fields.len() == 1 && fields.contains_key("column") =>
            {
                let mut column: polyglot_sql::expressions::Column =
                    serde_json::from_value(fields["column"].clone())
                        .map_err(|error| SqlctxError::SqlParse(error.to_string()))?;
                if column.join_mark
                    || column
                        .table
                        .as_ref()
                        .is_some_and(|table| table.name != model.name && table.name != "t")
                {
                    return Err(SqlctxError::UnsupportedSemanticFeatures {
                        capabilities: vec!["preaggregation.foreign_source".into()],
                    });
                }
                column.table = alias.map(|alias| Identifier::quoted(alias.to_owned()));
                fields.insert(
                    "column".into(),
                    serde_json::to_value(column)
                        .map_err(|error| SqlctxError::SqlParse(error.to_string()))?,
                );
            }
            serde_json::Value::Object(fields) => {
                for value in fields.values_mut() {
                    bind(value, model, alias)?;
                }
            }
            serde_json::Value::Array(values) => {
                for value in values {
                    bind(value, model, alias)?;
                }
            }
            _ => {}
        }
        Ok(())
    }
    let mut value = serde_json::to_value(expression)
        .map_err(|error| SqlctxError::SqlParse(error.to_string()))?;
    bind(&mut value, model, alias)?;
    let expression: Expression =
        serde_json::from_value(value).map_err(|error| SqlctxError::SqlParse(error.to_string()))?;
    crate::semantic_input::dialects::configured(dialect)
        .generate(&expression)
        .map_err(|error| SqlctxError::SqlGeneration(error.to_string()))
}

#[cfg(test)]
mod tests {
    use super::*;
    use polyglot_sql::DialectType;

    #[test]
    fn source_binding_keeps_unicode_literals_and_quoted_columns() {
        let model = Model::new("orders", "id");
        let expression = source_expression(
            &model,
            "CASE WHEN {model}.\"Amount\" > 0 THEN 'é{model}.Amount' ELSE orders.\"Label\" END",
            Some("source"),
            DialectType::PostgreSQL,
        )
        .unwrap();
        assert!(expression.contains("'é{model}.Amount'"), "{expression}");
        assert!(expression.contains("\"source\".\"Amount\""), "{expression}");
        assert!(expression.contains("\"source\".\"Label\""), "{expression}");
        let expression =
            source_expression(&model, "'λ' || {model}.name", None, DialectType::DuckDB).unwrap();
        assert!(expression.contains("'λ'"), "{expression}");
        assert!(!expression.contains("{model}"), "{expression}");
    }

    #[test]
    fn public_materializer_preserves_physical_subquery_filters() {
        let model: Model = serde_json::from_value(serde_json::json!({
            "name":"orders", "table":"orders", "primary_key":"id", "metrics":[
                {"name":"revenue", "agg":"sum", "sql":"amount",
                 "filters":["{model}.id IN (SELECT order_id FROM paid_orders WHERE paid_orders.label = 'é{model}.x')"]}
            ]
        }))
        .unwrap();
        let preagg: PreAggregation = serde_json::from_value(serde_json::json!({
            "name":"state", "measures":["revenue"]
        }))
        .unwrap();
        let sql = materialization_sql(&model, &preagg, &[], None).unwrap();
        assert!(
            sql.contains(
                "id IN (SELECT order_id FROM paid_orders WHERE paid_orders.label = 'é{model}.x')"
            ),
            "{sql}"
        );
        assert!(source_expression(
            &model,
            &model.metrics[0].filters[0],
            None,
            DialectType::DuckDB
        )
        .is_err());
    }

    #[test]
    fn distinct_materialization_filters_input_in_both_lambda_legs() {
        let model: Model = serde_json::from_value(serde_json::json!({
            "name":"orders", "table":"orders", "primary_key":"id", "metrics":[
                {"name":"people", "agg":"count_distinct", "sql":"person", "filters":["paid"]}
            ]
        }))
        .unwrap();
        let mut preagg: PreAggregation = serde_json::from_value(serde_json::json!({
            "name":"state", "measures":["people"]
        }))
        .unwrap();
        let sql = materialization_sql(&model, &preagg, &[], None).unwrap();
        assert!(
            sql.contains(
                "COUNT(DISTINCT CASE WHEN (paid) THEN person ELSE NULL END) as people_raw"
            ),
            "{sql}"
        );
        preagg.preagg_type = PreAggregationType::Lambda;
        let fresh = materialization_sql(&model, &preagg, &[], Some("id >= 2")).unwrap();
        assert_eq!(fresh, format!("{sql}\nWHERE (id >= 2)"));
    }

    #[test]
    fn average_materialization_stores_sum_and_exact_count_input() {
        let model: Model = serde_json::from_value(serde_json::json!({
            "name":"orders", "table":"orders", "primary_key":"id", "metrics":[
                {"name":"average", "agg":"avg", "sql":"amount", "filters":["paid"]},
                {"name":"values", "agg":"count", "sql":"amount", "filters":["paid"]}
            ]
        }))
        .unwrap();
        let preagg: PreAggregation = serde_json::from_value(
            serde_json::json!({"name":"state", "type":"lambda", "measures":["average","values"]}),
        )
        .unwrap();
        let sql = materialization_sql(&model, &preagg, &[], Some("id >= 2")).unwrap();
        assert!(
            sql.contains("SUM(CASE WHEN (paid) THEN amount ELSE NULL END) as average_raw"),
            "{sql}"
        );
        assert!(
            sql.contains("COUNT(CASE WHEN (paid) THEN amount ELSE NULL END) as values_raw"),
            "{sql}"
        );
        assert!(sql.contains("WHERE (id >= 2)"), "{sql}");
    }

    #[test]
    fn special_character_aliases_are_quoted_in_materialization_sql() {
        let model: Model = serde_json::from_value(serde_json::json!({
            "name":"orders", "table":"orders", "primary_key":"id",
            "dimensions":[{"name":"order region", "type":"categorical", "sql":"region"}],
            "metrics":[{"name":"gross revenue", "agg":"sum", "sql":"amount"}]
        }))
        .unwrap();
        let preagg: PreAggregation = serde_json::from_value(serde_json::json!({
            "name":"state", "dimensions":["order region"], "measures":["gross revenue"]
        }))
        .unwrap();
        let sql = materialization_sql(&model, &preagg, &[], None).unwrap();
        assert!(sql.contains("as \"order region\""), "{sql}");
        assert!(sql.contains("as \"gross revenue_raw\""), "{sql}");
    }
}
