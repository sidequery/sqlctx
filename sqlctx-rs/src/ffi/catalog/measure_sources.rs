//! Expose row-local MODEL declarations to the host's native measure binder.
//! The binder owns all caller context, joins and aggregation semantics.

use super::*;
use crate::core::{
    key_expression, outer_semantic_column_references, parse_semantic_expression,
    replace_model_placeholder, replace_outer_semantic_columns, Aggregation, MetricType,
};
use crate::semantic_input::dialects::duckdb_table;
use polyglot_sql::DialectType;

fn identifier(name: &str) -> String {
    // Compact SQL preserves the enclosing quotes of an authored field alias.
    if name.starts_with('"') {
        if let Some((value, "")) = declaration_identifier(name) {
            return format!("\"{}\"", value.replace('"', "\"\""));
        }
    }
    format!("\"{}\"", name.replace('"', "\"\""))
}

// The physical relation is aliased to the model. Rebind qualifiers that
// refer to the original table without touching literals or local subqueries.
fn bind_expression(model: &Model, owner: &str, sql: &str) -> crate::error::Result<String> {
    let sql = replace_model_placeholder(sql, Some(owner))?;
    if !sql.contains('.') {
        return Ok(sql);
    }
    let table = model
        .table_name()
        .rsplit('.')
        .next()
        .unwrap()
        .trim_matches('"');
    let cte = format!("{}_cte", model.name);
    let mut replacements = std::collections::HashMap::new();
    for column in outer_semantic_column_references(&sql)? {
        if column.model.as_deref().is_some_and(|name| {
            !name.eq_ignore_ascii_case(&model.name)
                && (name.eq_ignore_ascii_case(table) || name.eq_ignore_ascii_case(&cte))
        }) {
            let replacement = format!("{owner}.{}", identifier(&column.field));
            replacements.insert((column.model, column.field), replacement);
        }
    }
    if replacements.is_empty() {
        return Ok(sql);
    }
    let bound = replace_outer_semantic_columns(parse_semantic_expression(&sql)?, &replacements)?;
    crate::semantic_input::dialects::emit(bound, DialectType::DuckDB, DialectType::DuckDB)
}

fn canonical_name(name: &str) -> String {
    if name.starts_with('"') {
        if let Some((value, "")) = declaration_identifier(name) {
            return value.to_ascii_lowercase();
        }
    }
    name.to_ascii_lowercase()
}

fn is_time_grain_suffix(grain: &str) -> bool {
    matches!(
        grain,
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
    )
}

