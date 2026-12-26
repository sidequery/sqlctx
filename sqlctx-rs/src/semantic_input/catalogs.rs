//! Resolve named consumption contracts on the request copy only. An omitted
//! list takes its Explore default; an explicit empty list clears that default.
use std::collections::BTreeSet;

use polyglot_sql::expressions::{Column, Identifier};
use polyglot_sql::{DialectType, Expression};
use serde::Deserialize;
use serde_json::{json, Map, Value};

use super::{
    deserialize, dialects, invalid, object, QueryInput, SemanticInput, DESCRIPTIVE_FIELDS,
};
use crate::core::SemanticGraph;
use crate::error::{Result, SqlctxError};
use crate::sql::SemanticQuery;

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Explore {
    name: String,
    model: String,
    allowed_dimensions: Option<Vec<String>>,
    allowed_metrics: Option<Vec<String>>,
    allowed_filter_fields: Option<Vec<String>>,
    allowed_order_by: Option<Vec<String>>,
    #[serde(default)]
    default_dimensions: Vec<String>,
    #[serde(default)]
    default_metrics: Vec<String>,
    #[serde(default)]
    filters: Vec<String>,
    #[serde(default)]
    default_filters: Vec<String>,
    #[serde(default)]
    default_order_by: Vec<String>,
    default_limit: Option<usize>,
    max_limit: Option<usize>,
}

pub(super) struct Selection {
    explore: Explore,
    caller_order: bool,
    mandatory_count: usize,
    stored_filters: Vec<String>,
    stored_order: Vec<String>,
}

fn definition(
    entries: &[Value],
    catalog: &str,
    name: &str,
    visibility: bool,
) -> Result<Map<String, Value>> {
    let mut entry = entries
        .iter()
        .find(|entry| entry["name"] == name)
        .and_then(Value::as_object)
        .cloned()
        .ok_or_else(|| invalid(catalog, format!("Unknown {catalog} entry '{name}'")))?;
    if visibility
        && entry
            .get("visibility")
            .is_some_and(|v| !v.is_null() && v != "public")
    {
        return Err(invalid(catalog, format!("'{name}' is not public")));
    }
    for field in DESCRIPTIVE_FIELDS {
        entry.remove(*field);
    }
    entry.remove("description");
    entry.remove("label");
    Ok(entry)
}

const SAVED_LISTS: [&str; 5] = ["metrics", "dimensions", "filters", "segments", "order_by"];

fn apply_saved(
    graph: &SemanticGraph,
    request: &mut Map<String, Value>,
    name: &str,
    visibility: bool,
) -> Result<()> {
    let mut overrides = SAVED_LISTS
        .into_iter()
        .chain(["explore", "limit", "offset", "parameter_values", "timezone"])
        .filter(|key| request.contains_key(*key))
        .collect::<Vec<_>>();
    if request.get("ungrouped") == Some(&Value::Bool(true)) {
        overrides.push("ungrouped");
    }
    if !overrides.is_empty() {
        return Err(invalid(
            "query.saved_query",
            format!(
                "Saved query '{name}' is immutable; remove overrides for: {}",
                overrides.join(", ")
            ),
        ));
    }
    let mut saved = definition(graph.saved_queries(), "saved_queries", name, visibility)?;
    saved.remove("name");
    if let Some(metadata) = saved.remove("metadata") {
        let source = &metadata["metricflow"];
        if source["executable"] == false {
            let reason = source["compatibility_message"]
                .as_str()
                .unwrap_or("source syntax is not executable");
            return Err(invalid(
                "query.saved_query",
                format!("Saved query '{name}' cannot execute: {reason}"),
            ));
        }
    }
    // Saved lists are concrete (empty by default), even through an Explore.
    for key in SAVED_LISTS {
        request.insert(key.into(), saved.remove(key).unwrap_or_else(|| json!([])));
    }
    for key in ["explore", "limit", "parameters"] {
        if let Some(value) = saved.remove(key).filter(|value| !value.is_null()) {
            let target = if key == "parameters" {
                "parameter_values"
            } else {
                key
            };
            request.insert(target.into(), value);
        }
    }
    if let Some(key) = saved.keys().next() {
        return Err(invalid(
            "saved_queries",
            format!("Unknown saved query field '{key}'"),
        ));
    }
    Ok(())
}

pub(super) fn resolve(query: &str, input: &SemanticInput) -> Result<QueryInput> {
    // A plain structured request has no catalog overrides. Named requests
    // and explicit nulls still need the presence-aware resolver below.
    if query.trim_start().starts_with('{') {
        if let Ok(request) = serde_json::from_str::<QueryInput>(query) {
            return Ok(request);
        }
    }
    let raw = serde_json::from_str(query).map_err(|error| invalid("query", error))?;
    resolve_query(raw, &input.graph, input.input_dialect, false)
}

