//! Request-scoped policy preparation over the complete semantic population.
//!
//! Prepare once before an aggregate plan splits a request into source queries.
//! Every child must retain these predicates so a policy on a denominator model
//! also constrains the numerator's joined population.

use std::collections::{BTreeSet, HashMap, HashSet};

use polyglot_sql::expressions::{
    Column, DateTimeField, Expression, ExtractFunc, Identifier, Literal,
};
use polyglot_sql::DialectType;
use serde_json::{Map, Value};

use crate::core::{
    parse_semantic_expression, Metric, MetricType, Model, SecurityPolicy, SemanticGraph,
};
use crate::error::{Result, SqlctxError};
use crate::sql::SemanticQuery;

#[derive(Debug, Clone, Default, serde::Serialize)]
pub(crate) struct ModelPolicies {
    pub security: Option<SecurityPolicy>,
    pub invariant_filters: Vec<String>,
    #[serde(skip)]
    source_dialect: Option<DialectType>,
}

use crate::core::PreparedPolicies;

pub(crate) fn active(graph: &SemanticGraph) -> bool {
    graph
        .models()
        .any(|model| model.security.is_some() || !model.invariant_filters.is_empty())
}

pub(crate) fn native(graph: &SemanticGraph) -> HashMap<String, ModelPolicies> {
    graph
        .models()
        .filter(|model| model.security.is_some() || !model.invariant_filters.is_empty())
        .map(|model| {
            (
                model.name.clone(),
                ModelPolicies {
                    security: model.security.clone(),
                    invariant_filters: model.invariant_filters.clone(),
                    source_dialect: Some(DialectType::DuckDB),
                },
            )
        })
        .collect()
}

/// Decode only policy declarations; the ordinary decoder still validates every
/// other model field. Keep this map beside the graph, keyed by canonical model.
#[cfg(test)]
fn decode(models: &[Value]) -> Result<HashMap<String, ModelPolicies>> {
    decode_with_dialect(models, DialectType::DuckDB)
}

pub(crate) fn decode_with_dialect(
    models: &[Value],
    source: DialectType,
) -> Result<HashMap<String, ModelPolicies>> {
    let mut policies = HashMap::new();
    for model in models {
        let dialect_name = model
            .get("metadata")
            .and_then(|metadata| {
                metadata
                    .get("ossie_target_dialect")
                    .or_else(|| metadata.get("ossie_expression_dialect"))
            })
            .and_then(Value::as_str);
        let source_dialect = dialect_name
            .map(super::dialects::parse_dialect)
            .transpose()?
            .unwrap_or(source);
        let name = model
            .get("name")
            .and_then(Value::as_str)
            .ok_or_else(|| SqlctxError::Validation("Policy model requires a name".into()))?;
        let security = match model.get("security") {
            Some(value) if !value.is_null() => {
                Some(serde_json::from_value(value.clone()).map_err(|error| {
                    SqlctxError::Validation(format!("Model '{name}' security: {error}"))
                })?)
            }
            _ => None,
        };
        let invariant_filters = match model.get("invariant_filters") {
            Some(value) if !value.is_null() => {
                serde_json::from_value(value.clone()).map_err(|error| {
                    SqlctxError::Validation(format!("Model '{name}' invariant filters: {error}"))
                })?
            }
            _ => Vec::new(),
        };
        policies.insert(
            name.to_owned(),
            ModelPolicies {
                security,
                invariant_filters,
                source_dialect: Some(source_dialect),
            },
        );
    }
    Ok(policies)
}

pub(crate) fn prepare(
    graph: &SemanticGraph,
    policies: &HashMap<String, ModelPolicies>,
    query: &SemanticQuery,
    user_attributes: Option<&Map<String, Value>>,
    enforce_visibility: bool,
    output_dialect: DialectType,
) -> Result<PreparedPolicies> {
    prepare_with_dialects(
        graph,
        policies,
        query,
        user_attributes,
        enforce_visibility,
        (output_dialect, output_dialect),
    )
    .map(|(prepared, _)| prepared)
}

pub(crate) fn prepare_for_rewrite(
    graph: &SemanticGraph,
    policies: &HashMap<String, ModelPolicies>,
    query: &SemanticQuery,
    user_attributes: Option<&Map<String, Value>>,
    enforce_visibility: bool,
    output_dialect: DialectType,
) -> Result<PreparedPolicies> {
    // The wrapper reparses a DuckDB intermediate before final target emission.
    prepare_with_dialects(
        graph,
        policies,
        query,
        user_attributes,
        enforce_visibility,
        (output_dialect, DialectType::DuckDB),
    )
    .map(|(prepared, _)| prepared)
}

/// Resolve the complete source population before authorizing or rendering
/// policies. Reference validation uses this path without any user attributes.
pub(super) fn resolve_population<'a>(
    graph: &'a SemanticGraph,
    policies: &HashMap<String, ModelPolicies>,
    query: &SemanticQuery,
    enforce_visibility: bool,
) -> Result<Population<'a>> {
    let mut population = Population::new(graph);
    if let Some(base) = &query.consumption_base_model {
        if graph.get_model(base).is_none() {
            return Err(SqlctxError::Validation(format!(
                "Explore base model not found: '{base}'"
            )));
        }
        population.add_model(base);
    }
    for reference in &query.metrics {
        population.metric(reference, None)?;
    }
    for reference in &query.dimensions {
        population.field(reference)?;
    }
    for reference in &query.segments {
        if let Some((model, name)) = reference.split_once('.') {
            population.add_model(model);
            if let Some(segment) = graph
                .get_model(model)
                .and_then(|model| model.get_segment(name))
            {
                population.expression(&segment.get_sql(model), Some(model))?;
            }
        }
    }
    for filter in &query.filters {
        population.expression(filter, None)?;
    }
    for order in &query.order_by {
        for column in order_columns(order, query)? {
            population.column(&column, None)?;
        }
    }

    // Include intermediate models on all required paths. Graph aggregate leaves
    // may belong to several models and must be checked together, not per child.
    let query_models = population.models.iter().cloned().collect();
    // Latest Ossie stitches independent metric populations; connectivity is
    // checked by its directed wide-table planner, not this legacy join gate.
    // Preserve the existing complete-path policy/visibility checks whenever
    // any control is active, including policies on an intermediate or otherwise
    // unselected model.
    let independent_ossie_populations = !enforce_visibility
        && policies
            .values()
            .all(|policy| policy.security.is_none() && policy.invariant_filters.is_empty())
        && graph.uses_ossie_wide_planner();
    if !independent_ossie_populations {
        for path in
            graph.population_paths(&query_models, query.consumption_base_model.as_deref())?
        {
            for step in path.steps {
                population.models.insert(step.from_model);
                population.models.insert(step.to_model);
            }
        }
    }

    for instance in &population.models {
        let Some(model) = graph.get_model(instance) else {
            continue;
        };
        // A source-less view can be retained for import and discovery, but
        // cannot participate in a query, even as an intermediate join.
        SemanticGraph::validate_model_source(model)?;
        for key in model.primary_keys() {
            crate::core::key_expression(model, &key, None, DialectType::DuckDB)?;
        }
        if query.use_preaggregations {
            SemanticGraph::validate_pre_aggregation_references(model)?;
        }
    }
    Ok(population)
}

