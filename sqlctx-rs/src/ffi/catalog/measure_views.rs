//! Measure-bearing SQL views use the existing evaluation-context compiler.
//! The host supplies an unaggregated source projection with stable input names.

use std::collections::HashSet;

use polyglot_sql::{expressions::Select, DialectType, Expression};
use serde_json::{json, Value};

use super::*;
use crate::core::Dimension;

const MEASURE_VIEW_KEY: &str = "sqlctx_measure_view";

#[derive(Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
struct Definition {
    name: String,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    public_name: Option<String>,
    #[serde(default)]
    wildcard_projection: bool,
    source_sql: String,
    dimensions: Vec<Field>,
    measures: Vec<Field>,
    #[serde(default)]
    projection_order: Vec<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    window_source_sql: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    visible_source_sql: Option<String>,
    #[serde(default, skip_serializing_if = "Vec::is_empty")]
    materialized_measures: Vec<String>,
    #[serde(default, skip_serializing_if = "Vec::is_empty")]
    window_dimensions: Vec<Field>,
    #[serde(default, skip_serializing_if = "Vec::is_empty")]
    window_measures: Vec<Field>,
}

#[derive(Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
struct Field {
    name: String,
    sql: String,
}

pub(super) fn is_measure_view(model: &Model) -> bool {
    model
        .metadata
        .as_ref()
        .is_some_and(|metadata| metadata.get(MEASURE_VIEW_KEY).is_some())
}

pub(super) fn projection_order(model: &Model) -> Option<Vec<&str>> {
    model
        .metadata
        .as_ref()?
        .get(MEASURE_VIEW_KEY)?
        .get("projection_order")?
        .as_array()?
        .iter()
        .map(Value::as_str)
        .collect()
}

fn count_star(value: &Value) -> bool {
    value.get("function").is_some_and(|function| {
        function["name"]
            .as_str()
            .is_some_and(|name| name.eq_ignore_ascii_case("count_star"))
            && function["quoted"].as_bool() != Some(true)
            && function["args"].as_array().is_some_and(Vec::is_empty)
    })
}

fn aggregate_or_window(value: &Value) -> bool {
    crate::core::is_aggregate_ast_node(value)
        || count_star(value)
        || value.get("window").is_some()
        || value.get("window_function").is_some()
        || match value {
            Value::Object(fields) => fields.values().any(aggregate_or_window),
            Value::Array(children) => children.iter().any(aggregate_or_window),
            _ => false,
        }
}

fn expression(sql: &str) -> CatalogResult<Expression> {
    let ast = crate::semantic_input::dialects::parse(&format!("SELECT {sql}"), DialectType::DuckDB)
        .map_err(|error| error.to_string())?;
    let Expression::Select(mut select) = ast else {
        return Err("expected one measure-view expression".into());
    };
    if select.expressions.len() != 1 {
        return Err("expected one measure-view expression".into());
    }
    let expression = select.expressions.remove(0);
    select.leading_comments.clear();
    select.post_select_comments.clear();
    if *select != Select::new() || matches!(expression, Expression::Alias(_) | Expression::Star(_))
    {
        return Err(
            "expected one measure-view expression without an alias or query clauses".into(),
        );
    }
    Ok(expression)
}

fn quote(name: &str) -> String {
    format!("\"{}\"", name.replace('"', "\"\""))
}

// DuckDB AST rendering uses count_star() for COUNT(*). Lower that internal
// spelling as an aggregate, including when nested under FILTER or arithmetic.
fn normalize_count_star(sql: &str, ast: Expression) -> CatalogResult<(String, Value)> {
    let count = expression("COUNT(*)")?;
    let mut changed = false;
    let ast = crate::sql::transform_nodes(ast, &mut |node| {
        let mut replacement = count.clone();
        match node {
            Expression::Function(function)
                if function.name.eq_ignore_ascii_case("count_star")
                    && !function.quoted
                    && !function.distinct
                    && function.args.is_empty() => {}
            Expression::AggregateFunction(function)
                if function.name.eq_ignore_ascii_case("count_star")
                    && !function.distinct
                    && function.args.is_empty()
                    && function.order_by.is_empty()
                    && function.limit.is_none() =>
            {
                let Expression::Count(count) = &mut replacement else {
                    unreachable!()
                };
                count.filter = function.filter.clone();
                count.ignore_nulls = function.ignore_nulls;
            }
            _ => return Ok(None),
        }
        changed = true;
        Ok(Some(replacement))
    })
    .map_err(|error| error.to_string())?;
    let sql = if changed {
        polyglot_sql::generate(&ast, DialectType::DuckDB).map_err(|error| error.to_string())?
    } else {
        sql.to_owned()
    };
    Ok((
        sql,
        serde_json::to_value(ast).map_err(|error| error.to_string())?,
    ))
}