fn measure_source(
    model: &Model,
    requested: &[String],
    all_fields: bool,
    prefer_rollups: bool,
) -> CatalogResult<Option<String>> {
    if measure_views::is_measure_view(model)
        || views::definition(model)?.is_some()
        || model.security.is_some()
        || !model.required_filters.is_empty()
        || !model.required_filters_or_groups.is_empty()
        || !model.invariant_filters.is_empty()
        || (prefer_rollups && !model.pre_aggregations.is_empty())
        || model
            .visibility
            .as_deref()
            .is_some_and(|visibility| visibility != "public")
        || (model.source_uri.is_some() && model.table.is_none() && model.sql.is_none())
    {
        return Ok(None);
    }
    let owner = identifier(&model.name);
    let bind = |sql: &str| bind_expression(model, &owner, sql).map_err(|error| error.to_string());
    // Segments and time-grain suffixes (dim__month) require the MODEL compiler.
    for name in requested {
        let canonical = canonical_name(name);
        if model
            .segments
            .iter()
            .any(|segment| canonical_name(&segment.name) == canonical)
        {
            return Ok(None);
        }
        let declared = model
            .dimensions
            .iter()
            .any(|dim| canonical_name(&dim.name) == canonical)
            || model
                .metrics
                .iter()
                .any(|metric| canonical_name(&metric.name) == canonical);
        if !declared {
            if let Some((base, grain)) = canonical.rsplit_once("__") {
                if is_time_grain_suffix(grain)
                    && model
                        .dimensions
                        .iter()
                        .any(|dim| canonical_name(&dim.name) == base)
                {
                    return Ok(None);
                }
            }
        }
    }
    // A private or windowed metric cannot be evaluated over the input rows.
    // It should not change the population of an unrelated row-local metric.
    let mut needed = requested
        .iter()
        .map(|name| identifier(name).to_ascii_lowercase())
        .collect::<std::collections::HashSet<_>>();
    let mut pending = needed.iter().cloned().collect::<Vec<_>>();
    if all_fields {
        for metric in &model.metrics {
            if metric.public {
                let key = identifier(&metric.name).to_ascii_lowercase();
                if needed.insert(key.clone()) {
                    pending.push(key);
                }
            }
        }
    }
    while let Some(name) = pending.pop() {
        let Some(metric) = model
            .metrics
            .iter()
            .find(|m| identifier(&m.name).eq_ignore_ascii_case(&name))
        else {
            continue;
        };
        if metric.r#type != MetricType::Derived
            && metric.r#type != MetricType::Ratio
            && !metric.sql_is_complete
        {
            continue;
        }
        let expression = if metric.r#type == MetricType::Ratio {
            metric.to_sql(None)
        } else {
            metric.sql_expr().to_owned()
        };
        for column in outer_semantic_column_references(&bind(&expression)?)
            .map_err(|error| error.to_string())?
        {
            if !column.aggregate_input {
                let dependency = identifier(&column.field).to_ascii_lowercase();
                if needed.insert(dependency.clone()) {
                    pending.push(dependency);
                }
            }
        }
    }
    let mut fields = Vec::with_capacity(model.dimensions.len() + model.metrics.len());
    for dimension in &model.dimensions {
        let is_needed = needed.contains(&identifier(&dimension.name).to_ascii_lowercase());
        if !dimension.public {
            if is_needed {
                return Ok(None);
            }
            continue;
        }
        if dimension.window.is_some() {
            if all_fields || is_needed {
                return Ok(None);
            }
            continue;
        }
        let name = identifier(&dimension.name);
        let expression = if dimension.sql.is_none() {
            name.clone()
        } else {
            bind(dimension.sql_expr())?
        };
        fields.push(format!("{expression} AS {name}"));
    }
    for metric in &model.metrics {
        let is_needed = needed.contains(&identifier(&metric.name).to_ascii_lowercase());
        if !metric.public {
            if is_needed {
                return Ok(None);
            }
            continue;
        }
        if !all_fields && !is_needed {
            continue;
        }
        if metric.non_additive_dimension.is_some()
            || metric.window.is_some()
            || metric.window_expression.is_some()
            || metric.grain_to_date.is_some()
            || metric.offset_window.is_some()
            || metric.fill_nulls_with.is_some()
        {
            return Ok(None);
        }
        let mut expression = match metric.r#type {
            MetricType::Simple if !metric.sql_is_complete => {
                let mut aggregate = metric.clone();
                // Raw scalar inputs are summed by the normal MODEL compiler.
                if aggregate.agg == Some(Aggregation::Expression) {
                    aggregate.agg = Some(Aggregation::Sum);
                }
                if aggregate
                    .sql
                    .as_deref()
                    .is_none_or(|sql| sql.trim().is_empty() || sql.trim() == "*")
                {
                    aggregate.sql = match aggregate.agg {
                        Some(Aggregation::Count) => None,
                        Some(Aggregation::CountDistinct | Aggregation::ApproxCountDistinct) => {
                            // Composite distinct counts need the MODEL compiler's key encoding.
                            let keys = model.primary_keys();
                            let [key] = keys.as_slice() else {
                                return Ok(None);
                            };
                            let input = key_expression(model, key, None, DialectType::DuckDB)
                                .map_err(|error| error.to_string())?;
                            Some(
                                polyglot_sql::generate(&input, DialectType::DuckDB)
                                    .map_err(|error| error.to_string())?,
                            )
                        }
                        _ => Some(identifier(&metric.name)),
                    };
                }
                bind(&aggregate.to_sql(None))?
            }
            MetricType::Simple | MetricType::Derived if metric.filters.is_empty() => {
                bind(metric.sql_expr())?
            }
            MetricType::Ratio if metric.filters.is_empty() => bind(&metric.to_sql(None))?,
            _ => return Ok(None),
        };
        if !metric.filters.is_empty() {
            let predicates = metric
                .filters
                .iter()
                .map(|sql| bind(sql).map(|sql| format!("({sql})")))
                .collect::<CatalogResult<Vec<_>>>()?;
            expression.push_str(&format!(" FILTER (WHERE {})", predicates.join(" AND ")));
        }
        fields.push(format!(
            "{expression} AS MEASURE {}",
            identifier(&metric.name)
        ));
    }
    if fields.is_empty() {
        return Ok(None);
    }
    let source = if model.sql.is_some() {
        model.table_source()
    } else {
        duckdb_table(model.table_name())
    };
    Ok(Some(format!(
        "SELECT {} FROM {source} AS {owner}",
        fields.join(", ")
    )))
}