fn expand_model_placeholder_for_policy(
    template: &str,
    instance: &str,
    source_dialect: DialectType,
) -> Result<String> {
    if !template.contains("{model}") {
        return Ok(template.to_owned());
    }
    let quoted_instance = super::dialects::configured(source_dialect)
        .generate(&Expression::Identifier(Identifier::quoted(instance)))
        .map_err(|error| SqlctxError::SqlGeneration(error.to_string()))?;
    // Protect Jinja tags while tokenizing SQL so `{model}` is expanded before
    // Jinja renders user attributes (preventing `{model}` attribute impersonation).
    let jinja_re = regex::Regex::new(r"\{\{[\s\S]*?\}\}|\{%[\s\S]*?%\}|\{#[\s\S]*?#\}").unwrap();
    let mut prefix = "__sqlctx_policy_jinja_".to_owned();
    while template.contains(&prefix) {
        prefix.push('_');
    }
    let mut tags = Vec::new();
    let masked = jinja_re.replace_all(template, |captures: &regex::Captures<'_>| {
        let token = format!("{prefix}{}__", tags.len());
        tags.push((token.clone(), captures[0].to_owned()));
        token
    });
    let mut expanded = crate::core::replace_model_placeholder_in_dialect(
        &masked,
        Some(&quoted_instance),
        source_dialect,
    )?;
    for (token, original) in tags {
        expanded = expanded.replace(&token, &original);
    }
    Ok(expanded)
}

pub(super) fn prepare_with_dialects(
    graph: &SemanticGraph,
    policies: &HashMap<String, ModelPolicies>,
    query: &SemanticQuery,
    user_attributes: Option<&Map<String, Value>>,
    enforce_visibility: bool,
    (output_dialect, emission_dialect): (DialectType, DialectType),
) -> Result<(PreparedPolicies, BTreeSet<String>)> {
    let population = resolve_population(graph, policies, query, enforce_visibility)?;
    if enforce_visibility {
        check_visibility(graph, query, &population.models, &population.metric_models)?;
    }
    let mut prepared = PreparedPolicies::default();
    for instance in &population.models {
        let Some(model) = graph.get_model(instance) else {
            continue;
        };
        // A role instance points at the canonical definition while retaining its
        // own SQL identity. Apply canonical policies to every used role instance.
        let Some(policy) = policies.get(&model.name) else {
            continue;
        };
        let source_dialect = policy.source_dialect.unwrap_or(DialectType::DuckDB);
        if let Some(security) = &policy.security {
            // Expand `{model}` before Jinja rendering so caller attributes
            // containing `{model}` cannot be substituted into the model name.
            let expanded_security = SecurityPolicy {
                access: security.access.clone(),
                row_filters: security
                    .row_filters
                    .iter()
                    .map(|template| {
                        expand_model_placeholder_for_policy(template, instance, source_dialect)
                    })
                    .collect::<Result<Vec<_>>>()?,
            };
            let rendered = expanded_security
                .render_for_model_with_dialect(instance, user_attributes, source_dialect)
                .map_err(|error| SqlctxError::Security(error.to_string()))?;
            if !rendered.is_empty() {
                let qualified = rendered
                    .iter()
                    .map(|filter| {
                        source_predicate(
                            &super::dialects::fragment(
                                filter,
                                source_dialect,
                                super::dialects::Fragment::Predicate,
                            )?,
                            instance,
                            model,
                            (output_dialect, emission_dialect),
                        )
                    })
                    .collect::<Result<Vec<_>>>()?;
                prepared.row_filters.insert(instance.clone(), qualified);
            }
        }
        if !policy.invariant_filters.is_empty() {
            let qualified = policy
                .invariant_filters
                .iter()
                .map(|filter| {
                    let expanded =
                        expand_model_placeholder_for_policy(filter, instance, source_dialect)?;
                    source_predicate(
                        &super::dialects::fragment(
                            &expanded,
                            source_dialect,
                            super::dialects::Fragment::Predicate,
                        )?,
                        instance,
                        model,
                        (output_dialect, emission_dialect),
                    )
                })
                .collect::<Result<Vec<_>>>()?;
            prepared
                .invariant_filters
                .insert(instance.clone(), qualified);
        }
    }
    Ok((prepared, population.models))
}

fn canonical_qualifier<'a>(graph: &SemanticGraph, name: &'a str) -> &'a str {
    if graph.get_model(name).is_some() {
        name
    } else if let Some(stripped) = name.strip_suffix("_cte") {
        if graph.get_model(stripped).is_some() {
            stripped
        } else {
            name
        }
    } else {
        name
    }
}

pub(super) struct Population<'a> {
    graph: &'a SemanticGraph,
    pub(super) models: BTreeSet<String>,
    metric_models: BTreeSet<String>,
    visited: HashSet<(Option<String>, String)>,
}

impl<'a> Population<'a> {
    pub(super) fn new(graph: &'a SemanticGraph) -> Self {
        Self {
            graph,
            models: BTreeSet::new(),
            metric_models: BTreeSet::new(),
            visited: HashSet::new(),
        }
    }

    pub(super) fn add_model(&mut self, model: &str) {
        let model = canonical_qualifier(self.graph, model);
        if self.graph.get_model(model).is_some() {
            self.models.insert(model.to_owned());
            if let Some(root) = self.graph.role_root_owner(model) {
                self.models.insert(root.to_owned());
            }
        }
    }

    fn resolve_metric(
        &self,
        reference: &str,
        context: Option<&str>,
    ) -> Result<Option<(Option<String>, Metric)>> {
        // Bare dependencies inside a model prefer that model's local metric.
        // Exact dotted graph identities still precede model-qualified parsing.
        if !reference.contains('.') {
            if let Some(model) = context {
                if let Some(metric) = self
                    .graph
                    .get_model(model)
                    .and_then(|definition| definition.get_metric(reference))
                {
                    return Ok(Some((Some(model.to_owned()), metric.clone())));
                }
            }
        }
        // Public graph identities may contain dots and take precedence over
        // model-qualified names, matching SQL metric reference resolution.
        if let Some(metric) = self.graph.get_metric(reference) {
            let owner = if matches!(
                metric.r#type,
                MetricType::Cohort | MetricType::Conversion | MetricType::Retention
            ) {
                Some(self.graph.population_metric_owner(reference, metric)?)
            } else {
                self.graph.metric_owner(reference).map(str::to_owned)
            };
            return Ok(Some((owner, metric.clone())));
        }
        if let Some((model, name)) = reference.split_once('.') {
            let model = canonical_qualifier(self.graph, model);
            return Ok(self.graph.get_model(model).and_then(|definition| {
                definition
                    .get_metric(name)
                    .map(|metric| (Some(model.to_owned()), metric.clone()))
            }));
        }
        let mut owners: Vec<_> = self
            .graph
            .models()
            .filter(|model| model.get_metric(reference).is_some())
            .collect();
        if owners.len() > 1 {
            owners.sort_by_key(|model| &model.name);
            return Err(SqlctxError::Validation(format!(
                "Ambiguous metric '{reference}' exists in multiple models: {}. Use model.metric syntax.",
                owners
                    .iter()
                    .map(|model| model.name.as_str())
                    .collect::<Vec<_>>()
                    .join(", "),
            )));
        }
        Ok(owners.first().map(|model| {
            (
                Some(model.name.clone()),
                model.get_metric(reference).unwrap().clone(),
            )
        }))
    }