pub(super) fn create(
    snapshot: &mut Snapshot,
    content: &str,
    replace: bool,
) -> CatalogResult<String> {
    let mut declaration: Definition = serde_json::from_str(content)
        .map_err(|error| format!("invalid measure view declaration: {error}"))?;
    if declaration.name.is_empty() || declaration.name.contains('\0') {
        return Err("measure view requires a nonempty name without NUL bytes".into());
    }
    if declaration.measures.is_empty() {
        return Err("measure view requires at least one measure".into());
    }
    if let Some(source) = &declaration.visible_source_sql {
        if !matches!(
            crate::semantic_input::dialects::parse(source, DialectType::DuckDB)
                .map_err(|error| format!("invalid measure view visible source: {error}"))?,
            Expression::Select(_)
        ) {
            return Err("measure view visible source must be a SELECT".into());
        }
    }
    let existing = snapshot
        .models
        .iter()
        .position(|model| model.name.eq_ignore_ascii_case(&declaration.name));
    if let Some(index) = existing {
        if !is_measure_view(&snapshot.models[index]) {
            return Err(format!(
                "'{}' is not a SQLCtx measure view; cannot replace it with CREATE VIEW AS MEASURE",
                declaration.name
            ));
        }
        if !replace {
            return Err(format!(
                "measure view '{}' already exists",
                declaration.name
            ));
        }
        declaration.name = snapshot.models[index].name.clone();
    }
    let source =
        crate::semantic_input::dialects::parse(&declaration.source_sql, DialectType::DuckDB)
            .map_err(|error| format!("invalid measure view source: {error}"))?;
    let Expression::Select(source) = source else {
        return Err("measure view source must be an unaggregated SELECT".into());
    };
    if source.from.is_none()
        || source.group_by.is_some()
        || source.having.is_some()
        || source.distinct
        || source.distinct_on.is_some()
        || source.limit.is_some()
        || source.offset.is_some()
        || source.qualify.is_some()
        || source
            .expressions
            .iter()
            .any(|projection| aggregate_or_window(&serde_json::to_value(projection).unwrap()))
    {
        return Err(
            "measure view source must be an unaggregated SELECT without a fixed grain or row limit"
                .into(),
        );
    }
    let mut names = HashSet::new();
    for field in declaration.dimensions.iter().chain(&declaration.measures) {
        if field.name.is_empty()
            || field.name.contains('\0')
            || !names.insert(field.name.to_ascii_lowercase())
        {
            return Err(
                "measure view requires nonempty, unique dimension and measure names".into(),
            );
        }
    }
    let field_names: Vec<_> = declaration
        .dimensions
        .iter()
        .chain(&declaration.measures)
        .map(|field| field.name.clone())
        .collect();
    if declaration.projection_order.is_empty() {
        declaration.projection_order = field_names;
    } else {
        let mut ordered = HashSet::new();
        if declaration.projection_order.len() != field_names.len()
            || declaration.projection_order.iter().any(|name| {
                !names.contains(&name.to_ascii_lowercase())
                    || !ordered.insert(name.to_ascii_lowercase())
            })
        {
            return Err(
                "measure view projection_order must contain each declared field exactly once"
                    .into(),
            );
        }
        for name in &mut declaration.projection_order {
            *name = field_names
                .iter()
                .find(|field| field.eq_ignore_ascii_case(name))
                .unwrap()
                .clone();
        }
    }
    // There is no declared row identity. In particular, a dimension is not a
    // primary key simply because it was projected first in the view definition.
    let mut model = Model::new(&declaration.name, "").with_sql(&declaration.source_sql);
    model.primary_key_columns.clear();
    for field in &declaration.dimensions {
        let ast = expression(&field.sql)?;
        if aggregate_or_window(&serde_json::to_value(ast).map_err(|error| error.to_string())?) {
            return Err(format!(
                "dimension '{}' cannot contain aggregate or window SQL",
                field.name
            ));
        }
        model
            .dimensions
            .push(Dimension::new(&field.name).with_sql(&field.sql));
    }
    for field in &declaration.measures {
        let ast = expression(&field.sql)?;
        let (sql, ast) = normalize_count_star(&field.sql, ast)?;
        let complete = aggregate_or_window(&ast);
        let mut metric = if complete {
            Metric::new(&field.name)
        } else {
            Metric::derived(&field.name, &field.sql)
        };
        metric.sql = Some(sql);
        metric.agg = None;
        metric.sql_is_complete = complete;
        // Keep complete authored SQL, including FILTER, DISTINCT, ordering and
        // count arguments. The shared compiler already owns those semantics.
        model.metrics.push(metric);
    }
    let projection = declaration
        .dimensions
        .iter()
        .chain(&declaration.measures)
        .map(|field| format!("{} AS {}", field.sql, quote(&field.name)))
        .collect::<Vec<_>>()
        .join(", ");
    let view_sql = format!(
        "SELECT {projection} FROM ({}) AS __sqlctx_measure_source",
        declaration.source_sql
    );
    let mut metadata = serde_json::to_value(&declaration).map_err(|error| error.to_string())?;
    metadata["version"] = json!(1);
    model.metadata = Some(json!({
        MEASURE_VIEW_KEY: metadata,
        "yardstick": {"view_sql": view_sql, "base_relation_sql": declaration.source_sql}
    }));
    if let Some(index) = existing {
        snapshot.models[index] = model;
    } else {
        snapshot.models.push(model);
    }
    Ok(declaration.name)
}