/// Native graph files are DuckDB-authored. Keep parameter values available
/// for the native segment renderer, which runs during SQL generation.
pub(crate) fn native_query(graph: &SemanticGraph, raw: Value) -> Result<SemanticQuery> {
    super::with_semantic_stack(|| {
        let mut payload = resolve_query(raw, graph, DialectType::DuckDB, false)?;
        super::prepare_query_expressions(&mut payload, graph, DialectType::DuckDB)?;
        qualify(&mut payload, graph)?;
        let parameters = std::mem::take(&mut payload.parameter_values);
        let calculations = std::mem::take(&mut payload.table_calculations);
        let attributes = payload.user_attributes.take();
        let visibility = payload.enforce_visibility;
        let mut query = SemanticQuery::from(payload).with_parameter_values(parameters);
        query.user_attributes = attributes;
        query.enforce_visibility = visibility;
        for name in calculations {
            let calculation = graph.get_table_calculation(&name).ok_or_else(|| {
                invalid(
                    "query.table_calculations",
                    format!("unknown table calculation: {name}"),
                )
            })?;
            query.table_calculations.push(calculation.clone());
        }
        Ok(query)
    })
    .map_err(|error| SqlctxError::Validation(error.to_string()))
}

fn resolve_query(
    raw: Value,
    graph: &SemanticGraph,
    input_dialect: DialectType,
    validating_definition: bool,
) -> Result<QueryInput> {
    let mut request = object(raw, "query")?;
    for key in ["explore", "saved_query", "table_calculations"] {
        if request.get(key).is_some_and(Value::is_null) {
            request.remove(key);
        }
    }
    if !request.contains_key("explore") && !request.contains_key("saved_query") {
        return deserialize(Value::Object(request), "query");
    }
    for key in SAVED_LISTS.into_iter().chain([
        "limit",
        "offset",
        "timezone",
        "parameter_values",
        "consumption_base_model",
    ]) {
        if request.get(key).is_some_and(Value::is_null) {
            request.remove(key);
        }
    }
    if request.contains_key("consumption_base_model") {
        return Err(invalid(
            "query.consumption_base_model",
            "Named contracts supply their own base model",
        ));
    }
    let visibility = request.get("enforce_visibility") == Some(&Value::Bool(true));
    let caller_order = request.contains_key("order_by");
    if let Some(name) = request.remove("saved_query") {
        let name: String = deserialize(name, "query.saved_query")?;
        apply_saved(graph, &mut request, &name, visibility)?;
        // No caller expressions can override a saved request. Its filters
        // and ordering belong to the source dialect of the definition.
        if let Some(Value::String(dialect)) = request.get("query_dialect") {
            dialects::parse_dialect(dialect)?;
            request.remove("query_dialect");
        }
    }
    let Some(name) = request.remove("explore") else {
        return deserialize(Value::Object(request), "query");
    };
    let name: String = deserialize(name, "query.explore")?;
    let mut raw = definition(graph.explores(), "explores", &name, visibility)?;
    raw.remove("metadata");
    let mut explore: Explore = deserialize(Value::Object(raw), "explores")?;
    let base = &explore.model;
    let model = graph
        .get_model(base)
        .filter(|model| model.name == *base)
        .ok_or_else(|| {
            invalid(
                "query.explore",
                format!("Explore base model not found: '{base}'"),
            )
        })?;
    if visibility
        && model
            .visibility
            .as_deref()
            .is_some_and(|value| value != "public")
    {
        return Err(SqlctxError::Security(format!(
            "Explore '{name}' base model '{base}' is not public"
        )));
    }
    request
        .entry("metrics")
        .or_insert_with(|| json!(explore.default_metrics));
    request
        .entry("dimensions")
        .or_insert_with(|| json!(explore.default_dimensions));
    let use_default_filters = !request.contains_key("filters");
    let use_default_order = !request.contains_key("order_by");
    let mut query: QueryInput = deserialize(Value::Object(request), "query")?;
    if !validating_definition
        && query.metrics.is_empty()
        && query.dimensions.is_empty()
        && (explore.allowed_dimensions.is_some() || explore.allowed_metrics.is_some())
    {
        return Err(invalid(
            "query.explore",
            format!("Explore '{name}' must select at least one metric or dimension"),
        ));
    }
    for (fields, metric, allowed, description) in [
        (
            &mut query.metrics,
            true,
            explore.allowed_metrics.as_ref(),
            "metric(s)",
        ),
        (
            &mut query.dimensions,
            false,
            explore.allowed_dimensions.as_ref(),
            "dimension(s)",
        ),
        (&mut query.segments, false, None, "segment(s)"),
    ] {
        for field in fields.iter_mut() {
            *field = explore.reference(field, metric, graph);
        }
        explore.check(fields.iter(), allowed, description, metric, graph)?;
    }
    query.limit = query.limit.or(explore.default_limit);
    if let (Some(limit), Some(max)) = (query.limit, explore.max_limit) {
        if limit > max {
            return Err(invalid(
                "query.limit",
                format!("Explore '{name}' limit {limit} exceeds max_limit {max}"),
            ));
        }
    }
    query.consumption_base_model = Some(base.clone());
    let mandatory_count = explore.filters.len();
    // Stored expressions and caller expressions can use different dialects.
    // Prepare each group once, then bind their normalized references together.
    let mut stored_filters = std::mem::take(&mut explore.filters);
    if use_default_filters {
        stored_filters.append(&mut explore.default_filters);
    }
    let mut stored_order = if use_default_order {
        std::mem::take(&mut explore.default_order_by)
    } else {
        Vec::new()
    };
    if !stored_filters.is_empty() || !stored_order.is_empty() {
        let mut stored = QueryInput {
            filters: stored_filters,
            order_by: stored_order,
            metrics: query.metrics.clone(),
            dimensions: query.dimensions.clone(),
            parameter_values: query.parameter_values.clone(),
            ..QueryInput::default()
        };
        super::prepare_query_expressions(&mut stored, graph, input_dialect)?;
        stored_filters = stored.filters;
        stored_order = stored.order_by;
    }
    query.catalog = Some(Selection {
        explore,
        caller_order,
        mandatory_count,
        stored_filters,
        stored_order,
    });
    Ok(query)
}