    pub(super) fn metric(&mut self, reference: &str, context: Option<&str>) -> Result<()> {
        let Some((owner, metric)) = self.resolve_metric(reference, context)? else {
            return Ok(());
        };
        if !self.visited.insert((owner.clone(), metric.name.clone())) {
            return Ok(());
        }
        if let Some(owner) = &owner {
            self.add_model(owner);
            self.metric_models.insert(owner.clone());
        }
        match metric.r#type {
            MetricType::Ratio => {
                for reference in [metric.numerator.as_deref(), metric.denominator.as_deref()]
                    .into_iter()
                    .flatten()
                {
                    self.metric(reference, owner.as_deref())?;
                }
            }
            MetricType::TimeComparison => {
                if let Some(reference) = metric.base_metric.as_deref() {
                    self.metric(reference, owner.as_deref())?;
                }
            }
            MetricType::Cumulative => {
                if let Some(reference) = metric.base_metric.as_deref() {
                    self.metric(reference, owner.as_deref())?;
                }
                if let Some(sql) = metric
                    .window_expression
                    .as_deref()
                    .filter(|sql| *sql != "*")
                {
                    self.expression(sql, owner.as_deref())?;
                }
                if let Some(sql) = metric.sql.as_deref().filter(|sql| *sql != "*") {
                    if metric.agg.is_some() || metric.sql_is_complete {
                        for column in contextual_columns(sql, owner.as_deref())? {
                            if let Some(model) = column.table.as_ref() {
                                self.add_model(&model.name);
                            }
                        }
                    } else {
                        self.expression(sql, owner.as_deref())?;
                    }
                }
            }
            _ => {
                if let Some(sql) = metric.sql.as_deref().filter(|sql| *sql != "*") {
                    if metric.agg.is_some() || metric.sql_is_complete {
                        for column in contextual_columns(sql, owner.as_deref())? {
                            if let Some(model) = column.table.as_ref() {
                                self.add_model(&model.name);
                            }
                        }
                    } else {
                        self.expression(sql, owner.as_deref())?;
                    }
                }
            }
        }
        for filter in &metric.filters {
            self.expression(filter, owner.as_deref())?;
        }
        Ok(())
    }

    pub(super) fn field(&mut self, reference: &str) -> Result<()> {
        if let Some((model, name)) = reference.split_once('.') {
            let model = canonical_qualifier(self.graph, model);
            self.add_model(model);
            if let Some(sql) = self
                .graph
                .get_model(model)
                .and_then(|definition| {
                    definition
                        .get_dimension(name)
                        .or_else(|| definition.get_dimension(base_field(name)))
                })
                .and_then(|dimension| dimension.sql.clone())
            {
                self.expression(&sql, Some(model))?;
            }
        }
        Ok(())
    }

    fn expression(&mut self, sql: &str, context: Option<&str>) -> Result<()> {
        for column in contextual_columns(sql, context)? {
            self.column(&column, context)?;
        }
        Ok(())
    }

    pub(super) fn column(&mut self, column: &Column, context: Option<&str>) -> Result<()> {
        let table_name = column
            .table
            .as_ref()
            .map(|table| canonical_qualifier(self.graph, &table.name));
        let reference = table_name.map_or_else(
            || column.name.name.clone(),
            |table| format!("{table}.{}", column.name.name),
        );
        // An exact graph identity can contain a real model name as its prefix.
        // Resolve its dependencies before treating that prefix as a source.
        // Bare references retain their model context below.
        if reference.contains('.') && self.graph.get_metric(&reference).is_some() {
            return self.metric(&reference, context);
        }
        let model = table_name.or(context);
        if let Some(model) = model {
            self.add_model(model);
        }
        // Bare physical filter columns must not bind to unrelated model metrics.
        if model.is_some() || self.graph.get_metric(&reference).is_some() {
            self.metric(&reference, context)?;
        }
        Ok(())
    }
}

fn contextual_columns(sql: &str, context: Option<&str>) -> Result<Vec<Column>> {
    let scoped_sql =
        context.map(|model| sql.replace("{model}", &format!("\"{}\"", model.replace('"', "\"\""))));
    outer_columns(parse_semantic_expression(
        scoped_sql.as_deref().unwrap_or(sql),
    )?)
}

fn base_field(field: &str) -> &str {
    field.rsplit_once("__").map_or(field, |(field, _)| field)
}