#[no_mangle]
pub extern "C" fn sqlctx_snapshot_measure_source(
    snapshot: *const c_char,
    model: *const c_char,
    fields: *const *const c_char,
    count: usize,
    all_fields: bool,
    prefer_rollups: bool,
) -> SqlctxRewriteResult {
    let result = guard(|| {
        let name = required_arg(model, "model")?;
        let graph = Snapshot::parse(&optional_arg(snapshot, "snapshot")?)?.into_graph()?;
        let Some(model) = graph.models().find(|m| m.name.eq_ignore_ascii_case(&name)) else {
            return Ok(None);
        };
        if fields.is_null() && count != 0 {
            return Err("null fields pointer".into());
        }
        let fields = if count == 0 {
            &[]
        } else {
            unsafe { std::slice::from_raw_parts(fields, count) }
        };
        let requested = fields
            .iter()
            .map(|field| required_arg(*field, "field"))
            .collect::<CatalogResult<Vec<_>>>()?;
        crate::semantic_input::with_semantic_stack(|| {
            Ok(measure_source(
                model,
                &requested,
                all_fields,
                prefer_rollups,
            ))
        })
        .map_err(|error| error.to_string())?
    });
    match result {
        Ok(None) => SqlctxRewriteResult {
            sql: ptr::null_mut(),
            error: ptr::null_mut(),
            was_rewritten: false,
        },
        Ok(Some(sql)) => semantic_result(Ok(sql)),
        Err(error) => semantic_result(Err(semantic_error(error))),
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::core::Dimension;

    fn source(snapshot: &str, model: &str) -> CatalogResult<Option<String>> {
        let snapshot = CString::new(snapshot).unwrap();
        let model = CString::new(model).unwrap();
        let result = sqlctx_snapshot_measure_source(
            snapshot.as_ptr(),
            model.as_ptr(),
            ptr::null(),
            0,
            true,
            false,
        );
        assert_eq!(result.was_rewritten, !result.sql.is_null());
        let value = if !result.error.is_null() {
            assert!(result.sql.is_null());
            Err(unsafe { CStr::from_ptr(result.error).to_str().unwrap().to_owned() })
        } else if !result.sql.is_null() {
            Ok(Some(unsafe {
                CStr::from_ptr(result.sql).to_str().unwrap().to_owned()
            }))
        } else {
            Ok(None)
        };
        crate::ffi::sqlctx_free_result(result);
        value
    }

    fn snapshot(model: Model) -> String {
        serde_json::to_string(&Snapshot {
            version: 1,
            models: vec![model],
            ..Snapshot::default()
        })
        .unwrap()
    }

    #[test]
    fn compact_model_becomes_one_measure_projection_over_the_declared_grain() {
        let (catalog, _) = apply(
            "",
            "",
            "model",
            r#"MODEL orders FROM main.order_rows (
            primary key (id)
            customer_id
            upper(channel) as channel_name
            sum(amount * units) as revenue
            count(*) as n
            count(distinct customer_id) as customers
            sum(amount) filter (where paid) as collected
            revenue / n as average_order
        )"#,
            false,
        )
        .unwrap();
        let sql = source(&catalog, "ORDERS").unwrap().unwrap();
        assert!(
            sql.starts_with("SELECT \"customer_id\" AS \"customer_id\""),
            "{sql}"
        );
        assert!(sql.ends_with("FROM main.order_rows AS \"orders\""), "{sql}");
        let lower = sql.to_lowercase();
        for field in [
            "upper(channel) as \"channel_name\"",
            "sum(amount * units) as measure \"revenue\"",
            "count(*) as measure \"n\"",
            "count(distinct customer_id) as measure \"customers\"",
            "sum(amount) filter (where paid) as measure \"collected\"",
            "revenue / n as measure \"average_order\"",
        ] {
            assert!(lower.contains(field), "{field} missing from {sql}");
        }
    }

    #[cfg(feature = "duckdb-measures")]
    #[test]
    fn native_measure_reader_recognizes_generated_fields() {
        use crate::duckdb_measures::sql::measures;
        let model = Model::new("orders", "id")
            .with_table("main.order_rows")
            .with_dimension(Dimension::new("customer_id"))
            .with_metric(Metric::sum("revenue", "amount * units"))
            .with_metric(Metric::count("n").with_filter("paid"));
        let sql = source(&snapshot(model), "orders").unwrap().unwrap();
        measures::push_measure_view_namespace();
        let parsed = measures::process_create_view(&format!("CREATE VIEW projected AS {sql}"));
        measures::pop_measure_view_namespace();
        assert!(parsed.error.is_none(), "{:?}", parsed.error);
        assert!(parsed.is_measure_view);
        assert_eq!(parsed.measures.len(), 2);
        assert_eq!(parsed.measures[0].column_name, "revenue");
        assert_eq!(parsed.measures[1].column_name, "n");
        assert_eq!(
            parsed.measures[1].expression,
            "COUNT(*) FILTER (WHERE (paid))"
        );
    }

    #[test]
    fn keeps_filter_scope_quoted_identifiers_and_literal_placeholders() {
        let model = Model::new("Odd \"Owner", "id")
            .with_sql("SELECT * FROM main.facts")
            .with_dimension(Dimension::new("Order Date"))
            .with_dimension(Dimension::new("City").with_sql("coalesce({model}.city, '{model}')"))
            .with_metric(
                Metric::count("Eligible \"rows")
                    .with_filter("a OR b")
                    .with_filter("{model}.paid"),
            );
        let sql = source(&snapshot(model), "Odd \"Owner").unwrap().unwrap();
        assert_eq!(
            sql,
            r#"SELECT "Order Date" AS "Order Date", coalesce("Odd ""Owner".city, '{model}') AS "City", COUNT(*) FILTER (WHERE (a OR b) AND ("Odd ""Owner".paid)) AS MEASURE "Eligible ""rows" FROM (SELECT * FROM main.facts) AS "Odd ""Owner""#
        );
    }

    #[test]
    fn rebinds_physical_qualifiers_and_preserves_the_default_distinct_key() {
        let mut distinct = Metric::count_distinct("customers", "*");
        distinct.sql = None;
        let model = Model::new("sales", "customer_id")
            .with_table("main.order_rows")
            .with_dimension(Dimension::new("market").with_sql("upper(order_rows.region)"))
            .with_metric(
                Metric::sum("paid", "order_rows.price * units")
                    .with_filter("order_rows.status <> 'order_rows.status'"),
            )
            .with_metric(distinct);
        let sql = source(&snapshot(model), "sales").unwrap().unwrap();
        for expected in [
            r#"UPPER("sales"."region") AS "market""#,
            r#"SUM("sales"."price" * units)"#,
            r#""sales"."status" <> 'order_rows.status'"#,
            r#"COUNT(DISTINCT customer_id) AS MEASURE "customers""#,
        ] {
            assert!(sql.contains(expected), "{expected} missing from {sql}");
        }
    }

    #[test]
    fn requested_metrics_keep_transitive_dependencies_but_not_unrelated_windows() {
        let model = Model::new("orders", "id")
            .with_table("facts")
            .with_dimension(Dimension::new("id"))
            .with_metric(Metric::sum("revenue", "gross"))
            .with_metric(Metric::count("rows"))
            .with_metric(Metric::ratio("aov", "revenue", "rows"))
            .with_metric(Metric::derived("double_aov", "aov * 2"))
            .with_metric(Metric::cumulative("running", "revenue"));
        let sql = measure_source(&model, &["DOUBLE_AOV".into()], false, false)
            .unwrap()
            .unwrap();
        for name in ["revenue", "rows", "aov", "double_aov"] {
            assert!(sql.contains(&format!("AS MEASURE \"{name}\"")), "{sql}");
        }
        assert!(!sql.contains("running"));
        assert_eq!(
            measure_source(&model, &["running".into()], false, false).unwrap(),
            None
        );
        // Empty requested list with all_fields=false (e.g. CROSS JOIN or USING)
        // must not pull in unrelated cumulative metrics.
        let dims_only = measure_source(&model, &[], false, false).unwrap().unwrap();
        assert!(dims_only.contains("\"id\" AS \"id\""), "{dims_only}");
        assert!(!dims_only.contains("AS MEASURE"), "{dims_only}");
    }

    #[test]
    fn star_projection_omits_private_fields_and_declines_segments_and_grains() {
        let mut private_dim = Dimension::new("secret_region");
        private_dim.public = false;
        let mut private_metric = Metric::sum("secret_rev", "gross");
        private_metric.public = false;
        let mut model = Model::new("orders", "id")
            .with_table("facts")
            .with_dimension(Dimension::new("id"))
            .with_dimension(Dimension::time("order_date"))
            .with_dimension(private_dim)
            .with_metric(Metric::sum("revenue", "gross"))
            .with_metric(private_metric);
        model.segments.push(crate::core::Segment {
            name: "paid".into(),
            sql: "status = 'paid'".into(),
            description: None,
            public: true,
        });

        let star = measure_source(&model, &[], true, false).unwrap().unwrap();
        assert!(star.contains("\"id\" AS \"id\""), "{star}");
        assert!(star.contains("AS MEASURE \"revenue\""), "{star}");
        assert!(!star.contains("secret_region"), "{star}");
        assert!(!star.contains("secret_rev"), "{star}");

        assert_eq!(
            measure_source(&model, &["secret_region".into()], true, false).unwrap(),
            None
        );
        assert_eq!(
            measure_source(&model, &["paid".into()], false, false).unwrap(),
            None
        );
        assert_eq!(
            measure_source(&model, &["paid".into()], true, false).unwrap(),
            None
        );
        assert_eq!(
            measure_source(&model, &["order_date__month".into()], false, false).unwrap(),
            None
        );

        let mut derived_on_private = model.clone();
        derived_on_private
            .metrics
            .push(Metric::derived("leaked", "secret_rev * 2"));
        assert_eq!(
            measure_source(&derived_on_private, &[], true, false).unwrap(),
            None
        );

        // Pre-aggregations are deferred when prefer_rollups is true, but still
        // allowed in mixed joins or AT queries (prefer_rollups = false).
        let mut with_rollup = model.clone();
        with_rollup.pre_aggregations.push(
            serde_json::from_value(serde_json::json!({
                "name": "daily",
                "measures": ["revenue"],
                "dimensions": ["order_date"]
            }))
            .unwrap(),
        );
        assert_eq!(
            measure_source(&with_rollup, &["revenue".into()], false, true).unwrap(),
            None
        );
        assert!(
            measure_source(&with_rollup, &["revenue".into()], false, false)
                .unwrap()
                .is_some()
        );
    }

    #[test]
    fn declines_native_views_and_features_that_need_the_model_compiler() {
        let model = Model::new("orders", "id")
            .with_table("facts")
            .with_metric(Metric::count("n"));
        let mut view = model.clone();
        view.metadata = Some(serde_json::json!({"sqlctx_measure_view": {}}));
        let mut required = model.clone();
        required.required_filters.push("region".into());
        let mut window = model.clone();
        window.metrics[0].r#type = MetricType::Cumulative;
        for model in [view, required, window] {
            assert_eq!(source(&snapshot(model), "orders").unwrap(), None);
        }
        assert_eq!(source(&snapshot(model), "physical").unwrap(), None);
        assert!(source("bad json", "orders")
            .unwrap_err()
            .contains("invalid catalog snapshot"));
    }
}