/// Project validation checks every definition without rendering a user's
/// policies or requiring an Explore to provide a default projection.
pub(crate) fn validate_definitions(
    graph: &SemanticGraph,
    context: &crate::runtime::QueryValidationContext,
    dialect: DialectType,
) -> Result<()> {
    use crate::runtime::validate_query_references;
    for (kind, entries) in [
        ("explore", graph.explores()),
        ("saved_query", graph.saved_queries()),
    ] {
        for entry in entries {
            let name = &entry["name"];
            let path = format!("{kind} {name}");
            if kind == "saved_query" && entry["metadata"]["metricflow"]["executable"] == false {
                if let Some(base) = entry["explore"].as_str() {
                    definition(graph.explores(), "explores", base, false)?;
                }
                continue;
            }
            let mut query =
                resolve_query(json!({(kind): name}), graph, dialect, kind == "explore")?;
            super::prepare_query_expressions(&mut query, graph, dialect)?;
            let mut metrics = query.metrics.clone();
            let mut dimensions = query.dimensions.clone();
            if let Some(selection) = &mut query.catalog {
                let explore = &selection.explore;
                if kind == "explore" {
                    for field in explore.allowed_metrics.iter().flatten() {
                        metrics.push(explore.reference(field, true, graph));
                    }
                    for field in explore.allowed_dimensions.iter().flatten() {
                        dimensions.push(explore.reference(field, false, graph));
                    }
                    for field in explore
                        .allowed_filter_fields
                        .iter()
                        .chain(&explore.allowed_order_by)
                        .flatten()
                    {
                        let field = explore.reference(field, true, graph);
                        let reference = std::slice::from_ref(&field);
                        if !validate_query_references(graph, reference, &[], context).is_empty()
                            && !validate_query_references(graph, &[], reference, context).is_empty()
                        {
                            return Err(invalid(
                                &path,
                                format!("Unknown filter or ordering field '{field}'"),
                            ));
                        }
                    }
                }
                // At declaration time the ordering belongs to this projection.
                selection.caller_order = true;
            }
            qualify(&mut query, graph)?;
            let errors = validate_query_references(graph, &metrics, &dimensions, context);
            if !errors.is_empty() {
                return Err(invalid(&path, errors.join(", ")));
            }
            for segment in &query.segments {
                if segment
                    .split_once('.')
                    .and_then(|(model, field)| graph.get_model(model)?.get_segment(field))
                    .is_none()
                {
                    return Err(invalid(&path, format!("Unknown segment '{segment}'")));
                }
            }
        }
    }
    Ok(())
}

impl Explore {
    fn reference(&self, name: &str, metric: bool, graph: &SemanticGraph) -> String {
        if name.contains(['.', '(', ' ']) || (metric && graph.get_metric(name).is_some()) {
            name.to_owned()
        } else {
            format!("{}.{name}", self.model)
        }
    }