fn check_visibility(
    graph: &SemanticGraph,
    query: &SemanticQuery,
    candidates: &BTreeSet<String>,
    metric_models: &BTreeSet<String>,
) -> Result<()> {
    let check_graph_metric = |reference: &str| -> Result<bool> {
        let Some(metric) = graph.get_metric(reference) else {
            return Ok(false);
        };
        if !metric.public {
            return Err(SqlctxError::Security(format!(
                "Field '{reference}' is not public"
            )));
        }
        Ok(true)
    };
    let check = |model: &str, name: &str| -> Result<()> {
        let model = canonical_qualifier(graph, model);
        let Some(model_definition) = graph.get_model(model) else {
            return Ok(());
        };
        // Filter/order binding prefers an exact declared field, including names
        // containing __. Projection inputs are checked separately below.
        let name = if model_definition.get_dimension(name).is_some()
            || model_definition.get_metric(name).is_some()
        {
            name
        } else {
            base_field(name)
        };
        let public = model_definition
            .get_dimension(name)
            .map(|dimension| dimension.public)
            .or_else(|| {
                model_definition
                    .get_metric(name)
                    .map(|metric| metric.public)
            })
            .unwrap_or(false);
        if !public {
            return Err(SqlctxError::Security(format!(
                "Field '{model}.{name}' is not public"
            )));
        }
        Ok(())
    };
    // Check metrics and dimensions in separate loops so a public graph metric
    // sharing a name with a private model dimension cannot mask the dimension.
    for reference in &query.metrics {
        if check_graph_metric(reference)? {
            continue;
        }
        if let Some((model, name)) = reference.split_once('.') {
            check(model, name)?;
        } else {
            let matching_models: Vec<&String> = candidates
                .iter()
                .filter(|model| {
                    graph
                        .get_model(model)
                        .is_some_and(|def| def.get_metric(reference).is_some())
                })
                .collect();
            if matching_models.is_empty() {
                for model in candidates {
                    check(model, reference)?;
                }
            } else {
                for model in matching_models {
                    check(model, reference)?;
                }
            }
        }
    }
    let check_dimension = |model: &str, name: &str| -> Result<()> {
        check(model, name)?;
        // A real time projection must also honor the base dimension's
        // visibility. An exact public name does not invent a missing base.
        let base = base_field(name);
        if base != name
            && graph
                .get_model(canonical_qualifier(graph, model))
                .is_some_and(|definition| definition.get_dimension(base).is_some())
        {
            check(model, base)?;
        }
        Ok(())
    };
    for reference in &query.dimensions {
        if let Some((model, name)) = reference.split_once('.') {
            check_dimension(model, name)?;
        } else {
            let matching_models: Vec<&String> = candidates
                .iter()
                .filter(|model| {
                    graph.get_model(model).is_some_and(|def| {
                        def.get_dimension(reference).is_some()
                            || def.get_dimension(base_field(reference)).is_some()
                    })
                })
                .collect();
            if matching_models.is_empty() {
                for model in candidates {
                    check(model, reference)?;
                }
            } else {
                for model in matching_models {
                    check_dimension(model, reference)?;
                }
            }
        }
    }
    for reference in &query.segments {
        if let Some((model, name)) = reference.split_once('.') {
            let model = canonical_qualifier(graph, model);
            if graph
                .get_model(model)
                .and_then(|model| model.get_segment(name))
                .is_some_and(|segment| !segment.public)
            {
                return Err(SqlctxError::Security(format!(
                    "Segment '{reference}' is not public"
                )));
            }
        }
    }
    // A query that names its own grain receives a default time dimension only
    // for metrics needing a time axis. Stay conservative: once any selected
    // metric needs one, check every metric model's default.
    let grain_is_explicit = query.explicit_projection || !query.dimensions.is_empty();
    let selects_time_axis_metric = || {
        query.metrics.iter().any(|reference| {
            if let Some(metric) = graph.get_metric(reference) {
                return metric.requires_time_axis();
            }
            let (owners, name): (Vec<&str>, &str) = match reference.split_once('.') {
                Some((model, name)) => (vec![model], name),
                None => (candidates.iter().map(String::as_str).collect(), reference),
            };
            owners.into_iter().any(|model| {
                graph
                    .get_model(model)
                    .and_then(|model| model.get_metric(name))
                    .is_some_and(|metric| metric.requires_time_axis())
            })
        })
    };
    if !query.skip_default_time_dimensions && (!grain_is_explicit || selects_time_axis_metric()) {
        for model in metric_models {
            if let Some(default_time) = graph
                .get_model(model)
                .and_then(|model| model.default_time_dimension.as_deref())
            {
                let has_time = query
                    .dimensions
                    .iter()
                    .filter_map(|reference| reference.split_once('.'))
                    .any(|(owner, field)| {
                        owner == model
                            && graph
                                .get_model(owner)
                                .and_then(|model| model.get_dimension(base_field(field)))
                                .is_some_and(|dimension| {
                                    dimension.r#type == crate::core::DimensionType::Time
                                })
                    });
                if !has_time {
                    check(model, default_time)?;
                }
            }
        }
    }
    let mut columns = Vec::new();
    for filter in &query.filters {
        columns.extend(visibility_columns(parse_semantic_expression(filter)?)?);
    }
    for order in &query.order_by {
        columns.extend(order_columns_for_visibility(order, query)?);
    }
    for column in columns {
        let resolved_table = column
            .table
            .as_ref()
            .map(|table| canonical_qualifier(graph, &table.name));
        let reference = resolved_table.map_or_else(
            || column.name.name.clone(),
            |table| format!("{table}.{}", column.name.name),
        );
        if reference.contains('.') && check_graph_metric(&reference)? {
            continue;
        }
        if let Some(model) = resolved_table.filter(|model| graph.get_model(model).is_some()) {
            check(model, &column.name.name)?;
        } else {
            if check_graph_metric(&column.name.name)? {
                continue;
            }
            let matching_models: Vec<&String> = candidates
                .iter()
                .filter(|model| {
                    graph.get_model(model).is_some_and(|def| {
                        def.get_dimension(&column.name.name).is_some()
                            || def.get_dimension(base_field(&column.name.name)).is_some()
                            || def.get_metric(&column.name.name).is_some()
                    })
                })
                .collect();
            if matching_models.is_empty() {
                // Fail closed: an undeclared column referenced under enforce_visibility
                // is not public on any participating model.
                for model in candidates {
                    check(model, &column.name.name)?;
                }
            } else {
                for model in matching_models {
                    check(model, &column.name.name)?;
                }
            }
        }
    }
    Ok(())
}

pub(super) fn order_columns(order: &str, query: &SemanticQuery) -> Result<Vec<Column>> {
    let expression = parse_order_expression(order, query)?;
    outer_columns(expression)
}

fn order_columns_for_visibility(order: &str, query: &SemanticQuery) -> Result<Vec<Column>> {
    let expression = parse_order_expression(order, query)?;
    visibility_columns(expression)
}

fn parse_order_expression(order: &str, query: &SemanticQuery) -> Result<Expression> {
    let known: Vec<_> = query
        .metrics
        .iter()
        .chain(&query.dimensions)
        .map(String::as_str)
        .collect();
    let (field, suffix) = crate::sql::split_order_field(order, &known);
    let framed = if known.contains(&field) {
        // Selected fields are semantic names, including names with spaces.
        // Quote only this parser input, leaving the request's binding keys intact.
        let quote = |name: &str| format!("\"{}\"", name.replace('"', "\"\""));
        let field = field.split_once('.').map_or_else(
            || quote(field),
            |(model, field)| format!("{}.{}", quote(model), quote(field)),
        );
        format!("{field} {suffix}")
    } else {
        order.to_owned()
    };
    #[cfg(target_arch = "wasm32")]
    crate::wasm_sql_guard::check(&framed, DialectType::DuckDB)?;
    polyglot_sql::parse_one(&format!("SELECT 1 ORDER BY {framed}"), DialectType::DuckDB)
        .map_err(|error| SqlctxError::SqlParse(error.to_string()))
}

/// Extract columns referenced in an expression, including inside correlated and
/// FROM-less subqueries (e.g., `EXISTS (SELECT 1 WHERE secret_ssn = 'x')`).
/// Columns bound exclusively to a nested subquery's own FROM/JOIN table aliases
/// are skipped, while outer/correlated and FROM-less subquery columns are kept.
fn visibility_columns(expression: Expression) -> Result<Vec<Column>> {
    if let Expression::Column(column) = expression {
        return Ok(vec![*column]);
    }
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
    fn visit(
        value: &Value,
        root: bool,
        locals: Option<&BTreeSet<String>>,
        columns: &mut Vec<Column>,
    ) -> Result<()> {
        match value {
            Value::Object(fields) => {
                let kind = (fields.len() == 1).then(|| fields.keys().next().unwrap().as_str());
                if kind == Some("column") {
                    let column: Column = serde_json::from_value(fields["column"].clone())
                        .map_err(|error| SqlctxError::SqlParse(error.to_string()))?;
                    let shadowed = match &column.table {
                        Some(table) => locals.is_some_and(|names| names.contains(&table.name)),
                        None => locals.is_some(),
                    };
                    if !shadowed {
                        columns.push(column);
                    }
                    return Ok(());
                }
                let mut names = BTreeSet::new();
                let child_locals = if !root && kind == Some("select") {
                    local_sources(&fields["select"], &mut names);
                    if names.is_empty() {
                        locals
                    } else {
                        Some(&names)
                    }
                } else {
                    locals
                };
                for child in fields.values() {
                    visit(child, false, child_locals, columns)?;
                }
            }
            Value::Array(values) => {
                for child in values {
                    visit(child, false, locals, columns)?;
                }
            }
            _ => {}
        }
        Ok(())
    }
    let ast = serde_json::to_value(expression)
        .map_err(|error| SqlctxError::SqlParse(error.to_string()))?;
    let mut columns = Vec::new();
    visit(&ast, true, None, &mut columns)?;
    Ok(columns)
}