/// Exercise each declared measure before publishing the candidate. This uses
/// the same compiler as AGGREGATE and detects derived-measure cycles without
/// binding physical sources outside the host's transaction.
pub(super) fn validate(graph: &SemanticGraph, name: &str) -> CatalogResult<()> {
    let model = graph
        .get_model(name)
        .ok_or("missing measure view candidate")?;
    let prepared = views::PreparedViews::new(graph)?;
    for metric in &model.metrics {
        let sql = format!(
            "SELECT AGGREGATE({}.{}) FROM {}",
            quote(name),
            quote(&metric.name),
            quote(name)
        );
        rewrite_prepared_graph_diagnostics(graph, &prepared, &sql, false)
            .map_err(|error| format!("measure view '{}.{}': {error}", name, metric.name))?;
    }
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;

    fn declaration() -> Value {
        json!({
            "name": "sales",
            "source_sql": "SELECT id, region, amount, amount - discount AS net_input FROM raw_orders WHERE NOT archived",
            "dimensions": [{"name":"region", "sql":"region"}],
            "measures": [
                {"name":"revenue", "sql":"SUM(amount)"},
                {"name":"rows", "sql":"COUNT(*)"},
                {"name":"customers", "sql":"COUNT(DISTINCT id)"},
                {"name":"paid", "sql":"SUM(amount) FILTER (WHERE region = 'west')"},
                {"name":"aov", "sql":"revenue / NULLIF(rows, 0)"},
                {"name":"net", "sql":"SUM(net_input)"}
            ]
        })
    }

    fn apply_view(snapshot: &str, declaration: &Value, replace: bool) -> CatalogResult<String> {
        apply(
            snapshot,
            "",
            "measure_view",
            &declaration.to_string(),
            replace,
        )
        .map(|result| result.0)
    }

    fn compile(snapshot: &str, sql: &str) -> CatalogResult<String> {
        rewrite_graph(&Snapshot::parse(snapshot)?.into_graph()?, sql)
    }

    #[test]
    fn measure_view_uses_shared_aggregate_context_compiler_without_inventing_keys() {
        let definition = declaration();
        let snapshot = apply_view("", &definition, false).unwrap();
        let parsed = Snapshot::parse(&snapshot).unwrap();
        let model = &parsed.models[0];
        assert_eq!(model.sql.as_deref(), definition["source_sql"].as_str());
        assert!(model.table.is_none());
        assert!(model.primary_key.is_empty() && model.primary_key_columns.is_empty());
        assert!(is_measure_view(model));
        assert_eq!(
            model.metadata.as_ref().unwrap()[MEASURE_VIEW_KEY]["version"],
            1
        );
        for measure in definition["measures"].as_array().unwrap() {
            assert_eq!(
                model
                    .get_metric(measure["name"].as_str().unwrap())
                    .unwrap()
                    .sql
                    .as_deref(),
                measure["sql"].as_str()
            );
        }
        for query in [
            "SELECT AGGREGATE(aov), AGGREGATE(paid), AGGREGATE(customers) FROM sales",
            "SELECT region, AGGREGATE(aov), AGGREGATE(rows) FROM sales GROUP BY region",
            "SELECT AGGREGATE(revenue) FROM sales WHERE region = 'west'",
            "SELECT region, aov, paid, customers FROM sales GROUP BY region",
        ] {
            let sql = compile(&snapshot, query).unwrap();
            assert!(!sql.contains("AGGREGATE("), "{sql}");
            assert!(
                sql.contains("raw_orders") && sql.contains("NOT archived"),
                "{sql}"
            );
            assert!(
                polyglot_sql::parse_one(&sql, DialectType::DuckDB).is_ok(),
                "{sql}"
            );
        }
        let sql = compile(
            &snapshot,
            "SELECT AGGREGATE(aov), AGGREGATE(paid), AGGREGATE(customers) FROM sales",
        )
        .unwrap();
        assert!(
            sql.contains("COUNT(*)")
                && sql.contains("COUNT(DISTINCT")
                && (sql.contains("FILTER(WHERE") || sql.contains("FILTER (WHERE")),
            "{sql}"
        );
        assert!(sql.contains("NULLIF") && sql.contains("SUM("), "{sql}");
        let snapshot = CString::new(snapshot).unwrap();
        let list = sqlctx_snapshot_list_models(snapshot.as_ptr());
        assert!(list.error.is_null());
        assert_eq!(list.count, 1);
        assert!(unsafe { (*list.models).is_measure_view });
        sqlctx_free_model_list(list);
    }

    #[test]
    fn measure_view_preserves_projection_order_and_normalizes_count_star() {
        let mut value = declaration();
        value["measures"][1]["sql"] = json!("count_star() FILTER (WHERE region = 'west')");
        value["projection_order"] = json!([
            "rows",
            "region",
            "aov",
            "revenue",
            "paid",
            "customers",
            "net"
        ]);
        let snapshot = apply_view("", &value, false).unwrap();
        let parsed = Snapshot::parse(&snapshot).unwrap();
        let model = &parsed.models[0];
        assert_eq!(
            projection_order(model).unwrap(),
            [
                "rows",
                "region",
                "aov",
                "revenue",
                "paid",
                "customers",
                "net"
            ]
        );
        let rows = model.get_metric("rows").unwrap();
        assert!(rows.sql_is_complete);
        assert!(rows.sql.as_ref().unwrap().contains("COUNT(*)"));
        assert!(!rows
            .sql
            .as_ref()
            .unwrap()
            .to_lowercase()
            .contains("count_star"));
        assert_eq!(
            model.metadata.as_ref().unwrap()[MEASURE_VIEW_KEY]["measures"][1]["sql"],
            value["measures"][1]["sql"]
        );
        let sql = compile(&snapshot, "SELECT AGGREGATE(rows) FROM sales").unwrap();
        assert!(sql.contains("COUNT(*)") && sql.contains("west"), "{sql}");
        for query in [
            "SELECT * FROM sales ORDER BY region",
            "SELECT s.* FROM sales s ORDER BY region",
        ] {
            let sql = compile(&snapshot, query).unwrap();
            assert!(sql.contains("GROUP BY") && sql.contains("region"), "{sql}");
            let ast = crate::semantic_input::dialects::parse(&sql, DialectType::DuckDB).unwrap();
            let Expression::Select(select) = ast else {
                panic!("expected SELECT")
            };
            let names: Vec<_> = select
                .expressions
                .iter()
                .map(|field| {
                    let Expression::Alias(alias) = field else {
                        panic!("expected named projection: {field:?}")
                    };
                    alias.alias.name.as_str()
                })
                .collect();
            assert_eq!(
                names,
                [
                    "rows",
                    "region",
                    "aov",
                    "revenue",
                    "paid",
                    "customers",
                    "net"
                ]
            );
        }
        let selected = apply(
            &snapshot,
            "",
            "view",
            "report AS SELECT * FROM sales",
            false,
        )
        .unwrap()
        .0;
        let selected = Snapshot::parse(&selected).unwrap();
        let view = selected
            .models
            .iter()
            .find(|model| model.name == "report")
            .unwrap();
        assert_eq!(
            views::definition(view).unwrap().unwrap().fields[0].name,
            "rows"
        );
    }

    #[test]
    fn measure_view_raw_queries_keep_rows_and_measure_aliases_do_not_set_grain() {
        let snapshot = apply_view("", &declaration(), false).unwrap();
        for query in [
            "SELECT COUNT(*) FROM sales",
            "SELECT region FROM sales",
            "SELECT (SELECT COUNT(*) FROM sales) AS rows",
        ] {
            let sql = compile(&snapshot, query).unwrap();
            assert!(sql.contains("raw_orders"), "{sql}");
            assert!(!sql.contains("GROUP BY"), "{sql}");
        }
        for query in [
            "SELECT region, AGGREGATE(revenue) AS r, AGGREGATE(rows) AS n, ROUND(r/n, 2) AS average FROM sales",
            "SELECT MEDIAN(region), revenue FROM sales",
        ] {
            let sql = compile(&snapshot, query).unwrap();
            let ast = crate::semantic_input::dialects::parse(&sql, DialectType::DuckDB).unwrap();
            let Expression::Select(select) = ast else { panic!("expected SELECT") };
            let groups = select.group_by.as_ref().unwrap();
            let group_sql = polyglot_sql::generate(&Expression::GroupBy(Box::new(groups.clone())), DialectType::DuckDB).unwrap();
            assert!(!group_sql.contains("ROUND") && !group_sql.contains("MEDIAN"), "{sql}");
            assert!(!sql.contains("r / n"), "{sql}");
        }
        let sql = compile(&snapshot, "SELECT * EXCLUDE (revenue, rows, customers, paid, aov, net), AGGREGATE(revenue) AT (ALL) FROM sales GROUP BY ALL").unwrap();
        assert!(
            !sql.contains("EXCLUDE") && !sql.contains("GROUP BY ALL"),
            "{sql}"
        );
        assert!(sql.contains("GROUP BY") && sql.contains("region"), "{sql}");
    }

    #[test]
    fn row_queries_expand_raw_dimensions_without_changing_grain() {
        let mut value = declaration();
        value["source_sql"] = json!("SELECT region_code, region, amount FROM raw_orders");
        value["dimensions"] = json!([{"name": "region", "sql": "UPPER(region_code)"}]);
        value["measures"] = json!([{"name": "revenue", "sql": "SUM(amount)"}]);
        let snapshot = apply_view("", &value, false).unwrap();
        for query in [
            "SELECT region FROM sales WHERE region = 'WEST' ORDER BY region",
            "SELECT s.region FROM sales s WHERE s.region = 'WEST' ORDER BY s.region",
            "SELECT region AS label FROM sales WHERE region = 'WEST' ORDER BY label",
            "SELECT COUNT(*) FROM sales WHERE region = 'WEST'",
            "SELECT s.region FROM sales s JOIN (VALUES ('WEST')) allowed(region) ON s.region = allowed.region",
        ] {
            let sql = compile(&snapshot, query).unwrap();
            assert!(!sql.contains("GROUP BY"), "{sql}");
            assert!(sql.contains("UPPER("), "{sql}");
            let ast = crate::semantic_input::dialects::parse(&sql, DialectType::DuckDB).unwrap();
            let Expression::Select(select) = ast else { panic!("expected SELECT") };
            if let Some(predicate) = select.where_clause {
                let predicate = polyglot_sql::generate(&predicate.this, DialectType::DuckDB).unwrap();
                assert!(predicate.contains("UPPER("), "{sql}");
                assert!(predicate.contains("region_code"), "{sql}");
            }
            if !query.contains("COUNT(*)") {
                let Expression::Alias(projection) = &select.expressions[0] else { panic!("missing output name: {sql}") };
                assert_eq!(projection.alias.name, if query.contains("AS label") { "label" } else { "region" });
                let expression = polyglot_sql::generate(&projection.this, DialectType::DuckDB).unwrap();
                assert!(expression.contains("UPPER("), "{sql}");
            }
        }
        // A host-authored visible relation has already applied the formula and
        // no longer exposes region_code. Do not expand it a second time.
        value["visible_source_sql"] = json!("SELECT UPPER(region_code) AS region FROM raw_orders");
        let snapshot = apply_view("", &value, false).unwrap();
        let sql = compile(&snapshot, "SELECT region FROM sales WHERE region = 'WEST'").unwrap();
        assert_eq!(sql.matches("UPPER(").count(), 1, "{sql}");
        assert!(!sql.contains("GROUP BY"), "{sql}");
    }

    #[test]
    fn measure_view_rewrites_nested_selects_in_statement_wrappers() {
        let snapshot = apply_view("", &declaration(), false).unwrap();
        for query in [
            "INSERT INTO totals SELECT AGGREGATE(revenue) FROM sales",
            "CREATE TABLE totals AS SELECT AGGREGATE(revenue) FROM sales",
            "COPY (SELECT AGGREGATE(revenue) FROM sales) TO '/tmp/totals.csv'",
            "UPDATE totals SET total = (SELECT AGGREGATE(revenue) FROM sales)",
            "DELETE FROM totals WHERE total > (SELECT AGGREGATE(revenue) FROM sales)",
        ] {
            let sql = compile(&snapshot, query).unwrap();
            assert!(
                sql.contains("raw_orders") && !sql.contains("AGGREGATE("),
                "{sql}"
            );
        }
    }

    #[test]
    fn measure_view_grouping_sets_resolve_aliases_and_joined_dimensions() {
        let snapshot = apply_view("", &declaration(), false).unwrap();
        for query in [
            "SELECT s.region, y.region, AGGREGATE(s.rows), GROUPING(s.region), GROUPING(y.region) FROM sales s JOIN (SELECT DISTINCT region FROM raw_orders) y ON s.region = y.region GROUP BY GROUPING SETS ((s.region), (y.region), ())",
            "SELECT region AS r, AGGREGATE(revenue), GROUPING(region) FROM sales GROUP BY ROLLUP(r) ORDER BY GROUPING(region), r NULLS LAST",
            "SELECT region, AGGREGATE(revenue), GROUPING(region) FROM sales GROUP BY ROLLUP(1) ORDER BY GROUPING(region), region NULLS LAST",
        ] {
            let graph = Snapshot::parse(&snapshot).unwrap().into_graph().unwrap();
            let sql = QueryRewriter::new(&graph).with_native_measure_helpers()
                .rewrite_with_dialect(query, DialectType::DuckDB).unwrap();
            assert!(sql.contains("GROUPING("), "{sql}");
            assert!(!sql.contains("_inner.r)") && !sql.contains("ROLLUP (1)"), "{sql}");
            if query.contains("ROLLUP") {
                assert!(sql.contains("GROUPING(sales.region) = 1"), "{sql}");
            }
        }
    }

    #[test]
    fn measure_view_subquery_dimensions_bind_only_outer_dependencies() {
        let snapshot = apply_view("", &declaration(), false).unwrap();
        for projection in [
            "(SELECT region)",
            "(SELECT region AS region)",
            "(SELECT s.region FROM (VALUES (1)) local_row(i))",
            "(SELECT 1) || region",
        ] {
            let sql = compile(
                &snapshot,
                &format!("SELECT {projection} AS x, revenue FROM sales s"),
            )
            .unwrap();
            assert!(sql.contains("GROUP BY \"s\".\"region\""), "{sql}");
            assert!(
                sql.contains("_inner.region") || sql.contains("_inner.\"region\""),
                "{sql}"
            );
        }
        for projection in [
            "(SELECT 1)",
            "(SELECT MAX(id) FROM raw_orders)",
            "(SELECT s.region FROM (VALUES ('local')) s(region))",
            "(SELECT region FROM (VALUES ('local')) local_row(region))",
        ] {
            let sql = compile(
                &snapshot,
                &format!("SELECT {projection} AS x, revenue FROM sales s"),
            )
            .unwrap();
            assert!(sql.contains("GROUP BY ()"), "{sql}");
        }
    }

    #[test]
    fn measure_view_visible_rows_preserve_authored_grain_without_preaggregating_metrics() {
        let mut value = declaration();
        value["visible_source_sql"] =
            json!("SELECT region, NULL AS revenue FROM raw_orders GROUP BY region LIMIT 2");
        let snapshot = apply_view("", &value, false).unwrap();
        let sql = compile(&snapshot, "SELECT COUNT(*) FROM sales").unwrap();
        assert!(sql.contains("GROUP BY region LIMIT 2"), "{sql}");
        let sql = compile(&snapshot, "SELECT AGGREGATE(revenue) FROM sales").unwrap();
        assert!(
            sql.contains("SELECT SUM(_inner.amount) FROM (SELECT id, region, amount"),
            "{sql}"
        );
        assert!(sql.contains("GROUP BY region LIMIT 2"), "{sql}");
        value["measures"] = json!([{"name":"revenue", "sql":"SUM(amount) OVER ()"}]);
        value["visible_source_sql"] =
            json!("SELECT region, SUM(amount) OVER () AS revenue FROM raw_orders");
        value["materialized_measures"] = json!(["revenue"]);
        let snapshot = apply_view("", &value, false).unwrap();
        let sql = compile(&snapshot, "SELECT region, revenue FROM sales").unwrap();
        assert!(!sql.contains("GROUP BY"), "{sql}");
        assert!(sql.contains("SUM(amount) OVER () AS revenue"), "{sql}");
        let sql = compile(&snapshot, "SELECT AGGREGATE(revenue) FROM sales").unwrap();
        assert!(sql.contains("SELECT SUM(_inner.\"revenue\") FROM (SELECT region, SUM(amount) OVER () AS revenue"), "{sql}");
        let sql = compile(&snapshot, "SELECT AGGREGATE(revenue) AT (ALL) FROM sales").unwrap();
        assert!(sql.contains("COUNT(DISTINCT __ys_window_value)"), "{sql}");
        assert!(!sql.contains("SUM(_inner.\"revenue\")"), "{sql}");
    }

    #[test]
    fn measure_view_visible_subquery_filters_rebind_only_outer_references() {
        let snapshot = apply_view("", &declaration(), false).unwrap();
        let sql = compile(&snapshot, "SELECT AGGREGATE(revenue) FROM sales o WHERE EXISTS (SELECT 1 FROM raw_orders s WHERE s.region = o.region AND s.amount = 50)").unwrap();
        assert!(sql.contains("s.region = _inner.region"), "{sql}");
        let sql = compile(&snapshot, "SELECT AGGREGATE(revenue) FROM sales o WHERE EXISTS (SELECT 1 FROM raw_orders o WHERE o.amount = 50)").unwrap();
        assert!(!sql.contains("_inner.amount = 50"), "{sql}");
        let sql = compile(&snapshot, "SELECT AGGREGATE(revenue) FROM sales v WHERE len(list_filter(['east'], lambda region: region = v.region)) = 1").unwrap();
        assert!(sql.contains("region = _inner.region"), "{sql}");
        assert!(!sql.contains("_inner.region = _inner.region"), "{sql}");
        let sql = compile(&snapshot, "SELECT AGGREGATE(revenue) FROM sales o WHERE EXISTS (SELECT 1 FROM raw_orders _inner WHERE _inner.region = o.region)").unwrap();
        assert!(sql.contains("__ys_outer.region = _inner.region"), "{sql}");
        assert!(sql.contains("__ys_outer.region = o.region"), "{sql}");
        assert!(compile(&snapshot, "SELECT AGGREGATE(revenue) FROM sales o WHERE EXISTS (SELECT 1 FROM raw_orders _inner WHERE _inner.amount = 50)").is_ok());
    }

    #[test]
    fn projected_materialized_and_virtual_measures_share_the_requested_grain() {
        let mut view = declaration();
        view["measures"] = json!([
            {"name": "regions", "sql": "COUNT(DISTINCT region)"},
            {"name": "net", "sql": "SUM(net_input)"}
        ]);
        view["materialized_measures"] = json!(["regions"]);
        view["visible_source_sql"] =
            json!("SELECT region, COUNT(DISTINCT region) AS regions, NULL AS net FROM raw_orders GROUP BY region");
        let snapshot = apply_view("", &view, false).unwrap();
        let sql = compile(&snapshot, "SELECT regions, net FROM sales").unwrap();
        assert!(sql.contains("COUNT(DISTINCT _inner.region)"), "{sql}");
        assert!(!sql.contains("_inner.regions"), "{sql}");
    }

    #[test]
    fn measure_view_quoted_model_and_field_names_bind() {
        let mut value = declaration();
        value["name"] = json!("Sales Report");
        value["measures"] = json!([{"name":"Gross Amount", "sql":"SUM(amount)"}]);
        let snapshot = apply_view("", &value, false).unwrap();
        let sql = compile(
            &snapshot,
            "SELECT AGGREGATE(\"Gross Amount\") FROM \"Sales Report\"",
        )
        .unwrap();
        assert!(sql.contains("SUM("), "{sql}");
        assert!(
            polyglot_sql::parse_one(&sql, DialectType::DuckDB).is_ok(),
            "{sql}"
        );
        value["measures"] = json!([{"name":"\"surrounded\"", "sql":"SUM(amount)"}]);
        let snapshot = apply_view("", &value, false).unwrap();
        let sql = compile(
            &snapshot,
            "SELECT AGGREGATE(\"\"\"surrounded\"\"\") FROM \"Sales Report\"",
        )
        .unwrap();
        assert!(sql.contains("SUM("), "{sql}");
        let sql = compile(&snapshot, "SELECT * FROM \"Sales Report\"").unwrap();
        assert!(sql.contains("AS \"\"\"surrounded\"\"\""), "{sql}");
        assert!(
            crate::semantic_input::dialects::parse(&sql, DialectType::DuckDB).is_ok(),
            "{sql}"
        );
    }

    #[test]
    fn measure_view_candidates_replace_only_their_kind_and_keep_old_snapshots() {
        let original = apply_view("", &declaration(), false).unwrap();
        assert!(apply_view(&original, &declaration(), false)
            .unwrap_err()
            .contains("already exists"));
        let mut replacement = declaration();
        replacement["name"] = json!("SALES");
        replacement["source_sql"] = json!("SELECT * FROM replacement_orders");
        let (updated, active) = apply(
            &original,
            "",
            "measure_view",
            &replacement.to_string(),
            true,
        )
        .unwrap();
        assert_eq!(active, "sales");
        assert!(compile(&updated, "SELECT AGGREGATE(revenue) FROM sales")
            .unwrap()
            .contains("replacement_orders"));
        assert!(!compile(&original, "SELECT AGGREGATE(revenue) FROM sales")
            .unwrap()
            .contains("replacement_orders"));
        replacement["measures"][0]["sql"] = json!("SUM(");
        assert!(apply_view(&original, &replacement, true).is_err());
        assert!(compile(&original, "SELECT AGGREGATE(revenue) FROM sales")
            .unwrap()
            .contains("raw_orders"));
        let ordinary = apply(
            "",
            "",
            "model",
            "MODEL sales FROM raw_orders (sum(amount) AS revenue)",
            false,
        )
        .unwrap()
        .0;
        assert!(apply_view(&ordinary, &declaration(), true)
            .unwrap_err()
            .contains("not a SQLCtx measure view"));
        assert!(apply(
            &original,
            "",
            "model",
            "MODEL sales FROM raw_orders (sum(amount) AS revenue)",
            true
        )
        .unwrap_err()
        .contains("SQLCtx measure view"));
        assert!(apply(&original, "", "drop_model", r#"["sales"]"#, false)
            .unwrap_err()
            .contains("DROP VIEW"));
        assert!(apply(&ordinary, "", "drop_measure_view", r#"["sales"]"#, false).is_err());
        let dropped = apply(
            &original,
            "sales",
            "drop_measure_view",
            r#"["sales"]"#,
            false,
        )
        .unwrap();
        assert!(Snapshot::parse(&dropped.0).unwrap().models.is_empty());
        assert!(dropped.1.is_empty());
    }

    #[test]
    fn measure_view_replacements_respect_named_selection_dependencies_and_reject_cycles() {
        let original = apply_view("", &declaration(), false).unwrap();
        let selected = apply(
            &original,
            "",
            "view",
            "report AS SELECT region, aov FROM sales",
            false,
        )
        .unwrap()
        .0;
        assert!(
            apply(&selected, "", "drop_measure_view", r#"["sales"]"#, false)
                .unwrap_err()
                .contains("report")
        );
        let mut replacement = declaration();
        replacement["measures"]
            .as_array_mut()
            .unwrap()
            .retain(|metric| metric["name"] != "aov");
        assert!(apply_view(&selected, &replacement, true)
            .unwrap_err()
            .contains("report"));
        let mut cyclic = declaration();
        cyclic["measures"] = json!([{"name":"a", "sql":"b + 1"}, {"name":"b", "sql":"a + 1"}]);
        assert!(apply_view(&original, &cyclic, true)
            .unwrap_err()
            .contains("Cyclic AS MEASURE declaration reference"));
        assert!(compile(&original, "SELECT AGGREGATE(aov) FROM sales").is_ok());
        let roundtrip = apply("", "", "import", &original, false).unwrap().0;
        assert_eq!(
            compile(&original, "SELECT AGGREGATE(aov) FROM sales").unwrap(),
            compile(&roundtrip, "SELECT AGGREGATE(aov) FROM sales").unwrap()
        );
    }

    #[test]
    fn measure_view_validates_names_source_grain_and_expression_boundaries() {
        for source in [
            "DELETE FROM raw_orders",
            "SELECT SUM(amount) FROM raw_orders",
            "SELECT * FROM raw_orders GROUP BY ALL",
            "SELECT * FROM raw_orders LIMIT 1",
            "SELECT * FROM raw_orders; SELECT * FROM other",
        ] {
            let mut value = declaration();
            value["source_sql"] = json!(source);
            assert!(apply_view("", &value, false).is_err(), "{source}");
        }
        for sql in [
            "amount, id",
            "SUM(amount) FROM other",
            "SUM(amount) ORDER BY amount",
        ] {
            let mut value = declaration();
            value["measures"][0]["sql"] = json!(sql);
            assert!(apply_view("", &value, false).is_err(), "{sql}");
        }
        let mut value = declaration();
        value["measures"][0]["name"] = json!("REGION");
        assert!(apply_view("", &value, false)
            .unwrap_err()
            .contains("unique"));
        value = declaration();
        value["dimensions"][0]["sql"] = json!("COUNT(*)");
        assert!(apply_view("", &value, false)
            .unwrap_err()
            .contains("dimension"));
    }
}