    fn check<'a>(
        &self,
        fields: impl Iterator<Item = &'a String>,
        allowed: Option<&Vec<String>>,
        description: &str,
        metric: bool,
        graph: &SemanticGraph,
    ) -> Result<()> {
        let Some(allowed) = allowed else {
            return Ok(());
        };
        let allowed: BTreeSet<_> = allowed
            .iter()
            .map(|field| self.reference(field, metric, graph))
            .collect();
        let denied: Vec<_> = fields
            .filter(|field| !allowed.contains(*field))
            .cloned()
            .collect();
        if !denied.is_empty() {
            return Err(invalid(
                "query.explore",
                format!(
                    "Explore '{}' does not allow {description}: {}",
                    self.name,
                    denied.join(", ")
                ),
            ));
        }
        Ok(())
    }
}

/// Resolve the selected models before checking connectivity to the Explore.
/// Keep the path diagnostics in the caller so validation can report all errors.
#[cfg(feature = "python")]
pub(crate) fn selected_models(input: &str, query: &str) -> Result<BTreeSet<String>> {
    use super::policies::{outer_columns, Population};
    use crate::core::parse_semantic_expression;

    // Render selected segment templates in their declared dialect before
    // inspecting their columns, exactly as compilation does.
    let mut input = std::borrow::Cow::Owned(SemanticInput::decode_scoped(input, true)?);
    let request = resolve(query, &input)?;
    let request = super::prepare_query_input(request, &mut input)?;
    let graph = &input.graph;
    let mut population = Population::new(graph);
    for metric in &request.metrics {
        population.metric(metric, None)?;
    }
    for dimension in &request.dimensions {
        population.field(dimension)?;
    }
    for reference in &request.segments {
        let Some((model, name)) = reference.split_once('.') else {
            continue;
        };
        population.add_model(model);
        if let Some(segment) = graph.get_model(model).and_then(|m| m.get_segment(name)) {
            let expression = parse_semantic_expression(&segment.get_sql(model))?;
            for column in outer_columns(expression)? {
                if let Some(table) = column.table {
                    population.add_model(&table.name);
                }
            }
        }
    }
    Ok(population.models)
}

// A nested SELECT owns its source aliases. Keep explicit semantic correlations
// visible to the allowlist, even when the expression also contains local reads.
fn local_sources(node: &Value, names: &mut BTreeSet<String>) {
    match node {
        Value::Object(fields) if fields.len() == 1 && fields.contains_key("select") => {}
        Value::Object(fields) if fields.len() == 1 && fields.contains_key("table") => {
            for key in ["name", "alias"] {
                if let Some(name) = fields["table"][key]["name"].as_str() {
                    names.insert(name.to_owned());
                }
            }
        }
        Value::Object(fields) => fields.values().for_each(|v| local_sources(v, names)),
        Value::Array(values) => values.iter().for_each(|v| local_sources(v, names)),
        _ => {}
    }
}

pub(crate) struct Scope<'a> {
    pub base: &'a str,
    pub metric: &'a dyn Fn(&str) -> bool,
    pub model: &'a dyn Fn(&str) -> bool,
    pub quote_base: bool,
}

fn bind_columns(
    node: &mut Value,
    scope: &Scope<'_>,
    locals: Option<&BTreeSet<String>>,
    references: &mut BTreeSet<String>,
) -> Result<()> {
    match node {
        Value::Object(fields) if fields.len() == 1 && fields.contains_key("column") => {
            let mut column: Column = deserialize(fields["column"].clone(), "query.explore")?;
            let field = &column.name.name;
            if let Some(table) = &column.table {
                if table.name == scope.base
                    || (scope.model)(&table.name)
                    || !locals.is_some_and(|names| names.contains(&table.name))
                {
                    references.insert(format!("{}.{field}", table.name));
                }
            } else if locals.is_none() {
                if (scope.metric)(field) {
                    references.insert(field.clone());
                } else {
                    references.insert(format!("{}.{field}", scope.base));
                    column.table = Some(if scope.quote_base {
                        Identifier::quoted(scope.base)
                    } else {
                        Identifier::new(scope.base)
                    });
                    fields.insert("column".into(), json!(column));
                }
            }
        }
        Value::Object(fields) => {
            let mut names = BTreeSet::new();
            let locals = if fields.len() == 1 && fields.contains_key("select") {
                local_sources(&fields["select"], &mut names);
                if names.is_empty() {
                    locals
                } else {
                    Some(&names)
                }
            } else {
                locals
            };
            for child in fields.values_mut() {
                bind_columns(child, scope, locals, references)?;
            }
        }
        Value::Array(children) => {
            for child in children {
                bind_columns(child, scope, locals, references)?;
            }
        }
        _ => {}
    }
    Ok(())
}