pub(super) fn outer_columns(expression: Expression) -> Result<Vec<Column>> {
    if let Expression::Column(column) = expression {
        return Ok(vec![*column]);
    }
    fn visit(value: &Value, root: bool, columns: &mut Vec<Column>) -> Result<()> {
        match value {
            Value::Object(fields) => {
                let kind = (fields.len() == 1).then(|| fields.keys().next().unwrap().as_str());
                if !root && matches!(kind, Some("select" | "subquery")) {
                    return Ok(());
                }
                if kind == Some("column") {
                    columns.push(
                        serde_json::from_value(fields["column"].clone())
                            .map_err(|error| SqlctxError::SqlParse(error.to_string()))?,
                    );
                } else {
                    for child in fields.values() {
                        visit(child, false, columns)?;
                    }
                }
            }
            Value::Array(values) => {
                for child in values {
                    visit(child, false, columns)?;
                }
            }
            _ => {}
        }
        Ok(())
    }
    let ast = serde_json::to_value(expression)
        .map_err(|error| SqlctxError::SqlParse(error.to_string()))?;
    let mut columns = Vec::new();
    visit(&ast, true, &mut columns)?;
    Ok(columns)
}

fn unsupported_predicate() -> SqlctxError {
    SqlctxError::UnsupportedSemanticFeatures {
        capabilities: vec!["policy.unqualified_output_expression".into()],
    }
}

/// DuckDB counts crossings of calendar boundaries. Subtracting the timestamps
/// first would count elapsed time instead, admitting a different population.
/// Keep the result parseable in DuckDB for the rewrite path's intermediate SQL.
fn postgres_date_diff(expression: Expression) -> Result<Expression> {
    let (unit, start, end) = match &expression {
        Expression::Function(f)
            if !f.quoted
                && !f.distinct
                && (f.name.eq_ignore_ascii_case("date_diff")
                    || f.name.eq_ignore_ascii_case("datediff")) =>
        {
            let [unit, start, end] = f.args.as_slice() else {
                return Err(unsupported_predicate());
            };
            let Some(Literal::String(unit)) = crate::core::literal(unit) else {
                return Err(unsupported_predicate());
            };
            (unit.to_ascii_lowercase(), start, end)
        }
        Expression::DateDiff(f) => (
            format!("{:?}", f.unit.ok_or_else(unsupported_predicate)?).to_ascii_lowercase(),
            &f.expression,
            &f.this,
        ),
        _ => return Err(unsupported_predicate()),
    };
    let render = |expr: &Expression| {
        polyglot_sql::generate(expr, DialectType::DuckDB)
            .map_err(|error| SqlctxError::SqlGeneration(error.to_string()))
    };
    let start = render(start)?;
    let end = render(end)?;
    let years = format!("(EXTRACT(YEAR FROM {end}) - EXTRACT(YEAR FROM {start}))");
    let days = format!("(CAST({end} AS DATE) - CAST({start} AS DATE))");
    let diff = match unit.as_str() {
        "year" | "years" => years,
        "quarter" | "quarters" => {
            format!("{years} * 4 + EXTRACT(QUARTER FROM {end}) - EXTRACT(QUARTER FROM {start})")
        }
        "month" | "months" => {
            format!("{years} * 12 + EXTRACT(MONTH FROM {end}) - EXTRACT(MONTH FROM {start})")
        }
        "day" | "days" => days,
        // DuckDB counts full seven-day intervals between the two dates.
        "week" | "weeks" => format!("TRUNC({days} / 7.0)"),
        _ => {
            let (part, scale) = match unit.as_str() {
                "hour" | "hours" => ("hour", "/ 3600"),
                "minute" | "minutes" => ("minute", "/ 60"),
                "second" | "seconds" => ("second", ""),
                "millisecond" | "milliseconds" => ("milliseconds", "* 1000"),
                "microsecond" | "microseconds" => ("microseconds", "* 1000000"),
                _ => return Err(unsupported_predicate()),
            };
            let boundary = |value: &str| {
                // DuckDB resolves repeated local hours to standard time. The
                // common type of COALESCE restores the zone only for zoned
                // inputs. For finer units preserve both instants, promoting
                // DATE to plain timestamp with a zero interval.
                if part == "hour" {
                    format!("COALESCE(DATE_TRUNC('hour', CAST({value} AS TIMESTAMP)), {value})")
                } else {
                    format!("DATE_TRUNC('{part}', ({value}) + INTERVAL '0 seconds')")
                }
            };
            format!(
                "EXTRACT(EPOCH FROM ({} - {})) {scale}",
                boundary(&end),
                boundary(&start)
            )
        }
    };
    parse_semantic_expression(&format!("CAST({diff} AS BIGINT)"))
}

/// Resolve policy fields against the source CTE without rewriting SQL text.
/// Subquery scopes retain their own columns and literals remain byte-exact.
fn source_predicate(
    predicate: &str,
    instance: &str,
    model: &Model,
    (output_dialect, emission_dialect): (DialectType, DialectType),
) -> Result<String> {
    fn expand(value: &mut Value, instance: &str, model: &Model, dimensions: bool) -> Result<()> {
        match value {
            Value::Object(fields) => {
                let kind = (fields.len() == 1).then(|| fields.keys().next().unwrap().as_str());
                if matches!(kind, Some("select" | "subquery")) {
                    return Ok(());
                }
                if kind == Some("column") {
                    let mut column: Column = serde_json::from_value(fields["column"].clone())
                        .map_err(|error| SqlctxError::SqlParse(error.to_string()))?;
                    if column
                        .table
                        .as_ref()
                        .is_some_and(|table| table.name != instance && table.name != model.name)
                    {
                        return Err(SqlctxError::UnsupportedSemanticFeatures {
                            capabilities: vec!["policy.cross_model_predicate".into()],
                        });
                    }
                    if dimensions {
                        if let Some(dimension) = model.get_dimension(&column.name.name) {
                            if let Some(sql) = &dimension.sql {
                                let expanded_dim_sql = expand_model_placeholder_for_policy(
                                    sql,
                                    instance,
                                    DialectType::DuckDB,
                                )?;
                                let expression = parse_semantic_expression(&expanded_dim_sql)?;
                                let mut replacement = serde_json::to_value(expression)
                                    .map_err(|error| SqlctxError::SqlParse(error.to_string()))?;
                                expand(&mut replacement, instance, model, false)?;
                                *value = replacement;
                                return Ok(());
                            }
                        }
                    }
                    column.table = None;
                    fields.insert(
                        "column".into(),
                        serde_json::to_value(column)
                            .map_err(|error| SqlctxError::SqlParse(error.to_string()))?,
                    );
                } else {
                    for child in fields.values_mut() {
                        expand(child, instance, model, dimensions)?;
                    }
                }
            }
            Value::Array(values) => {
                for child in values {
                    expand(child, instance, model, dimensions)?;
                }
            }
            _ => {}
        }
        Ok(())
    }
    let predicate = qualify_predicate(predicate, instance, &model.name)?;
    let mut ast = serde_json::to_value(parse_semantic_expression(&predicate)?)
        .map_err(|error| SqlctxError::SqlParse(error.to_string()))?;
    expand(&mut ast, instance, model, true)?;
    // Validate children first so a supported date operation cannot conceal
    // unsupported SQL in either argument.
    fn prepare_target(value: &mut Value, postgres: bool) -> Result<()> {
        match value {
            Value::Object(fields) => {
                for child in fields.values_mut() {
                    prepare_target(child, postgres)?;
                }
            }
            Value::Array(values) => {
                for child in values {
                    prepare_target(child, postgres)?;
                }
            }
            _ => {}
        }
        if let Value::Object(fields) = value {
            let kind = (fields.len() == 1).then(|| fields.keys().next().unwrap().as_str());
            if postgres && matches!(kind, Some("raw" | "timestamp_diff")) {
                return Err(unsupported_predicate());
            }
            if postgres && matches!(kind, Some("date_diff" | "function")) {
                let is_date_diff = kind == Some("date_diff")
                    || fields["function"]["name"].as_str().is_some_and(|name| {
                        name.eq_ignore_ascii_case("date_diff")
                            || name.eq_ignore_ascii_case("datediff")
                    });
                if is_date_diff {
                    let expression = serde_json::from_value(value.clone())
                        .map_err(|error| SqlctxError::SqlParse(error.to_string()))?;
                    *value = serde_json::to_value(postgres_date_diff(expression)?)
                        .map_err(|error| SqlctxError::SqlGeneration(error.to_string()))?;
                    return Ok(());
                }
            }
            if postgres && kind == Some("year") {
                let Expression::Year(year) = serde_json::from_value(value.clone())
                    .map_err(|error| SqlctxError::SqlParse(error.to_string()))?
                else {
                    unreachable!()
                };
                *value = serde_json::to_value(Expression::Extract(Box::new(ExtractFunc {
                    this: year.this,
                    field: DateTimeField::Year,
                })))
                .map_err(|error| SqlctxError::SqlGeneration(error.to_string()))?;
            }
        }
        Ok(())
    }
    prepare_target(&mut ast, output_dialect == DialectType::PostgreSQL)?;
    let expression: Expression =
        serde_json::from_value(ast).map_err(|error| SqlctxError::SqlParse(error.to_string()))?;
    super::dialects::emit(expression, DialectType::DuckDB, emission_dialect)
}