fn bind(
    sql: &str,
    order: bool,
    graph: &SemanticGraph,
    base: &str,
    references: &mut BTreeSet<String>,
) -> Result<String> {
    let scope = Scope {
        base,
        metric: &|name| graph.get_metric(name).is_some(),
        model: &|name| graph.get_model(name).is_some(),
        quote_base: true,
    };
    let expression = parse_field(sql, order)?;
    render_field(expression, &scope, references)
}

pub(crate) fn parse_field(sql: &str, order: bool) -> Result<Expression> {
    if order {
        dialects::extract_fragment(
            &format!("SELECT 1 ORDER BY {sql}"),
            DialectType::DuckDB,
            dialects::Fragment::Order,
        )
    } else {
        dialects::extract_fragment(
            &format!("SELECT 1 WHERE {sql}"),
            DialectType::DuckDB,
            dialects::Fragment::Predicate,
        )
    }
}

pub(crate) fn render_field(
    expression: Expression,
    scope: &Scope<'_>,
    references: &mut BTreeSet<String>,
) -> Result<String> {
    let mut tree = json!(expression);
    bind_columns(&mut tree, scope, None, references)?;
    let expression: Expression = deserialize(tree, "query.explore")?;
    let rendered = dialects::generate_preserving_null_order(
        &expression,
        DialectType::DuckDB,
        DialectType::DuckDB,
    )?;
    Ok(rendered
        .strip_prefix("ORDER BY ")
        .unwrap_or(&rendered)
        .to_owned())
}

pub(super) fn qualify(query: &mut QueryInput, graph: &SemanticGraph) -> Result<()> {
    let Some(Selection {
        explore,
        caller_order,
        mandatory_count,
        stored_filters,
        stored_order,
    }) = query.catalog.take()
    else {
        return Ok(());
    };
    query.filters.splice(..0, stored_filters);
    query.order_by.extend(stored_order);
    let mut fields = BTreeSet::new();
    for (index, sql) in query.filters.iter_mut().enumerate() {
        *sql = bind(sql, false, graph, &explore.model, &mut fields)?;
        if index < mandatory_count {
            fields.clear();
        }
    }
    explore.check(
        fields.iter(),
        explore.allowed_filter_fields.as_ref(),
        "filter field(s)",
        true,
        graph,
    )?;
    fields.clear();
    let selected: Vec<_> = query
        .metrics
        .iter()
        .chain(&query.dimensions)
        .map(String::as_str)
        .collect();
    for sql in &mut query.order_by {
        let (field, suffix) = crate::sql::split_order_field(sql, &selected);
        let reference = explore.reference(field, true, graph);
        if selected.contains(&reference.as_str()) {
            *sql = format!("{reference} {suffix}").trim_end().to_owned();
            fields.insert(reference);
        } else {
            *sql = bind(sql, true, graph, &explore.model, &mut fields)?;
        }
    }
    explore.check(
        fields.iter(),
        explore.allowed_order_by.as_ref(),
        "ordering by",
        true,
        graph,
    )?;
    if caller_order {
        let unselected = fields
            .into_iter()
            .filter(|field| !selected.contains(&field.as_str()))
            .collect::<Vec<_>>();
        if !unselected.is_empty() {
            return Err(invalid(
                "query.order_by",
                format!(
                    "Explore '{}' ordering field(s) must be selected by the query: {}",
                    explore.name,
                    unselected.join(", ")
                ),
            ));
        }
    }
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn from_less_correlated_subquery_binds_outer_columns() {
        let scope = Scope {
            base: "orders",
            metric: &|_| false,
            model: &|name| name == "orders",
            quote_base: true,
        };
        let expr = parse_field("EXISTS (SELECT 1 WHERE secret_col = 'x')", false).unwrap();
        let mut refs = BTreeSet::new();
        let rendered = render_field(expr, &scope, &mut refs).unwrap();
        assert!(
            refs.contains("orders.secret_col"),
            "expected orders.secret_col in {refs:?} (rendered: {rendered})"
        );
    }

    #[test]
    fn explore_definition_accepts_explicit_null_visibility() {
        let entries = vec![serde_json::json!({
            "name": "sales",
            "model": "orders",
            "visibility": null
        })];
        let explore = definition(&entries, "explores", "sales", true).unwrap();
        assert_eq!(explore.get("name").and_then(Value::as_str), Some("sales"));
    }
}