fn qualify_predicate(predicate: &str, model: &str, canonical_model: &str) -> Result<String> {
    fn qualify(value: &mut Value, model: &str, canonical_model: &str) -> Result<()> {
        match value {
            Value::Object(fields) => {
                let kind = (fields.len() == 1).then(|| fields.keys().next().unwrap().as_str());
                if matches!(kind, Some("select" | "subquery")) {
                    return Ok(());
                }
                if kind == Some("column") {
                    let mut column: Column = serde_json::from_value(fields["column"].clone())
                        .map_err(|error| SqlctxError::SqlParse(error.to_string()))?;
                    if column
                        .table
                        .as_ref()
                        .is_none_or(|table| table.name == canonical_model)
                    {
                        column.table = Some(Identifier::quoted(model));
                    }
                    fields.insert(
                        "column".into(),
                        serde_json::to_value(column)
                            .map_err(|error| SqlctxError::SqlParse(error.to_string()))?,
                    );
                } else {
                    for child in fields.values_mut() {
                        qualify(child, model, canonical_model)?;
                    }
                }
            }
            Value::Array(values) => {
                for child in values {
                    qualify(child, model, canonical_model)?;
                }
            }
            _ => {}
        }
        Ok(())
    }
    let expression = parse_semantic_expression(predicate).map_err(|error| {
        SqlctxError::Security(format!(
            "Policy predicate for model '{model}' failed to parse: {error}"
        ))
    })?;
    let mut ast = serde_json::to_value(expression)
        .map_err(|error| SqlctxError::SqlParse(error.to_string()))?;
    qualify(&mut ast, model, canonical_model)?;
    let expression: Expression =
        serde_json::from_value(ast).map_err(|error| SqlctxError::SqlParse(error.to_string()))?;
    polyglot_sql::generate(&expression, DialectType::DuckDB)
        .map_err(|error| SqlctxError::SqlGeneration(error.to_string()))
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::core::{Dimension, Model, Relationship, Segment};
    use serde_json::json;

    fn graph() -> SemanticGraph {
        let mut graph = SemanticGraph::new();
        graph
            .add_model(
                Model::new("orders", "id")
                    .with_table("orders")
                    .with_metric(Metric::sum("revenue", "amount"))
                    .with_segment(Segment::new("enterprise", "accounts.tier = 'enterprise'"))
                    .with_relationship(
                        Relationship::many_to_one("accounts").with_keys("account_id", "id"),
                    ),
            )
            .unwrap();
        graph
            .add_model(
                Model::new("accounts", "id")
                    .with_table("accounts")
                    .with_metric(Metric::sum("quota", "quota"))
                    .with_dimension(Dimension::categorical("tier")),
            )
            .unwrap();
        graph
            .add_metric(Metric::ratio("ratio", "orders.revenue", "accounts.quota"))
            .unwrap();
        graph
    }

    #[test]
    fn visibility_distinguishes_exact_filter_fields_from_projection_grains() {
        for base in ["created", "created__internal"] {
            for private in ["base", "exact", "neither"] {
                let field = format!("{base}__day");
                let input = json!({
                    "version": 1, "input_dialect": "duckdb",
                    "models": [{"name": "orders", "table": "orders",
                        "dimensions": [
                            {"name": base, "type": "time", "granularity": "day",
                             "sql": "timestamp", "public": private != "base"},
                            {"name": field, "type": "categorical",
                             "sql": "label", "public": private != "exact"}
                        ],
                        "metrics": [{"name": "count", "agg": "count"}]
                    }]
                });
                let compile = |query: Value| {
                    super::super::compile_with_semantic_input(
                        &input.to_string(),
                        &query.to_string(),
                    )
                };
                let projection = compile(json!({
                    "metrics": ["orders.count"],
                    "dimensions": [format!("orders.{field}")],
                    "enforce_visibility": true
                }));
                if private == "neither" {
                    assert!(projection.is_ok(), "{projection:?}");
                } else {
                    assert!(matches!(projection, Err(SqlctxError::Security(_))));
                }
                let filter = compile(json!({
                    "metrics": ["orders.count"],
                    "filters": [format!("orders.{field} = 'public'")],
                    "enforce_visibility": true
                }));
                if private == "exact" {
                    assert!(matches!(filter, Err(SqlctxError::Security(_))));
                } else {
                    let sql = filter.unwrap();
                    assert!(sql.contains("label"), "{sql}");
                    assert!(!sql.contains("timestamp"), "{sql}");
                }
            }
        }
    }

    #[test]
    fn cube_measure_placeholders_preserve_raw_and_semantic_population() {
        let mut graph = SemanticGraph::new();
        graph
            .add_model(Model::new("orders", "id").with_table("orders").with_metric(
                Metric::sum("amount", "{model}.amount").with_filter("{model}.amount >= 100"),
            ))
            .unwrap();
        let mut population = Population::new(&graph);
        population.metric("orders.amount", None).unwrap();
        assert_eq!(population.models, BTreeSet::from(["orders".into()]));
        assert_eq!(population.visited.len(), 1);
        let columns = contextual_columns("{model}.amount >= 100", Some("orders")).unwrap();
        assert_eq!(columns[0].table.as_ref().unwrap().name, "orders");
        assert_eq!(columns[0].name.name, "amount");
    }

    #[test]
    fn whole_ratio_population_receives_both_models_policies() {
        let graph = graph();
        let policies = decode(&[
            json!({"name":"orders", "invariant_filters":["not deleted"]}),
            json!({"name":"accounts", "security":{"row_filters":["tenant = {{ user.tenant }}"]}, "invariant_filters":["active"]}),
        ]).unwrap();
        let attrs = json!({"tenant":1});
        let prepared = prepare(
            &graph,
            &policies,
            &SemanticQuery::new().with_metrics(vec!["ratio".into()]),
            attrs.as_object(),
            false,
            DialectType::DuckDB,
        )
        .unwrap();
        assert!(prepared.has_row_filters());
        assert!(prepared.invariant_filters["orders"][0].contains("deleted"));
        assert!(prepared.invariant_filters["accounts"][0].contains("active"));
        assert!(prepared.row_filters["accounts"][0].contains("tenant = 1"));
        assert!(prepare(
            &graph,
            &policies,
            &SemanticQuery::new().with_metrics(vec!["ratio".into()]),
            None,
            false,
            DialectType::DuckDB
        )
        .is_err());
    }

    #[test]
    fn policy_output_preserves_predicates_across_dialects() {
        let graph = graph();
        let policies = decode(&[json!({
            "name":"orders", "security":{"row_filters":["tenant = {{ user.tenant }}"]},
            "invariant_filters":["not deleted"]
        })])
        .unwrap();
        let query = SemanticQuery::new().with_metrics(vec!["orders.revenue".into()]);
        let attributes = json!({"tenant": 1});
        let prepared = prepare(
            &graph,
            &policies,
            &query,
            attributes.as_object(),
            false,
            DialectType::PostgreSQL,
        )
        .unwrap();
        assert!(prepared.row_filters["orders"][0].contains("tenant = 1"));
        assert!(prepared.invariant_filters["orders"][0].contains("deleted"));
        for dialect in [
            DialectType::BigQuery,
            DialectType::Snowflake,
            DialectType::MySQL,
        ] {
            let prepared = prepare(
                &graph,
                &policies,
                &query,
                attributes.as_object(),
                false,
                dialect,
            )
            .unwrap();
            assert!(prepared.row_filters["orders"][0].contains("tenant = 1"));
            assert!(prepared.invariant_filters["orders"][0].contains("deleted"));
        }
    }

    #[test]
    fn policy_qualification_keeps_subquery_local_columns() {
        let filter =
            qualify_predicate("id IN (SELECT id FROM allowed)", "orders", "orders").unwrap();
        assert!(filter.contains("\"orders\".id"), "{filter}");
        assert!(filter.contains("SELECT id FROM allowed"), "{filter}");
        assert!(!filter.contains("SELECT \"orders\".id"), "{filter}");
    }

    #[test]
    fn canonical_policy_qualifiers_follow_role_instances() {
        let filter = qualify_predicate(
            "accounts.tenant = 1 AND label = 'accounts.tenant'",
            "buyer",
            "accounts",
        )
        .unwrap();
        assert!(filter.contains("\"buyer\".tenant = 1"), "{filter}");
        assert!(
            filter.contains("\"buyer\".label = 'accounts.tenant'"),
            "{filter}"
        );
    }

    #[test]
    fn source_policy_expands_dimensions_without_touching_subqueries_or_literals() {
        let model = Model::new("accounts", "id")
            .with_dimension(Dimension::categorical("tenant").with_sql("tenant_id"));
        let filter = source_predicate(
            "accounts.tenant = 1 AND label = 'accounts.tenant' AND id IN (SELECT id FROM allowed)",
            "buyer",
            &model,
            (DialectType::DuckDB, DialectType::DuckDB),
        )
        .unwrap();
        assert!(filter.contains("tenant_id = 1"), "{filter}");
        assert!(filter.contains("label = 'accounts.tenant'"), "{filter}");
        assert!(filter.contains("SELECT id FROM allowed"), "{filter}");
        assert!(!filter.contains("buyer"), "{filter}");
    }

    #[test]
    fn postgres_predicate_emits_year_in_target_syntax() {
        let model = Model::new("orders", "id");
        let predicate = source_predicate(
            "year(occurred) = 2025",
            "orders",
            &model,
            (DialectType::PostgreSQL, DialectType::PostgreSQL),
        )
        .unwrap();
        assert!(predicate.to_uppercase().contains("EXTRACT"), "{predicate}");
        assert!(!predicate.to_uppercase().contains("YEAR("), "{predicate}");
        assert!(polyglot_sql::parse_one(
            &format!("SELECT 1 WHERE {predicate}"),
            DialectType::PostgreSQL,
        )
        .is_ok());
    }

    #[test]
    fn postgres_date_diff_rejects_dynamic_units_before_intermediate_emission() {
        let graph = graph();
        let policies = decode(&[json!({
            "name":"orders", "invariant_filters":[
                "date_diff(unit_name, TIMESTAMP '2025-01-01 23:59:00', TIMESTAMP '2025-01-02 00:01:00') = 1"
            ]
        })]).unwrap();
        let query = SemanticQuery::new().with_metrics(vec!["orders.revenue".into()]);
        for result in [
            prepare(
                &graph,
                &policies,
                &query,
                None,
                false,
                DialectType::PostgreSQL,
            ),
            prepare_for_rewrite(
                &graph,
                &policies,
                &query,
                None,
                false,
                DialectType::PostgreSQL,
            ),
        ] {
            assert!(matches!(
                result,
                Err(SqlctxError::UnsupportedSemanticFeatures { .. })
            ));
        }
    }

    #[test]
    fn segment_dependencies_require_joined_model_policy() {
        let graph = graph();
        let policies = decode(&[json!({"name":"accounts", "security":{}})]).unwrap();
        let mut query = SemanticQuery::new().with_metrics(vec!["orders.revenue".into()]);
        query.segments = vec!["orders.enterprise".into()];
        assert!(matches!(
            prepare(&graph, &policies, &query, None, false, DialectType::DuckDB),
            Err(SqlctxError::Security(_))
        ));
    }

    #[test]
    fn unrelated_policy_does_not_require_attributes() {
        let graph = graph();
        let policies = decode(&[json!({"name":"accounts", "security":{}})]).unwrap();
        assert!(prepare(
            &graph,
            &policies,
            &SemanticQuery::new().with_metrics(vec!["orders.revenue".into()]),
            None,
            false,
            DialectType::DuckDB
        )
        .is_ok());
    }
    #[test]
    fn independent_ossie_populations_keep_native_and_active_control_gates() {
        for latest in [false, true] {
            let mut graph = SemanticGraph::new();
            for name in ["orders", "returns", "unselected"] {
                let mut model = Model::new(name, "id")
                    .with_table(name)
                    .with_metric(Metric::sum("total", "amount"));
                if latest {
                    model.metadata = Some(json!({
                        "ossie_schema_revision": crate::adapters::ossie::LATEST_SCHEMA_REVISION
                    }));
                }
                graph.add_model(model).unwrap();
            }
            let query = SemanticQuery::new()
                .with_metrics(vec!["orders.total".into(), "returns.total".into()]);
            let no_policies = HashMap::new();
            assert_eq!(
                prepare(
                    &graph,
                    &no_policies,
                    &query,
                    None,
                    false,
                    DialectType::DuckDB
                )
                .is_ok(),
                latest
            );
            assert!(prepare(
                &graph,
                &no_policies,
                &query,
                None,
                true,
                DialectType::DuckDB
            )
            .is_err());
            for control in [
                json!({"name": "unselected", "security": {}}),
                json!({"name": "unselected", "invariant_filters": ["id > 0"]}),
            ] {
                let policies = decode(&[control]).unwrap();
                assert!(
                    prepare(&graph, &policies, &query, None, false, DialectType::DuckDB).is_err()
                );
            }
        }
    }

    #[test]
    fn cte_suffix_qualifiers_do_not_bypass_policies_or_visibility() {
        let graph = graph();
        let policies = decode(&[json!({
            "name": "accounts",
            "security": {"access": false}
        })])
        .unwrap();
        let query = SemanticQuery::new()
            .with_metrics(vec!["orders.revenue".into()])
            .with_filters(vec!["accounts_cte.tier = 'vip'".into()]);
        assert!(matches!(
            prepare(&graph, &policies, &query, None, false, DialectType::DuckDB),
            Err(SqlctxError::Security(_))
        ));
    }

    #[test]
    fn from_less_subquery_and_undeclared_columns_fail_closed_under_visibility() {
        let mut graph = SemanticGraph::new();
        let mut orders = Model::new("orders", "id")
            .with_table("orders")
            .with_dimension(Dimension::categorical("region"))
            .with_metric(Metric::sum("revenue", "amount"));
        let mut ssn = Dimension::categorical("ssn");
        ssn.public = false;
        orders.dimensions.push(ssn);
        graph.add_model(orders).unwrap();

        let policies = HashMap::new();
        // FROM-less correlated subquery referencing private column must fail closed.
        let subq = SemanticQuery::new()
            .with_metrics(vec!["orders.revenue".into()])
            .with_filters(vec!["EXISTS (SELECT 1 WHERE ssn = '123')".into()]);
        assert!(matches!(
            prepare(&graph, &policies, &subq, None, true, DialectType::DuckDB),
            Err(SqlctxError::Security(_))
        ));
        // Undeclared physical column must fail closed.
        let undeclared = SemanticQuery::new()
            .with_metrics(vec!["orders.revenue".into()])
            .with_filters(vec!["orders.raw_secret_col = 'x'".into()]);
        assert!(matches!(
            prepare(
                &graph,
                &policies,
                &undeclared,
                None,
                true,
                DialectType::DuckDB
            ),
            Err(SqlctxError::Security(_))
        ));
    }

    #[test]
    fn model_placeholder_expanded_before_jinja_prevents_tenant_impersonation() {
        let graph = graph();
        let policies = decode(&[json!({
            "name": "orders",
            "security": {
                "row_filters": ["{model}.region = {{ user.tenant }}"]
            }
        })])
        .unwrap();
        let query = SemanticQuery::new().with_metrics(vec!["orders.revenue".into()]);
        let user = json!({"tenant": "{model}"}).as_object().unwrap().clone();
        let prepared = prepare(
            &graph,
            &policies,
            &query,
            Some(&user),
            false,
            DialectType::DuckDB,
        )
        .unwrap();
        let predicates = &prepared.row_filters["orders"];
        assert!(
            predicates.iter().any(|p| p.contains("'{model}'")),
            "expected literal '{{model}}', got {predicates:?}"
        );
    }

    #[test]
    fn cumulative_metric_and_generic_pg_functions_and_null_invariants() {
        let mut graph = graph();
        let mut cum = Metric::new("running_rev");
        cum.r#type = MetricType::Cumulative;
        cum.base_metric = Some("orders.revenue".into());
        graph.add_metric(cum).unwrap();

        let policies = decode(&[json!({
            "name": "orders",
            "invariant_filters": null,
            "security": {
                "row_filters": ["region = current_setting('app.tenant')"]
            }
        })])
        .unwrap();
        let query = SemanticQuery::new().with_metrics(vec!["running_rev".into()]);
        // Missing attributes must fail closed because cumulative metric discovers `orders`.
        assert!(matches!(
            prepare(
                &graph,
                &policies,
                &query,
                None,
                false,
                DialectType::PostgreSQL
            ),
            Err(SqlctxError::Security(_))
        ));
        // With user attributes, generic PG function current_setting must succeed.
        let user = Map::new();
        let prepared = prepare(
            &graph,
            &policies,
            &query,
            Some(&user),
            false,
            DialectType::PostgreSQL,
        )
        .unwrap();
        assert!(prepared.row_filters.contains_key("orders"));
    }

    #[test]
    fn exact_public_double_underscore_dimension_needs_no_base() {
        let source = r#"
models:
  - name: orders
    table: raw_orders
    primary_key: id
    dimensions:
      - {name: literal__month, type: categorical, sql: category}
    metrics:
      - {name: total, agg: count}
"#;
        let query = "metrics: [orders.total]\ndimensions: [orders.literal__month]\nenforce_visibility: true";
        let sql = crate::runtime::compile_with_yaml_query(source, query).unwrap();
        assert!(sql.contains("category"), "{sql}");
        assert!(crate::runtime::validate_query_with_yaml(source, query)
            .unwrap()
            .is_empty());
    }
}
