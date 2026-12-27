//! SemanticGraph: stores models and finds join paths

use std::collections::{HashMap, HashSet, VecDeque};

use crate::core::extract_dependencies;
use crate::core::model::{DimensionType, Metric, MetricType, Model, RelationshipType};
use crate::core::Parameter;
use crate::core::TableCalculation;
use crate::error::{Result, SqlctxError};

/// A step in a join path
#[derive(Debug, Clone)]
pub struct JoinStep {
    pub from_model: String,
    pub to_model: String,
    pub from_key: String,
    pub to_key: String,
    pub from_keys: Vec<String>,
    pub to_keys: Vec<String>,
    pub relationship_type: RelationshipType,
    /// Stable identity of the declared relationship edge.
    pub edge_id: Option<String>,
    /// Custom SQL join condition (overrides FK/PK join)
    pub custom_condition: Option<String>,
}

impl JoinStep {
    /// Replace both sides in one pass, leaving quoted SQL and comments intact.
    /// Reverse edges use the same operation with the two placeholders swapped.
    pub(crate) fn bind_aliases(sql: &str, from: &str, to: &str) -> Result<String> {
        use polyglot_sql::{dialects::Dialect, DialectType, TokenType};
        let tokens = Dialect::get(DialectType::DuckDB)
            .tokenize(sql)
            .map_err(|err| SqlctxError::SqlParse(err.to_string()))?;
        let mut chars: Vec<_> = sql.chars().collect();
        for window in tokens.windows(3).rev() {
            if window[0].token_type != TokenType::LBrace
                || window[2].token_type != TokenType::RBrace
            {
                continue;
            }
            let span = window[0].span.start..window[2].span.end;
            let alias = match chars[span.clone()].iter().collect::<String>().as_str() {
                "{from}" => from,
                "{to}" => to,
                _ => continue,
            };
            chars.splice(span, alias.chars());
        }
        Ok(chars.into_iter().collect())
    }

    // Limit commutation to two qualified columns. In particular never
    // normalize whitespace or swap operands inside SQL strings/comments.
    fn same_condition(left: Option<&str>, right: Option<&str>) -> bool {
        let (Some(left), Some(right)) = (left, right) else {
            return left.is_none() && right.is_none();
        };
        if left.trim() == right.trim() {
            return true;
        }
        // Match terms from the front. An AND inside a quoted identifier is
        // part of that identifier, never the separator between key pairs.
        static EQUALITY: once_cell::sync::Lazy<regex::Regex> = once_cell::sync::Lazy::new(|| {
            let column = r#"\{(?:from|to)\}\s*\.\s*(?:[a-zA-Z_][a-zA-Z_0-9]*|"(?:[^"]|"")+")"#;
            regex::Regex::new(&format!(
                r"^\s*({column})\s*=\s*({column})\s*(?:((?i:AND))\b|$)"
            ))
            .unwrap()
        });
        let (mut l, mut r) = (left, right);
        loop {
            let (Some(a), Some(b)) = (EQUALITY.captures(l), EQUALITY.captures(r)) else {
                return false;
            };
            if !((a[1] == b[2] && a[2] == b[1]) || (a[1] == b[1] && a[2] == b[2])) {
                return false;
            }
            match (a.get(3), b.get(3)) {
                (None, None) => return true,
                (Some(end_l), Some(end_r)) => {
                    l = &l[end_l.end()..];
                    r = &r[end_r.end()..];
                }
                _ => return false,
            }
        }
    }

    fn equivalent(&self, other: &Self) -> bool {
        self.from_model == other.from_model
            && self.to_model == other.to_model
            && self.relationship_type == other.relationship_type
            && self.edge_id == other.edge_id
            && Self::same_condition(
                self.custom_condition.as_deref(),
                other.custom_condition.as_deref(),
            )
            && (self.custom_condition.is_some()
                || (self.from_keys == other.from_keys && self.to_keys == other.to_keys))
    }

    /// Check if this join step causes fan-out (row multiplication)
    /// Fan-out occurs when joining from "one" side to "many" side
    pub fn causes_fan_out(&self) -> bool {
        matches!(
            self.relationship_type,
            RelationshipType::OneToMany | RelationshipType::ManyToMany | RelationshipType::Cross
        )
    }
}

/// A complete join path between two models
#[derive(Debug, Clone)]
pub struct JoinPath {
    pub steps: Vec<JoinStep>,
}

impl JoinPath {
    pub fn is_empty(&self) -> bool {
        self.steps.is_empty()
    }

    /// Check if any step in the path causes fan-out
    pub fn has_fan_out(&self) -> bool {
        self.steps.iter().any(|s| s.causes_fan_out())
    }

    /// Get all models that are on the "many" side of a fan-out join
    /// These models' metrics need symmetric aggregate handling
    pub fn fan_out_models(&self) -> Vec<&str> {
        self.steps
            .iter()
            .filter(|s| s.causes_fan_out())
            .map(|s| s.to_model.as_str())
            .collect()
    }

    /// Get the first model where fan-out occurs (the boundary)
    pub fn fan_out_boundary(&self) -> Option<&str> {
        self.steps
            .iter()
            .find(|s| s.causes_fan_out())
            .map(|s| s.to_model.as_str())
    }
}

/// Edge in the adjacency list: target, keys, relationship type, custom SQL, edge identity.
type AdjacencyEdge = (
    String,
    Vec<String>,
    Vec<String>,
    RelationshipType,
    Option<String>,
    Option<String>,
);

/// The semantic graph holds all models and their relationships
#[derive(Debug, Default, Clone)]
pub struct SemanticGraph {
    models: HashMap<String, Model>,
    metrics: HashMap<String, Metric>,
    model_metrics: HashMap<String, Metric>,
    table_calculations: HashMap<String, TableCalculation>,
    explores: Vec<serde_json::Value>,
    saved_queries: Vec<serde_json::Value>,
    parameters: HashMap<String, Parameter>,
    /// Adjacency list: model -> edges
    adjacency: HashMap<String, Vec<AdjacencyEdge>>,
    has_directed_edges: bool,
    /// Query instances remain separate from their canonical model declarations.
    role_models: HashMap<String, String>,
    role_owners: HashMap<String, String>,
    relationship_instances: HashMap<(String, String), String>,
    /// Graph-level metadata payload (e.g. format-specific import/export state).
    metadata: Option<serde_json::Value>,
    /// Explicit scope supplied by a semantic handoff, independent of SQL references.
    metric_owners: HashMap<String, String>,
    strict_metric_scope: bool,
    // Mixed directories retain each imported declaration's original scope
    // without changing native models in the same graph.
    scoped_models: HashSet<String>,
    scoped_metrics: HashSet<String>,
}

impl SemanticGraph {
    pub fn new() -> Self {
        Self::default()
    }

    pub fn set_metric_scopes(&mut self, owners: HashMap<String, String>) -> Result<()> {
        for (metric, owner) in &owners {
            if !self.metrics.contains_key(metric) || !self.models.contains_key(owner) {
                return Err(SqlctxError::InvalidConfig(format!(
                    "Invalid metric owner: {metric} -> {owner}"
                )));
            }
        }
        self.metric_owners = owners;
        self.strict_metric_scope = true;
        Ok(())
    }

    pub(crate) fn set_mixed_metric_scopes(
        &mut self,
        owners: HashMap<String, String>,
        models: HashSet<String>,
        metrics: HashSet<String>,
    ) -> Result<()> {
        self.set_metric_scopes(owners)?;
        self.strict_metric_scope = false;
        self.scoped_models = models;
        self.scoped_metrics = metrics;
        Ok(())
    }

    pub(crate) fn strict_model(&self, model: &str) -> bool {
        self.strict_metric_scope
            || self
                .scoped_models
                .contains(self.role_models.get(model).map_or(model, String::as_str))
    }

    pub(crate) fn strict_metric(&self, metric: &str) -> bool {
        self.strict_metric_scope || self.scoped_metrics.contains(metric)
    }

    pub fn metric_owner(&self, metric: &str) -> Option<&str> {
        if self.strict_metric(metric) {
            return self.metric_owners.get(metric).map(String::as_str);
        }
        // File imports and persisted catalogs retain dataset ownership on the declaration.
        crate::adapters::ossie::dataset_metric_field(self.metrics.get(metric)?)
            .map(|(owner, _)| owner)
    }

    /// Resolve population ownership identically before policy preparation and SQL generation.
    pub(crate) fn population_metric_owner(
        &self,
        reference: &str,
        metric: &Metric,
    ) -> Result<String> {
        if let Some(owner) = self.metric_owner(reference) {
            return Ok(owner.to_string());
        }
        // Match the public Python entity-dimension inference contract. Do not
        // guess from table count, event literals, or unrelated output columns.
        let mut owners: Vec<_> = self
            .models()
            .filter(|model| {
                metric
                    .entity
                    .as_deref()
                    .is_some_and(|entity| model.get_dimension(entity).is_some())
            })
            .map(|model| model.name.clone())
            .collect();
        owners.sort();
        match owners.len() {
            1 => Ok(owners.pop().unwrap()),
            0 => Err(SqlctxError::UnsupportedSemanticFeatures {
                capabilities: vec![if metric.r#type == MetricType::Cohort {
                    "metric.cohort_owner".into()
                } else {
                    format!("metric.graph_scope.{reference}")
                }],
            }),
            _ if metric.r#type == MetricType::Retention => Err(SqlctxError::Validation(format!(
                "Ambiguous model for retention metric '{reference}': entity '{}' exists in multiple models: {}",
                metric.entity.as_deref().unwrap(), owners.join(", ")
            ))),
            _ => Err(SqlctxError::AmbiguousReference {
                field: metric.entity.clone().unwrap(),
                models: owners.join(", "),
            }),
        }
    }

    pub(crate) fn uses_ossie_wide_planner(&self) -> bool {
        !self.models.is_empty()
            && self.models().all(|model| {
                crate::adapters::ossie::supports_dataset_metrics(
                    model
                        .metadata
                        .as_ref()
                        .and_then(|metadata| metadata["ossie_schema_revision"].as_str()),
                )
            })
    }

    pub fn has_strict_metric_scope(&self) -> bool {
        self.strict_metric_scope
    }

    fn validate_model(model: &Model) -> Result<()> {
        Self::validate_model_source(model)?;
        Self::validate_unique_model_names(model)?;
        Self::validate_default_time_dimension(model)?;
        Self::validate_pre_aggregation_references(model)
    }

    pub(crate) fn validate_model_source(model: &Model) -> Result<()> {
        if model.table.is_none() && model.sql.is_none() && model.source_uri.is_none() {
            return Err(SqlctxError::Validation(format!(
                "Model '{}' must have one of 'table', 'sql', or 'source_uri' defined",
                model.name
            )));
        }

        Ok(())
    }

    fn validate_unique_model_names(model: &Model) -> Result<()> {
        let mut seen = HashSet::new();
        for dimension in &model.dimensions {
            if !seen.insert(dimension.name.as_str()) {
                return Err(SqlctxError::Validation(format!(
                    "Model '{}' has duplicate dimension '{}'",
                    model.name, dimension.name
                )));
            }
        }

        let mut seen = HashSet::new();
        for metric in &model.metrics {
            if !seen.insert(metric.name.as_str()) {
                return Err(SqlctxError::Validation(format!(
                    "Model '{}' has duplicate metric '{}'",
                    model.name, metric.name
                )));
            }
        }

        let mut seen = HashSet::new();
        for segment in &model.segments {
            if !seen.insert(segment.name.as_str()) {
                return Err(SqlctxError::Validation(format!(
                    "Model '{}' has duplicate segment '{}'",
                    model.name, segment.name
                )));
            }
        }

        let mut seen = HashSet::new();
        for preagg in &model.pre_aggregations {
            if !seen.insert(preagg.name.as_str()) {
                return Err(SqlctxError::Validation(format!(
                    "Model '{}' has duplicate pre-aggregation '{}'",
                    model.name, preagg.name
                )));
            }
        }

        Ok(())
    }

    fn validate_default_time_dimension(model: &Model) -> Result<()> {
        let Some(default_time_dimension) = model.default_time_dimension.as_deref() else {
            return Ok(());
        };
        let Some(dimension) = model.get_dimension(default_time_dimension) else {
            return Err(SqlctxError::Validation(format!(
                "Model '{}' default_time_dimension '{}' does not reference a dimension",
                model.name, default_time_dimension
            )));
        };
        if dimension.r#type != DimensionType::Time {
            return Err(SqlctxError::Validation(format!(
                "Model '{}' default_time_dimension '{}' must reference a time dimension",
                model.name, default_time_dimension
            )));
        }
        Ok(())
    }

    pub(crate) fn validate_pre_aggregation_references(model: &Model) -> Result<()> {
        for preagg in &model.pre_aggregations {
            if let Some(measures) = preagg.measures.as_ref() {
                for measure in measures {
                    if model.get_metric(measure).is_none() {
                        return Err(SqlctxError::Validation(format!(
                            "Pre-aggregation '{}.{}' references unknown measure '{}'",
                            model.name, preagg.name, measure
                        )));
                    }
                }
            }

            if let Some(dimensions) = preagg.dimensions.as_ref() {
                for dimension in dimensions {
                    if model.get_dimension(dimension).is_none()
                        && !model.is_foreign_key_dimension(dimension)
                    {
                        return Err(SqlctxError::Validation(format!(
                            "Pre-aggregation '{}.{}' references unknown dimension '{}'",
                            model.name, preagg.name, dimension
                        )));
                    }
                }
            }

            if let Some(time_dimension) = preagg.time_dimension.as_deref() {
                let Some(dimension) = model.get_dimension(time_dimension) else {
                    return Err(SqlctxError::Validation(format!(
                        "Pre-aggregation '{}.{}' references unknown time_dimension '{}'",
                        model.name, preagg.name, time_dimension
                    )));
                };
                if dimension.r#type != DimensionType::Time {
                    return Err(SqlctxError::Validation(format!(
                        "Pre-aggregation '{}.{}' time_dimension '{}' must reference a time dimension",
                        model.name, preagg.name, time_dimension
                    )));
                }
            }
        }

        Ok(())
    }

    /// Add a model to the graph
    pub fn add_model(&mut self, model: Model) -> Result<()> {
        Self::validate_model(&model)?;
        self.insert_model(model)
    }

    /// Keep imported view names and edges available for binding. Source and
    /// rollup validity are checked on the resolved query population instead.
    pub(crate) fn add_query_model(&mut self, model: Model) -> Result<()> {
        Self::validate_unique_model_names(&model)?;
        Self::validate_default_time_dimension(&model)?;
        self.insert_model(model)
    }

    fn insert_model(&mut self, model: Model) -> Result<()> {
        let name = model.name.clone();
        if self.models.contains_key(&name) {
            return Err(SqlctxError::Validation(format!(
                "Model '{name}' already exists"
            )));
        }

        self.index_model_metrics(&model);

        self.models.insert(name.clone(), model);
        if let Err(error) = self.rebuild_adjacency() {
            self.models.remove(&name);
            self.rebuild_model_metric_index();
            self.rebuild_adjacency()?;
            return Err(error);
        }
        Ok(())
    }

    /// Add or replace a model in the graph.
    pub fn replace_model(&mut self, model: Model) -> Result<()> {
        let name = model.name.clone();

        Self::validate_model(&model)?;
        let previous = self.models.insert(name.clone(), model);
        self.rebuild_model_metric_index();
        if let Err(error) = self.rebuild_adjacency() {
            if let Some(previous) = previous {
                self.models.insert(name, previous);
            } else {
                self.models.remove(&name);
            }
            self.rebuild_model_metric_index();
            self.rebuild_adjacency()?;
            return Err(error);
        }
        Ok(())
    }

    fn is_indexed_model_metric(metric: &Metric) -> bool {
        matches!(
            metric.r#type,
            MetricType::TimeComparison | MetricType::Conversion
        )
    }

    fn index_model_metrics(&mut self, model: &Model) {
        for metric in &model.metrics {
            if Self::is_indexed_model_metric(metric) && self.get_metric(&metric.name).is_none() {
                self.model_metrics
                    .insert(metric.name.clone(), metric.clone());
            }
        }
    }

    fn rebuild_model_metric_index(&mut self) {
        self.model_metrics.clear();

        let mut model_names: Vec<String> = self.models.keys().cloned().collect();
        model_names.sort();
        for model_name in model_names {
            if let Some(model) = self.models.get(&model_name).cloned() {
                self.index_model_metrics(&model);
            }
        }
    }

    /// Get a model by name
    pub fn get_model(&self, name: &str) -> Option<&Model> {
        self.models
            .get(self.role_models.get(name).map_or(name, String::as_str))
    }

    /// Physical key names on resolved join edges for a canonical declaration.
    pub(crate) fn join_key_names(&self, canonical: &str) -> HashSet<String> {
        let mut keys = HashSet::new();
        for (instance, edges) in &self.adjacency {
            for (target, from_keys, to_keys, _, _, _) in edges {
                if self
                    .get_model(instance)
                    .is_some_and(|model| model.name == canonical)
                {
                    keys.extend(from_keys.iter().cloned());
                }
                if self
                    .get_model(target)
                    .is_some_and(|model| model.name == canonical)
                {
                    keys.extend(to_keys.iter().cloned());
                }
            }
        }
        keys
    }

    /// Canonical declarations and independently addressable role instances.
    pub fn model_instances(&self) -> impl Iterator<Item = &str> {
        self.models
            .keys()
            .chain(self.role_models.keys())
            .map(String::as_str)
    }

    pub fn role_root_owner(&self, instance: &str) -> Option<&str> {
        let mut owner = self.role_owners.get(instance)?;
        while let Some(parent) = self.role_owners.get(owner) {
            owner = parent;
        }
        Some(owner)
    }

    /// Whether this SQL instance is a declared many-to-many junction population.
    pub(crate) fn is_bridge_instance(&self, instance: &str) -> bool {
        self.relationship_instances
            .iter()
            .any(|((source, name), target)| {
                let Some(model) = self.get_model(source) else {
                    return false;
                };
                model.relationships.iter().any(|relationship| {
                    if !relationship.active
                        || relationship.name != *name
                        || relationship.r#type != RelationshipType::ManyToMany
                    {
                        return false;
                    }
                    let Some(through) = &relationship.through else {
                        return false;
                    };
                    if source != &model.name || relationship.target_model.is_some() {
                        instance == format!("{target}$through")
                    } else {
                        instance == through
                    }
                })
            })
    }

    pub fn relationship_target_instance(
        &self,
        source: &str,
        relationship: &crate::core::Relationship,
    ) -> Option<&str> {
        if !relationship.active {
            return None;
        }
        self.relationship_instances
            .get(&(source.to_string(), relationship.name.clone()))
            .map(String::as_str)
    }

    /// Get all models
    pub fn models(&self) -> impl Iterator<Item = &Model> {
        self.models.values()
    }

    /// Add a graph-level metric without validating its dependencies.
    ///
    /// Use when reconstructing a graph whose metrics were already validated
    /// elsewhere (e.g. re-exporting a graph built by the Python layer), where
    /// insertion order may not match dependency order.
    pub fn add_metric_unvalidated(&mut self, metric: Metric) -> Result<()> {
        if self.get_metric(&metric.name).is_some() {
            return Err(SqlctxError::Validation(format!(
                "Measure '{}' already exists",
                metric.name
            )));
        }
        self.metrics.insert(metric.name.clone(), metric);
        Ok(())
    }

    /// Add a graph-level metric.
    pub fn add_metric(&mut self, metric: Metric) -> Result<()> {
        if self.get_metric(&metric.name).is_some() {
            return Err(SqlctxError::Validation(format!(
                "Measure '{}' already exists",
                metric.name
            )));
        }
        self.validate_metric_dependencies(&metric)?;
        self.metrics.insert(metric.name.clone(), metric);
        Ok(())
    }

    /// Validate that a metric's dependencies resolve against the current graph.
    ///
    /// Exposed so callers that register a batch of interdependent metrics out of
    /// dependency order (e.g. OSI import) can insert them all first, then
    /// validate once everything is present.
    pub fn validate_metric_dependencies(&self, metric: &Metric) -> Result<()> {
        for dependency in extract_dependencies(metric, Some(self)) {
            let dependency_name = dependency
                .rsplit_once('.')
                .map(|(_, name)| name)
                .unwrap_or(dependency.as_str());
            if dependency == metric.name || dependency_name == metric.name {
                return Err(SqlctxError::Validation(format!(
                    "Metric '{}' cannot reference itself",
                    metric.name
                )));
            }

            if Self::metric_uses_inline_aggregation(metric)
                && self.inline_aggregate_column_dependency_exists(&dependency)
            {
                continue;
            }

            if self.metric_dependency_exists(&dependency)? {
                continue;
            }

            return Err(SqlctxError::Validation(format!(
                "measure '{}' not found",
                dependency_name
            )));
        }
        Ok(())
    }

    fn metric_dependency_exists(&self, dependency: &str) -> Result<bool> {
        if let Some((model_name, metric_name)) = dependency.rsplit_once('.') {
            let Some(model) = self.models.get(model_name) else {
                let available: Vec<&str> = self.models.keys().map(|s| s.as_str()).collect();
                return Err(SqlctxError::model_not_found(model_name, &available));
            };
            return Ok(model.get_metric(metric_name).is_some());
        }

        if self.get_metric(dependency).is_some() {
            return Ok(true);
        }

        Ok(self
            .models
            .values()
            .any(|model| model.get_metric(dependency).is_some()))
    }

    fn metric_uses_inline_aggregation(metric: &Metric) -> bool {
        metric.r#type == MetricType::Derived
            && metric
                .sql
                .as_deref()
                .is_some_and(Self::sql_has_inline_aggregation)
    }

    fn sql_has_inline_aggregation(sql: &str) -> bool {
        let lower = sql.to_ascii_lowercase();
        let bytes = lower.as_bytes();
        let aggregate_names = [
            "sum",
            "avg",
            "count",
            "min",
            "max",
            "median",
            "stddev",
            "stddev_pop",
            "variance",
            "variance_pop",
        ];

        for name in aggregate_names {
            let mut start = 0;
            while let Some(offset) = lower[start..].find(name) {
                let name_start = start + offset;
                let name_end = name_start + name.len();
                let before_is_ident = name_start > 0
                    && (bytes[name_start - 1].is_ascii_alphanumeric()
                        || bytes[name_start - 1] == b'_');
                let after_is_ident = name_end < bytes.len()
                    && (bytes[name_end].is_ascii_alphanumeric() || bytes[name_end] == b'_');
                if before_is_ident || after_is_ident {
                    start = name_end;
                    continue;
                }

                if lower[name_end..].trim_start().starts_with('(') {
                    return true;
                }
                start = name_end;
            }
        }

        false
    }

    fn inline_aggregate_column_dependency_exists(&self, dependency: &str) -> bool {
        if let Some((model_name, _)) = dependency.rsplit_once('.') {
            return self.models.contains_key(model_name);
        }

        self.models.len() == 1
    }

    /// Get a graph-level metric by name.
    pub fn get_metric(&self, name: &str) -> Option<&Metric> {
        self.metrics
            .get(name)
            .or_else(|| self.model_metrics.get(name))
    }

    /// Get all graph-level metrics.
    pub fn metrics(&self) -> impl Iterator<Item = &Metric> {
        self.metrics.values().chain(self.model_metrics.values())
    }

    /// Graph declarations only, excluding indexes rebuilt from model metrics.
    pub(crate) fn graph_metrics(&self) -> impl Iterator<Item = &Metric> {
        self.metrics.values()
    }

    /// Add a graph-level table calculation.
    pub fn add_table_calculation(&mut self, calc: TableCalculation) -> Result<()> {
        if self.table_calculations.contains_key(&calc.name) {
            return Err(SqlctxError::Validation(format!(
                "Table calculation '{}' already exists",
                calc.name
            )));
        }
        self.table_calculations.insert(calc.name.clone(), calc);
        Ok(())
    }

    /// Get a graph-level table calculation by name.
    pub fn get_table_calculation(&self, name: &str) -> Option<&TableCalculation> {
        self.table_calculations.get(name)
    }

    /// Get all graph-level table calculations.
    pub fn table_calculations(&self) -> impl Iterator<Item = &TableCalculation> {
        self.table_calculations.values()
    }

    /// Preserve source order and metadata. Decode execution fields only when
    /// selected, as for named contracts on the versioned semantic boundary.
    pub fn set_consumption_catalogs(
        &mut self,
        explores: Vec<serde_json::Value>,
        saved_queries: Vec<serde_json::Value>,
    ) -> Result<()> {
        for (kind, entries) in [("explores", &explores), ("saved_queries", &saved_queries)] {
            let mut names = HashSet::new();
            for entry in entries {
                let name = entry["name"]
                    .as_str()
                    .filter(|name| !name.trim().is_empty())
                    .ok_or_else(|| {
                        SqlctxError::Validation(format!("{kind} entry requires a non-empty name"))
                    })?;
                if !names.insert(name) {
                    return Err(SqlctxError::Validation(format!(
                        "Duplicate {kind} entry '{name}'"
                    )));
                }
            }
        }
        self.explores = explores;
        self.saved_queries = saved_queries;
        Ok(())
    }

    pub fn explores(&self) -> &[serde_json::Value] {
        &self.explores
    }

    pub fn saved_queries(&self) -> &[serde_json::Value] {
        &self.saved_queries
    }

    /// Add a parameter to the graph
    pub fn add_parameter(&mut self, parameter: Parameter) -> Result<()> {
        if self.parameters.contains_key(&parameter.name) {
            return Err(SqlctxError::Validation(format!(
                "Parameter '{}' already exists",
                parameter.name
            )));
        }
        self.parameters.insert(parameter.name.clone(), parameter);
        Ok(())
    }

    /// Get a parameter by name
    pub fn get_parameter(&self, name: &str) -> Option<&Parameter> {
        self.parameters.get(name)
    }

    /// Get all parameters
    pub fn parameters(&self) -> impl Iterator<Item = &Parameter> {
        self.parameters.values()
    }

    /// Get the graph-level metadata payload, if any.
    pub fn metadata(&self) -> Option<&serde_json::Value> {
        self.metadata.as_ref()
    }

    /// Replace the graph-level metadata payload.
    pub fn set_metadata(&mut self, metadata: serde_json::Value) {
        self.metadata = Some(metadata);
    }

    /// Mutable access to the graph-level metadata payload.
    pub fn metadata_mut(&mut self) -> &mut Option<serde_json::Value> {
        &mut self.metadata
    }

    /// Register separate SQL instances for role relationships and nested paths.
    fn rebuild_role_instances(&mut self) -> Result<Vec<(String, String)>> {
        let mut names: Vec<String> = self.models.keys().cloned().collect();
        names.sort();
        let mut counts = HashMap::<String, usize>::new();
        for model in self.models.values() {
            for rel in &model.relationships {
                if rel.active
                    && rel.target_model.is_some()
                    && self.models.contains_key(rel.related_model())
                {
                    *counts.entry(rel.name.clone()).or_default() += 1;
                }
            }
        }
        if !counts.is_empty() && names.iter().any(|name| name.contains('$')) {
            return Err(SqlctxError::Validation(
                "Model names cannot contain '$' when relationship roles are used".into(),
            ));
        }
        let mut roles = HashMap::new();
        let mut owners = HashMap::new();
        let mut relationships = HashMap::new();
        let mut instances: Vec<(String, String)> = names
            .iter()
            .map(|name| (name.clone(), name.clone()))
            .collect();
        let mut pending: VecDeque<(String, String, usize, HashSet<String>)> = names
            .into_iter()
            .map(|name| {
                let path = HashSet::from([name.clone()]);
                (name.clone(), name, 0, path)
            })
            .collect();
        while let Some((instance, canonical, depth, path_models)) = pending.pop_front() {
            if depth >= self.models.len() {
                continue;
            }
            let model = &self.models[&canonical];
            for rel in &model.relationships {
                if !rel.active || !self.models.contains_key(rel.related_model()) {
                    continue;
                }
                let is_role = depth > 0 || rel.target_model.is_some();
                let target = if depth > 0 || (rel.target_model.is_some() && counts[&rel.name] > 1) {
                    format!("{instance}${}", rel.name)
                } else if rel.target_model.is_some() {
                    rel.name.clone()
                } else {
                    rel.related_model().to_string()
                };
                if is_role {
                    if self.models.contains_key(&target) {
                        return Err(SqlctxError::Validation(format!(
                            "Relationship role instance '{target}' collides with canonical model '{target}'"
                        )));
                    }
                    if relationships.contains_key(&(instance.clone(), rel.name.clone()))
                        || roles.contains_key(&target)
                    {
                        return Err(SqlctxError::Validation(format!(
                            "Model '{instance}' declares relationship role '{}' more than once",
                            rel.name
                        )));
                    }
                    roles.insert(target.clone(), rel.related_model().to_string());
                    owners.insert(target.clone(), instance.clone());
                    if let Some(through) = &rel.through {
                        if rel.r#type == RelationshipType::ManyToMany {
                            // A bridge belongs to this relationship instance. Sharing
                            // its canonical alias mixes keys from alternate roles.
                            let bridge = format!("{target}$through");
                            if self.models.contains_key(&bridge) || roles.contains_key(&bridge) {
                                return Err(SqlctxError::Validation(format!(
                                    "Relationship bridge instance '{bridge}' collides with another model"
                                )));
                            }
                            roles.insert(bridge.clone(), through.clone());
                            owners.insert(bridge, instance.clone());
                        }
                    }
                    instances.push((target.clone(), rel.related_model().to_string()));
                    // A repeated canonical model still denotes a new relationship
                    // instance (e.g. sales_rep$manager). Register its incoming
                    // edge, but stop expanding that branch of the cycle.
                    let mut next_path = path_models.clone();
                    if next_path.insert(rel.related_model().to_string()) || depth == 0 {
                        pending.push_back((
                            target.clone(),
                            rel.related_model().to_string(),
                            depth + 1,
                            next_path,
                        ));
                    }
                }
                relationships.insert((instance.clone(), rel.name.clone()), target);
            }
        }
        self.role_models = roles;
        self.role_owners = owners;
        self.relationship_instances = relationships;
        Ok(instances)
    }

    /// Rebuild the adjacency list from model relationships.
    fn rebuild_adjacency(&mut self) -> Result<()> {
        let instances = self.rebuild_role_instances()?;
        self.adjacency.clear();
        self.has_directed_edges = false;

        for (instance, canonical) in instances {
            let model = &self.models[&canonical];
            self.adjacency.entry(instance.clone()).or_default();

            for rel in &model.relationships {
                if !rel.active {
                    continue;
                }
                let Some(related_instance) = self
                    .relationship_instances
                    .get(&(instance.clone(), rel.name.clone()))
                else {
                    continue;
                };
                if rel.r#type == RelationshipType::ManyToMany {
                    if let Some(through_name) = &rel.through {
                        let through_model_exists = self.models.contains_key(through_name);
                        let target_model_exists = self.models.contains_key(rel.related_model());
                        if !through_model_exists || !target_model_exists {
                            continue;
                        }

                        let through_instance =
                            if instance != canonical || rel.target_model.is_some() {
                                format!("{related_instance}$through")
                            } else {
                                through_name.clone()
                            };

                        let (source_fks, target_fks) = rel.junction_key_columns();
                        if source_fks.is_empty() || target_fks.is_empty() {
                            continue;
                        }

                        let source_pk = {
                            let keys = model.primary_keys();
                            if keys.is_empty() {
                                vec!["id".to_string()]
                            } else {
                                keys
                            }
                        };
                        let target_pk =
                            if rel.primary_key.is_some() || rel.primary_key_columns.is_some() {
                                rel.primary_key_columns()
                            } else {
                                self.models
                                    .get(rel.related_model())
                                    .map(|target_model| target_model.primary_keys())
                                    .unwrap_or_else(|| vec!["id".to_string()])
                            };
                        let target_pk = if target_pk.is_empty() {
                            vec!["id".to_string()]
                        } else {
                            target_pk
                        };

                        // source -> through (one_to_many)
                        self.adjacency.entry(instance.clone()).or_default().push((
                            through_instance.clone(),
                            source_pk.clone(),
                            source_fks.clone(),
                            RelationshipType::OneToMany,
                            None,
                            rel.edge_id.clone(),
                        ));
                        // through -> target (many_to_one)
                        self.adjacency
                            .entry(through_instance.clone())
                            .or_default()
                            .push((
                                related_instance.clone(),
                                target_fks.clone(),
                                target_pk.clone(),
                                RelationshipType::ManyToOne,
                                None,
                                rel.edge_id.clone(),
                            ));

                        if !rel.reversible() {
                            self.has_directed_edges = true;
                            continue;
                        }
                        // through -> source (many_to_one)
                        self.adjacency
                            .entry(through_instance.clone())
                            .or_default()
                            .push((
                                instance.clone(),
                                source_fks,
                                source_pk,
                                RelationshipType::ManyToOne,
                                None,
                                rel.edge_id.clone(),
                            ));
                        // target -> through (one_to_many)
                        self.adjacency
                            .entry(related_instance.clone())
                            .or_default()
                            .push((
                                through_instance,
                                target_pk,
                                target_fks,
                                RelationshipType::OneToMany,
                                None,
                                rel.edge_id.clone(),
                            ));
                        continue;
                    }
                }

                let fk_keys = rel.foreign_key_columns();
                let pk_keys = if rel.primary_key.is_some() || rel.primary_key_columns.is_some() {
                    rel.primary_key_columns()
                } else if matches!(
                    rel.r#type,
                    RelationshipType::OneToMany | RelationshipType::OneToOne
                ) {
                    model.primary_keys()
                } else {
                    self.models
                        .get(rel.related_model())
                        .map(|target_model| target_model.primary_keys())
                        .unwrap_or_else(|| vec!["id".to_string()])
                };

                let (from_keys, to_keys) = match rel.r#type {
                    RelationshipType::Cross => (Vec::new(), Vec::new()),
                    RelationshipType::ManyToMany => {
                        if rel.primary_key.is_some() || rel.primary_key_columns.is_some() {
                            (fk_keys.clone(), pk_keys.clone())
                        } else {
                            (model.primary_keys(), fk_keys.clone())
                        }
                    }
                    RelationshipType::ManyToOne => (fk_keys.clone(), pk_keys.clone()),
                    RelationshipType::OneToMany | RelationshipType::OneToOne => {
                        (pk_keys.clone(), fk_keys.clone())
                    }
                };

                self.adjacency.entry(instance.clone()).or_default().push((
                    related_instance.clone(),
                    from_keys.clone(),
                    to_keys.clone(),
                    rel.r#type.clone(),
                    if rel.r#type == RelationshipType::Cross {
                        None
                    } else {
                        // Legacy column-name SQL leaves the keyed join intact.
                        // Custom predicates use the same placeholder contract
                        // as semantic-input decoding and the Python graph.
                        rel.sql
                            .as_ref()
                            .filter(|sql| sql.contains("{from}") || sql.contains("{to}"))
                            .cloned()
                    },
                    rel.edge_id.clone(),
                ));
            }

            // Add reverse edges for relationships
            for rel in &model.relationships {
                if !rel.active {
                    continue;
                }
                if !rel.reversible() {
                    self.has_directed_edges = true;
                    continue;
                }
                let Some(related_instance) = self
                    .relationship_instances
                    .get(&(instance.clone(), rel.name.clone()))
                else {
                    continue;
                };
                if rel.r#type == RelationshipType::ManyToMany && rel.through.is_some() {
                    continue;
                }

                let reverse_type = match rel.r#type {
                    RelationshipType::ManyToOne => RelationshipType::OneToMany,
                    RelationshipType::OneToMany => RelationshipType::ManyToOne,
                    RelationshipType::OneToOne => RelationshipType::OneToOne,
                    RelationshipType::ManyToMany => RelationshipType::ManyToMany,
                    RelationshipType::Cross => RelationshipType::Cross,
                };

                // For reverse edges, swap {from} and {to} in custom SQL
                let reverse_sql = rel
                    .sql
                    .as_ref()
                    .filter(|_| rel.r#type != RelationshipType::Cross)
                    .filter(|sql| sql.contains("{from}") || sql.contains("{to}"))
                    .map(|sql| JoinStep::bind_aliases(sql, "{to}", "{from}"))
                    .transpose()?;

                let fk_keys = rel.foreign_key_columns();
                let pk_keys = if rel.primary_key.is_some() || rel.primary_key_columns.is_some() {
                    rel.primary_key_columns()
                } else if matches!(
                    rel.r#type,
                    RelationshipType::OneToMany | RelationshipType::OneToOne
                ) {
                    model.primary_keys()
                } else {
                    self.models
                        .get(rel.related_model())
                        .map(|target_model| target_model.primary_keys())
                        .unwrap_or_else(|| vec!["id".to_string()])
                };

                let (reverse_from_keys, reverse_to_keys) = match rel.r#type {
                    RelationshipType::Cross => (Vec::new(), Vec::new()),
                    RelationshipType::ManyToMany => {
                        if rel.primary_key.is_some() || rel.primary_key_columns.is_some() {
                            (pk_keys.clone(), fk_keys.clone())
                        } else {
                            (fk_keys.clone(), model.primary_keys())
                        }
                    }
                    RelationshipType::ManyToOne => (pk_keys.clone(), fk_keys.clone()),
                    RelationshipType::OneToMany | RelationshipType::OneToOne => {
                        (fk_keys.clone(), pk_keys.clone())
                    }
                };

                // Only suppress a synthesized reverse edge when the target model
                // already declares an equivalent explicit reverse relationship on
                // the same join keys/condition, so distinct reverse joins still
                // surface AmbiguousJoinPathError.
                if instance == canonical
                    && rel.target_model.is_none()
                    && self.models.get(rel.related_model()).is_some_and(|target| {
                        target.relationships.iter().any(|reverse| {
                            if !reverse.active
                                || reverse.target_model.is_some()
                                || reverse.related_model() != canonical
                            {
                                return false;
                            }
                            let rev_custom = reverse
                                .sql
                                .as_ref()
                                .filter(|_| reverse.r#type != RelationshipType::Cross)
                                .filter(|sql| sql.contains("{from}") || sql.contains("{to}"));
                            if reverse_sql.is_some() || rev_custom.is_some() {
                                return JoinStep::same_condition(
                                    reverse_sql.as_deref(),
                                    rev_custom.map(String::as_str),
                                );
                            }
                            let rev_fk = reverse.foreign_key_columns();
                            let rev_pk = if reverse.primary_key.is_some()
                                || reverse.primary_key_columns.is_some()
                            {
                                reverse.primary_key_columns()
                            } else if matches!(
                                reverse.r#type,
                                RelationshipType::OneToMany | RelationshipType::OneToOne
                            ) {
                                target.primary_keys()
                            } else {
                                model.primary_keys()
                            };
                            let (explicit_from, explicit_to) = match reverse.r#type {
                                RelationshipType::Cross => (Vec::new(), Vec::new()),
                                RelationshipType::ManyToMany => {
                                    if reverse.primary_key.is_some()
                                        || reverse.primary_key_columns.is_some()
                                    {
                                        (rev_fk, rev_pk)
                                    } else {
                                        (target.primary_keys(), rev_fk)
                                    }
                                }
                                RelationshipType::ManyToOne => (rev_fk, rev_pk),
                                RelationshipType::OneToMany | RelationshipType::OneToOne => {
                                    (rev_pk, rev_fk)
                                }
                            };
                            explicit_from == reverse_from_keys && explicit_to == reverse_to_keys
                        })
                    })
                {
                    continue;
                }

                self.adjacency
                    .entry(related_instance.clone())
                    .or_default()
                    .push((
                        instance.clone(),
                        reverse_from_keys,
                        reverse_to_keys,
                        reverse_type,
                        reverse_sql,
                        rel.edge_id.clone(),
                    ));
            }
        }
        Ok(())
    }

    /// Keep the preferred measure owner when possible. A directed edge may
    /// require starting on the other side. Explicit Explore anchors stay fixed.
    pub(crate) fn join_anchor<'a>(
        &self,
        explicit: Option<&'a str>,
        preferred: &'a str,
        required: &'a HashSet<String>,
    ) -> &'a str {
        if let Some(anchor) = explicit {
            return anchor;
        }
        if !self.has_directed_edges || required.len() < 2 {
            return preferred;
        }
        let reaches_all = |start: &str| {
            let mut seen = HashSet::from([start]);
            let mut pending = vec![start];
            while let Some(model) = pending.pop() {
                for edge in self.adjacency.get(model).into_iter().flatten() {
                    if seen.insert(&edge.0) {
                        pending.push(&edge.0);
                    }
                }
            }
            required.iter().all(|model| seen.contains(model.as_str()))
        };
        if reaches_all(preferred) {
            return preferred;
        }
        required
            .iter()
            .filter(|name| reaches_all(name))
            .min()
            .map(String::as_str)
            .unwrap_or(preferred)
    }

    pub(crate) fn has_directed_edges(&self) -> bool {
        self.has_directed_edges
    }

    /// Include all intermediate models that can contribute to a population.
    /// Two outgoing branches need not have a path from one leaf to the other.
    pub(crate) fn population_paths(
        &self,
        required: &HashSet<String>,
        explicit: Option<&str>,
    ) -> Result<Vec<JoinPath>> {
        let mut names: Vec<_> = required.iter().map(String::as_str).collect();
        names.sort_unstable();
        let mut paths = Vec::new();
        if self.has_directed_edges && !names.is_empty() {
            let root = self.join_anchor(explicit, names[0], required);
            for &from in &names {
                if explicit.is_some() && from != root {
                    continue;
                }
                for &to in &names {
                    match self.find_join_path_with_context(from, to, Some(required)) {
                        Err(
                            SqlctxError::NoJoinPath { .. } | SqlctxError::AmbiguousJoinPath { .. },
                        ) if from != root => continue,
                        path => paths.push(path?),
                    }
                }
            }
        } else {
            for (index, &from) in names.iter().enumerate() {
                for &to in &names[index + 1..] {
                    paths.push(self.find_join_path_with_context(from, to, Some(required))?);
                }
            }
        }
        Ok(paths)
    }

    /// Find a unique shortest join path, rejecting distinct equal-length routes.
    pub fn find_join_path(&self, from: &str, to: &str) -> Result<JoinPath> {
        self.find_join_path_with_context(from, to, None)
    }

    pub fn find_join_path_with_context(
        &self,
        from: &str,
        to: &str,
        query_models: Option<&HashSet<String>>,
    ) -> Result<JoinPath> {
        for name in [from, to] {
            if self.get_model(name).is_none() {
                let available: Vec<&str> = self.models.keys().map(String::as_str).collect();
                return Err(SqlctxError::model_not_found(name, &available));
            }
        }
        if from == to {
            return Ok(JoinPath { steps: Vec::new() });
        }

        // All parents at distance d are processed before any child at
        // d+1. Each child needs only the best context score at its shortest
        // distance, one predecessor and whether that optimum is ambiguous.
        struct Route {
            distance: usize,
            penalty: usize,
            incoming: Option<JoinStep>,
            ambiguous: bool,
        }
        let mut routes = HashMap::from([(
            from.to_owned(),
            Route {
                distance: 0,
                penalty: 0,
                incoming: None,
                ambiguous: false,
            },
        )]);
        let mut queue = VecDeque::from([from.to_owned()]);
        while let Some(current) = queue.pop_front() {
            if current == to {
                break;
            }
            let parent = &routes[&current];
            let distance = parent.distance + 1;
            let parent_penalty = parent.penalty;
            let ambiguous = parent.ambiguous;
            for (target, from_keys, to_keys, rel_type, custom_sql, edge_id) in
                self.adjacency.get(&current).into_iter().flatten()
            {
                let penalty = parent_penalty
                    + usize::from(
                        target != to
                            && query_models.is_some_and(|context| !context.contains(target)),
                    );
                let existing = routes.get_mut(target);
                if existing
                    .as_ref()
                    .is_some_and(|route| (route.distance, route.penalty) < (distance, penalty))
                {
                    continue;
                }
                let step = JoinStep {
                    from_model: current.clone(),
                    to_model: target.clone(),
                    from_key: from_keys.first().cloned().unwrap_or_default(),
                    to_key: to_keys.first().cloned().unwrap_or_default(),
                    from_keys: from_keys.clone(),
                    to_keys: to_keys.clone(),
                    relationship_type: rel_type.clone(),
                    edge_id: edge_id.clone(),
                    custom_condition: custom_sql.clone(),
                };
                if let Some(route) = existing {
                    if route.penalty == penalty {
                        route.ambiguous |= ambiguous
                            || route
                                .incoming
                                .as_ref()
                                .is_none_or(|prior| !step.equivalent(prior));
                    } else {
                        route.penalty = penalty;
                        route.incoming = Some(step);
                        route.ambiguous = ambiguous;
                    }
                } else {
                    routes.insert(
                        target.clone(),
                        Route {
                            distance,
                            penalty,
                            incoming: Some(step),
                            ambiguous,
                        },
                    );
                    queue.push_back(target.clone());
                }
            }
        }
        let Some(route) = routes.get(to) else {
            return Err(SqlctxError::NoJoinPath {
                from: from.into(),
                to: to.into(),
            });
        };
        if route.ambiguous {
            return Err(SqlctxError::AmbiguousJoinPath {
                from: from.into(),
                to: to.into(),
            });
        }
        let mut steps = Vec::with_capacity(route.distance);
        let mut cursor = to;
        while let Some(step) = &routes[cursor].incoming {
            steps.push(step.clone());
            cursor = &step.from_model;
        }
        steps.reverse();
        Ok(JoinPath { steps })
    }

    /// Parse a qualified reference (model.field) and return (model_name, field_name, granularity)
    pub fn parse_reference(&self, reference: &str) -> Result<(String, String, Option<String>)> {
        let parts: Vec<&str> = reference.split('.').collect();
        if parts.len() != 2 {
            return Err(SqlctxError::InvalidReference {
                reference: reference.to_string(),
            });
        }

        let model_name = parts[0];
        let field_with_granularity = parts[1];

        let model = self.get_model(model_name).ok_or_else(|| {
            let available: Vec<&str> = self.models.keys().map(|s| s.as_str()).collect();
            SqlctxError::model_not_found(model_name, &available)
        })?;

        // Exact public fields win over the granularity syntax, including names
        // resembling internal helpers such as __fanout_rank_0.
        let (field_name, granularity) = if model.get_metric(field_with_granularity).is_some()
            || model.get_dimension(field_with_granularity).is_some()
        {
            (field_with_granularity.to_string(), None)
        } else if let Some((field, gran)) = field_with_granularity.rsplit_once("__") {
            if field.is_empty() || gran.is_empty() {
                return Err(SqlctxError::InvalidReference {
                    reference: reference.to_string(),
                });
            }
            (field.to_string(), Some(gran.to_string()))
        } else {
            (field_with_granularity.to_string(), None)
        };

        Ok((model_name.to_string(), field_name, granularity))
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::core::model::{
        ComparisonType, Dimension, Metric, PreAggregation, PreAggregationType, Relationship,
    };
    use crate::core::parameter::{Parameter, ParameterType};

    #[test]
    fn exact_field_names_take_precedence_over_granularity_suffixes() {
        let mut graph = SemanticGraph::new();
        graph
            .add_model(
                Model::new("orders", "id")
                    .with_table("orders")
                    .with_metric(Metric::count("__fanout_rank_0"))
                    .with_metric(Metric::count("__sqlctx_filtered_2"))
                    .with_dimension(Dimension::categorical("__sqlctx_filtered_1_raw"))
                    .with_dimension(Dimension::categorical("literal__month"))
                    .with_dimension(Dimension::time("day")),
            )
            .unwrap();
        for name in [
            "__fanout_rank_0",
            "__sqlctx_filtered_2",
            "__sqlctx_filtered_1_raw",
            "literal__month",
        ] {
            assert_eq!(
                graph.parse_reference(&format!("orders.{name}")).unwrap(),
                ("orders".into(), name.into(), None)
            );
        }
        assert_eq!(
            graph.parse_reference("orders.day__month").unwrap(),
            ("orders".into(), "day".into(), Some("month".into()))
        );
    }

    fn role(name: &str, target: &str, key: &str) -> Relationship {
        let mut relationship = Relationship::many_to_one(name).with_keys(key, "id");
        relationship.target_model = Some(target.into());
        relationship.edge_id = Some(format!("edge_{name}"));
        relationship
    }

    #[test]
    fn role_instances_resolve_canonical_models_and_preserve_keys() {
        let mut graph = SemanticGraph::new();
        graph
            .add_model(
                Model::new("flights", "id")
                    .with_table("flights")
                    .with_relationship(role("origin", "airports", "origin_id"))
                    .with_relationship(role("destination", "airports", "destination_id")),
            )
            .unwrap();
        graph
            .add_model(
                Model::new("airports", "id")
                    .with_table("airports")
                    .with_dimension(Dimension::categorical("city")),
            )
            .unwrap();
        assert_eq!(graph.models().count(), 2);
        assert_eq!(graph.get_model("origin").unwrap().name, "airports");
        assert_eq!(
            graph.parse_reference("destination.city").unwrap().0,
            "destination"
        );
        for (alias, key) in [("origin", "origin_id"), ("destination", "destination_id")] {
            let path = graph.find_join_path("flights", alias).unwrap();
            assert_eq!(path.steps[0].to_model, alias);
            assert_eq!(path.steps[0].from_key, key);
            assert_eq!(path.steps[0].edge_id, Some(format!("edge_{alias}")));
            assert_eq!(graph.role_root_owner(alias), Some("flights"));
            let reverse = graph.find_join_path(alias, "flights").unwrap();
            assert_eq!(reverse.steps[0].to_key, key);
            assert!(reverse.has_fan_out());
        }
        assert!(matches!(
            graph.find_join_path("flights", "airports"),
            Err(SqlctxError::NoJoinPath { .. })
        ));
    }

    #[test]
    fn nested_and_repeated_roles_use_scoped_instances() {
        let mut graph = SemanticGraph::new();
        for owner in ["flights", "bookings"] {
            graph
                .add_model(
                    Model::new(owner, "id")
                        .with_table(owner)
                        .with_relationship(role("airport", "airports", "airport_id")),
                )
                .unwrap();
        }
        graph
            .add_model(
                Model::new("airports", "id")
                    .with_table("airports")
                    .with_relationship(role("country", "countries", "country_id")),
            )
            .unwrap();
        graph
            .add_model(
                Model::new("countries", "id")
                    .with_table("countries")
                    .with_dimension(Dimension::categorical("label")),
            )
            .unwrap();
        assert!(graph.get_model("airport").is_none());
        for owner in ["flights", "bookings"] {
            let nested = format!("{owner}$airport$country");
            assert_eq!(graph.get_model(&nested).unwrap().name, "countries");
            assert_eq!(graph.role_root_owner(&nested), Some(owner));
            assert_eq!(graph.find_join_path(owner, &nested).unwrap().steps.len(), 2);
        }
    }

    #[test]
    fn inactive_and_unresolved_roles_do_not_change_active_alias() {
        let mut graph = SemanticGraph::new();
        let mut inactive = role("airport", "airports", "archived_id");
        inactive.active = false;
        graph
            .add_model(
                Model::new("flights", "id")
                    .with_table("flights")
                    .with_relationship(role("airport", "airports", "airport_id"))
                    .with_relationship(inactive),
            )
            .unwrap();
        graph
            .add_model(
                Model::new("archives", "id")
                    .with_table("archives")
                    .with_relationship(role("airport", "missing", "airport_id")),
            )
            .unwrap();
        graph
            .add_model(Model::new("airports", "id").with_table("airports"))
            .unwrap();
        assert_eq!(
            graph.find_join_path("flights", "airport").unwrap().steps[0].from_key,
            "airport_id"
        );
        assert!(graph.get_model("flights$airport").is_none());
        let mut inactive = Relationship::many_to_one("airports");
        inactive.active = false;
        graph
            .add_model(
                Model::new("inactive", "id")
                    .with_table("inactive")
                    .with_relationship(inactive),
            )
            .unwrap();
        assert!(matches!(
            graph.find_join_path("inactive", "airports"),
            Err(SqlctxError::NoJoinPath { .. })
        ));
    }

    #[test]
    fn many_to_many_roles_have_independent_bridge_instances() {
        let mut graph = SemanticGraph::new();
        graph
            .add_model(Model::new("tags", "id").with_table("tags"))
            .unwrap();
        graph
            .add_model(Model::new("links", "id").with_table("links"))
            .unwrap();
        let mut orders = Model::new("orders", "id").with_table("orders");
        for (name, key) in [
            ("primary_tags", "primary_tag"),
            ("secondary_tags", "secondary_tag"),
        ] {
            let mut relationship = role(name, "tags", "order_id");
            relationship.r#type = RelationshipType::ManyToMany;
            relationship.through = Some("links".into());
            relationship.through_foreign_key = Some("order_id".into());
            relationship.related_foreign_key = Some(key.into());
            orders.relationships.push(relationship);
        }
        graph.add_model(orders).unwrap();
        for (name, key) in [
            ("primary_tags", "primary_tag"),
            ("secondary_tags", "secondary_tag"),
        ] {
            let bridge = format!("{name}$through");
            let path = graph.find_join_path("orders", name).unwrap();
            assert_eq!(path.steps.len(), 2);
            assert_eq!(path.steps[0].to_model, bridge);
            assert_eq!(path.steps[1].from_keys, vec![key.to_string()]);
            assert_eq!(graph.get_model(&bridge).unwrap().name, "links");
            assert_eq!(graph.role_root_owner(&bridge), Some("orders"));
            assert!(graph.is_bridge_instance(&bridge));
            assert!(!graph.is_bridge_instance(name));
        }
        assert!(!graph.is_bridge_instance("links"));
        assert!(!graph.is_bridge_instance("orders"));
    }

    #[test]
    fn direct_many_to_many_roles_keep_recorded_key_direction() {
        let mut graph = SemanticGraph::new();
        graph
            .add_model(Model::new("airports", "id").with_table("airports"))
            .unwrap();
        let mut relationship = role("airport", "airports", "airport_id");
        relationship.r#type = RelationshipType::ManyToMany;
        graph
            .add_model(
                Model::new("flights", "id")
                    .with_table("flights")
                    .with_relationship(relationship),
            )
            .unwrap();
        let path = graph.find_join_path("flights", "airport").unwrap();
        assert_eq!(
            path.steps[0].relationship_type,
            RelationshipType::ManyToMany
        );
        assert_eq!(path.steps[0].from_keys, vec!["airport_id".to_string()]);
        assert_eq!(path.steps[0].to_keys, vec!["id".to_string()]);
        let reverse = graph.find_join_path("airport", "flights").unwrap();
        assert!(reverse.has_fan_out());
        assert_eq!(reverse.steps[0].from_keys, path.steps[0].to_keys);
        assert_eq!(reverse.steps[0].to_keys, path.steps[0].from_keys);
    }

    #[test]
    fn cross_edges_have_no_keys_or_predicate_in_either_direction() {
        let mut graph = SemanticGraph::new();
        let mut relationship = Relationship::new("calendar");
        relationship.r#type = RelationshipType::Cross;
        relationship.sql = Some("{from}.unused = {to}.unused".into());
        graph
            .add_model(Model::new("calendar", "id").with_table("calendar"))
            .unwrap();
        graph
            .add_model(
                Model::new("orders", "id")
                    .with_table("orders")
                    .with_relationship(relationship),
            )
            .unwrap();
        for (from, to) in [("orders", "calendar"), ("calendar", "orders")] {
            let path = graph.find_join_path(from, to).unwrap();
            assert_eq!(path.steps[0].relationship_type, RelationshipType::Cross);
            assert!(path.steps[0].from_keys.is_empty());
            assert!(path.steps[0].to_keys.is_empty());
            assert!(path.steps[0].custom_condition.is_none());
            assert!(path.has_fan_out());
        }
    }

    #[test]
    fn role_one_to_many_and_one_to_one_use_owner_primary_key() {
        for kind in [RelationshipType::OneToMany, RelationshipType::OneToOne] {
            let mut graph = SemanticGraph::new();
            let mut relationship = Relationship::new("child");
            relationship.target_model = Some("children".into());
            relationship.r#type = kind;
            relationship.foreign_key_columns = Some(vec!["owner_tenant".into(), "owner_id".into()]);
            graph
                .add_model(
                    Model::new("parents", "tenant_id")
                        .with_table("parents")
                        .with_primary_key_columns(vec!["tenant_id".into(), "parent_id".into()])
                        .with_relationship(relationship),
                )
                .unwrap();
            graph
                .add_model(Model::new("children", "child_id").with_table("children"))
                .unwrap();
            let path = graph.find_join_path("parents", "child").unwrap();
            assert_eq!(path.steps[0].from_keys, vec!["tenant_id", "parent_id"]);
            assert_eq!(path.steps[0].to_keys, vec!["owner_tenant", "owner_id"]);
            let reverse = graph.find_join_path("child", "parents").unwrap();
            assert_eq!(reverse.steps[0].to_keys, vec!["tenant_id", "parent_id"]);
        }
    }

    #[test]
    fn invalid_role_declarations_fail_without_corrupting_graph() {
        let mut graph = SemanticGraph::new();
        graph
            .add_model(Model::new("airports", "id").with_table("airports"))
            .unwrap();
        for relationships in [
            vec![role("airports", "airports", "airport_id")],
            vec![
                role("airport", "airports", "origin_id"),
                role("airport", "airports", "destination_id"),
            ],
        ] {
            let mut model = Model::new("flights", "id").with_table("flights");
            model.relationships = relationships;
            assert!(graph.add_model(model).is_err());
            assert!(graph.get_model("flights").is_none());
            assert_eq!(graph.models().count(), 1);
        }
        graph
            .add_model(Model::new("reserved$name", "id").with_table("flights"))
            .unwrap();
        assert!(graph
            .add_model(
                Model::new("flights", "id")
                    .with_table("flights")
                    .with_relationship(role("airport", "airports", "airport_id"))
            )
            .is_err());
    }

    #[test]
    fn shortest_paths_reject_ambiguity_and_use_query_context() {
        let mut graph = SemanticGraph::new();
        graph
            .add_model(
                Model::new("a", "id")
                    .with_table("a")
                    .with_relationship(Relationship::many_to_one("b"))
                    .with_relationship(Relationship::many_to_one("c")),
            )
            .unwrap();
        for name in ["b", "c"] {
            graph
                .add_model(
                    Model::new(name, "id")
                        .with_table(name)
                        .with_relationship(Relationship::many_to_one("d")),
                )
                .unwrap();
        }
        graph
            .add_model(Model::new("d", "id").with_table("d"))
            .unwrap();
        assert!(matches!(
            graph.find_join_path("a", "d"),
            Err(SqlctxError::AmbiguousJoinPath { .. })
        ));
        let context = HashSet::from(["a".into(), "b".into(), "d".into()]);
        let path = graph
            .find_join_path_with_context("a", "d", Some(&context))
            .unwrap();
        assert_eq!(path.steps[0].to_model, "b");
    }

    #[test]
    fn duplicate_edges_deduplicate_but_distinct_edge_ids_remain_ambiguous() {
        let mut graph = SemanticGraph::new();
        let first = Relationship::many_to_one("b")
            .with_condition("{from}.x = {to}.x AND {from}.y = {to}.y");
        let second = first.clone();
        graph
            .add_model(
                Model::new("a", "id")
                    .with_table("a")
                    .with_relationship(first)
                    .with_relationship(second),
            )
            .unwrap();
        graph
            .add_model(Model::new("b", "id").with_table("b"))
            .unwrap();
        assert_eq!(graph.find_join_path("a", "b").unwrap().steps.len(), 1);
        let mut model = graph.get_model("a").unwrap().clone();
        model.relationships[1].edge_id = Some("different".into());
        graph.replace_model(model).unwrap();
        assert!(matches!(
            graph.find_join_path("a", "b"),
            Err(SqlctxError::AmbiguousJoinPath { .. })
        ));
    }

    #[test]
    fn custom_join_literals_are_never_normalized_into_equivalent_paths() {
        for (left, right) in [
            ("{from}.label = 'a b'", "{from}.label = 'ab'"),
            ("{from}.label = 'x AND y'", "{from}.label = 'y AND x'"),
        ] {
            let mut graph = SemanticGraph::new();
            graph
                .add_model(
                    Model::new("a", "id")
                        .with_table("a")
                        .with_relationship(Relationship::many_to_one("b").with_condition(left))
                        .with_relationship(Relationship::many_to_one("b").with_condition(right)),
                )
                .unwrap();
            graph
                .add_model(Model::new("b", "id").with_table("b"))
                .unwrap();
            assert!(matches!(
                graph.find_join_path("a", "b"),
                Err(SqlctxError::AmbiguousJoinPath { .. })
            ));
        }
    }

    fn create_test_graph() -> SemanticGraph {
        let mut graph = SemanticGraph::new();

        let orders = Model::new("orders", "order_id")
            .with_table("orders")
            .with_dimension(Dimension::categorical("status"))
            .with_dimension(Dimension::time("order_date"))
            .with_metric(Metric::sum("revenue", "amount"))
            .with_relationship(Relationship::many_to_one("customers"));

        let customers = Model::new("customers", "id")
            .with_table("customers")
            .with_dimension(Dimension::categorical("name"))
            .with_dimension(Dimension::categorical("country"));

        graph.add_model(orders).unwrap();
        graph.add_model(customers).unwrap();

        graph
    }

    #[test]
    fn test_add_and_get_model() {
        let graph = create_test_graph();
        assert!(graph.get_model("orders").is_some());
        assert!(graph.get_model("customers").is_some());
        assert!(graph.get_model("nonexistent").is_none());
    }

    #[test]
    fn test_replace_model_overwrites_existing_model() {
        let mut graph = SemanticGraph::new();

        graph
            .add_model(
                Model::new("orders", "order_id")
                    .with_table("orders")
                    .with_dimension(Dimension::categorical("status")),
            )
            .unwrap();

        graph
            .replace_model(
                Model::new("orders", "id")
                    .with_table("orders_v2")
                    .with_metric(Metric::count("order_count")),
            )
            .unwrap();

        let model = graph.get_model("orders").unwrap();
        assert_eq!(model.table.as_deref(), Some("orders_v2"));
        assert!(model.get_dimension("status").is_none());
        assert!(model.get_metric("order_count").is_some());
    }

    #[test]
    fn test_replace_model_updates_indexed_model_metrics() {
        let mut graph = SemanticGraph::new();

        graph
            .add_model(
                Model::new("orders", "order_id")
                    .with_table("orders")
                    .with_metric(Metric::sum("revenue", "amount"))
                    .with_metric(Metric::time_comparison(
                        "revenue_yoy",
                        "revenue",
                        ComparisonType::Yoy,
                    )),
            )
            .unwrap();
        assert!(graph.get_metric("revenue_yoy").is_some());

        graph
            .replace_model(
                Model::new("orders", "order_id")
                    .with_table("orders")
                    .with_metric(Metric::sum("revenue", "amount"))
                    .with_metric(Metric::time_comparison(
                        "revenue_mom",
                        "revenue",
                        ComparisonType::Mom,
                    )),
            )
            .unwrap();

        assert!(graph.get_metric("revenue_yoy").is_none());
        assert!(graph.get_metric("revenue_mom").is_some());
        graph
            .add_metric(Metric::sum("revenue_yoy", "amount"))
            .unwrap();
    }

    #[test]
    fn test_source_uri_model_is_valid_for_loading() {
        let mut graph = SemanticGraph::new();
        let mut model = Model::new("events", "event_id");
        model.source_uri = Some("s3://warehouse/events.parquet".to_string());

        graph.add_model(model).unwrap();

        assert_eq!(
            graph.get_model("events").unwrap().source_uri.as_deref(),
            Some("s3://warehouse/events.parquet")
        );
    }

    #[test]
    fn test_rejects_duplicate_dimension_names() {
        let mut graph = SemanticGraph::new();
        let model = Model::new("orders", "order_id")
            .with_table("orders")
            .with_dimension(Dimension::categorical("status"))
            .with_dimension(Dimension::categorical("status"));

        let err = graph.add_model(model).unwrap_err();
        assert!(err.to_string().contains("duplicate dimension 'status'"));
    }

    #[test]
    fn test_rejects_invalid_default_time_dimension() {
        let mut graph = SemanticGraph::new();
        let mut model = Model::new("orders", "order_id")
            .with_table("orders")
            .with_dimension(Dimension::categorical("status"));
        model.default_time_dimension = Some("status".to_string());

        let err = graph.add_model(model).unwrap_err();
        assert!(err
            .to_string()
            .contains("default_time_dimension 'status' must reference a time dimension"));
    }

    #[test]
    fn test_rejects_invalid_pre_aggregation_references() {
        let mut graph = SemanticGraph::new();
        let model = Model::new("orders", "order_id")
            .with_table("orders")
            .with_dimension(Dimension::time("created_at"))
            .with_pre_aggregation(PreAggregation {
                name: "monthly".to_string(),
                preagg_type: PreAggregationType::Rollup,
                rollups: None,
                union_with_source_data: false,
                measures: Some(vec!["missing_revenue".to_string()]),
                dimensions: Some(vec!["created_at".to_string()]),
                time_dimension: Some("created_at".to_string()),
                granularity: Some("month".to_string()),
                partition_granularity: None,
                build_range_start: None,
                build_range_end: None,
                scheduled_refresh: true,
                refresh_key: None,
                indexes: None,
                sql: None,
                meta: None,
            });

        let err = graph.add_model(model).unwrap_err();
        assert!(err
            .to_string()
            .contains("references unknown measure 'missing_revenue'"));
    }

    #[test]
    fn test_pre_aggregation_dimensions_accept_declared_foreign_keys() {
        for (dimension, accepted) in [
            ("status", true),
            ("tenant_id", true),
            ("customer_id", true),
            ("missing", false),
            ("customer_id__month", false),
        ] {
            let mut relationship = Relationship::many_to_one("customers");
            relationship.foreign_key_columns = Some(vec!["tenant_id".into(), "customer_id".into()]);
            let preagg = serde_json::from_value(serde_json::json!({
                "name": "by_customer", "measures": ["revenue"],
                "dimensions": [dimension]
            }))
            .unwrap();
            let model = Model::new("orders", "id")
                .with_table("orders")
                .with_dimension(Dimension::categorical("status"))
                .with_metric(Metric::sum("revenue", "amount"))
                .with_relationship(relationship)
                .with_pre_aggregation(preagg);
            let result = SemanticGraph::new().add_model(model);
            if accepted {
                result.unwrap();
            } else {
                assert!(result
                    .unwrap_err()
                    .to_string()
                    .contains("references unknown dimension"));
            }
        }
    }

    #[test]
    fn test_find_join_path() {
        let graph = create_test_graph();

        // Same model - empty path
        let path = graph.find_join_path("orders", "orders").unwrap();
        assert!(path.is_empty());

        // Direct relationship
        let path = graph.find_join_path("orders", "customers").unwrap();
        assert_eq!(path.steps.len(), 1);
        assert_eq!(path.steps[0].from_model, "orders");
        assert_eq!(path.steps[0].to_model, "customers");
        assert_eq!(path.steps[0].from_key, "customers_id");
        assert_eq!(path.steps[0].to_key, "id");
        assert_eq!(path.steps[0].from_keys, vec!["customers_id".to_string()]);
        assert_eq!(path.steps[0].to_keys, vec!["id".to_string()]);

        // Reverse relationship
        let path = graph.find_join_path("customers", "orders").unwrap();
        assert_eq!(path.steps.len(), 1);
    }

    #[test]
    fn test_edge_id_survives_direct_and_reverse_paths() {
        let mut graph = SemanticGraph::new();
        let mut relationship = Relationship::many_to_one("customers");
        relationship.edge_id = Some("orders_customer".to_string());
        let orders = Model::new("orders", "order_id")
            .with_table("orders")
            .with_relationship(relationship);
        let customers = Model::new("customers", "id").with_table("customers");

        graph.add_model(orders).unwrap();
        graph.add_model(customers).unwrap();

        let forward = graph.find_join_path("orders", "customers").unwrap();
        let reverse = graph.find_join_path("customers", "orders").unwrap();
        assert_eq!(forward.steps[0].edge_id.as_deref(), Some("orders_customer"));
        assert_eq!(reverse.steps[0].edge_id.as_deref(), Some("orders_customer"));
    }

    #[test]
    fn test_one_to_many_omitted_key_defaults_to_id() {
        let mut graph = SemanticGraph::new();

        let customers = Model::new("customers", "id")
            .with_table("customers")
            .with_relationship(Relationship::one_to_many("orders"));
        let orders = Model::new("orders", "id").with_table("orders");

        graph.add_model(customers).unwrap();
        graph.add_model(orders).unwrap();

        let path = graph.find_join_path("customers", "orders").unwrap();
        assert_eq!(path.steps.len(), 1);
        assert_eq!(path.steps[0].from_keys, vec!["id".to_string()]);
        assert_eq!(path.steps[0].to_keys, vec!["id".to_string()]);
    }

    #[test]
    fn test_many_to_one_omitted_keys_use_name_id_and_target_primary_key() {
        let mut graph = SemanticGraph::new();

        let orders = Model::new("orders", "order_id")
            .with_table("orders")
            .with_relationship(Relationship::many_to_one("customers"));
        let customers = Model::new("customers", "customer_uid").with_table("customers");

        graph.add_model(orders).unwrap();
        graph.add_model(customers).unwrap();

        let path = graph.find_join_path("orders", "customers").unwrap();
        assert_eq!(path.steps.len(), 1);
        assert_eq!(path.steps[0].from_keys, vec!["customers_id".to_string()]);
        assert_eq!(path.steps[0].to_keys, vec!["customer_uid".to_string()]);
    }

    #[test]
    fn one_to_one_uses_local_key_and_remote_foreign_key_in_both_directions() {
        for explicit_key in [false, true] {
            let mut graph = SemanticGraph::new();
            let mut relationship = Relationship::new("regions");
            relationship.r#type = RelationshipType::OneToOne;
            relationship.foreign_key = Some("region_record_id".into());
            if explicit_key {
                relationship.primary_key = Some("region_id".into());
            }
            graph
                .add_model(
                    Model::new("sales", "region_id")
                        .with_table("sales")
                        .with_relationship(relationship),
                )
                .unwrap();
            graph
                .add_model(Model::new("regions", "region_record_id").with_table("regions"))
                .unwrap();
            let forward = graph.find_join_path("sales", "regions").unwrap();
            assert_eq!(forward.steps[0].from_keys, vec!["region_id"]);
            assert_eq!(forward.steps[0].to_keys, vec!["region_record_id"]);
            let reverse = graph.find_join_path("regions", "sales").unwrap();
            assert_eq!(reverse.steps[0].from_keys, vec!["region_record_id"]);
            assert_eq!(reverse.steps[0].to_keys, vec!["region_id"]);
        }
    }

    #[test]
    fn test_one_to_one_omitted_key_defaults_to_id() {
        let mut graph = SemanticGraph::new();

        let mut relationship = Relationship::new("profiles");
        relationship.r#type = RelationshipType::OneToOne;

        let users = Model::new("users", "id")
            .with_table("users")
            .with_relationship(relationship);
        let profiles = Model::new("profiles", "id").with_table("profiles");

        graph.add_model(users).unwrap();
        graph.add_model(profiles).unwrap();

        let path = graph.find_join_path("users", "profiles").unwrap();
        assert_eq!(path.steps.len(), 1);
        assert_eq!(path.steps[0].from_keys, vec!["id".to_string()]);
        assert_eq!(path.steps[0].to_keys, vec!["id".to_string()]);
    }

    #[test]
    fn test_parse_reference() {
        let graph = create_test_graph();

        let (model, field, gran) = graph.parse_reference("orders.status").unwrap();
        assert_eq!(model, "orders");
        assert_eq!(field, "status");
        assert!(gran.is_none());

        let (model, field, gran) = graph.parse_reference("orders.order_date__month").unwrap();
        assert_eq!(model, "orders");
        assert_eq!(field, "order_date");
        assert_eq!(gran.unwrap(), "month");
    }

    #[test]
    fn test_fan_out_detection() {
        let graph = create_test_graph();

        // orders -> customers is many_to_one (no fan-out)
        let path = graph.find_join_path("orders", "customers").unwrap();
        assert!(!path.has_fan_out());
        assert!(path.fan_out_models().is_empty());
        assert!(path.fan_out_boundary().is_none());

        // customers -> orders is one_to_many (causes fan-out)
        let path = graph.find_join_path("customers", "orders").unwrap();
        assert!(path.has_fan_out());
        assert_eq!(path.fan_out_models(), vec!["orders"]);
        assert_eq!(path.fan_out_boundary(), Some("orders"));
    }

    #[test]
    fn legacy_relationship_sql_preserves_forward_and_reverse_keys() {
        let mut graph = SemanticGraph::new();
        let mut relationship = Relationship::many_to_one("customers").with_condition("customer_id");
        relationship.foreign_key = Some("customer_id".into());
        graph
            .add_model(
                Model::new("orders", "order_id")
                    .with_table("orders")
                    .with_relationship(relationship),
            )
            .unwrap();
        graph
            .add_model(Model::new("customers", "customer_key").with_table("customers"))
            .unwrap();
        for (from, to, from_key, to_key) in [
            ("orders", "customers", "customer_id", "customer_key"),
            ("customers", "orders", "customer_key", "customer_id"),
        ] {
            let path = graph.find_join_path(from, to).unwrap();
            assert_eq!(path.steps.len(), 1);
            assert!(path.steps[0].custom_condition.is_none());
            assert_eq!(path.steps[0].from_keys, vec![from_key]);
            assert_eq!(path.steps[0].to_keys, vec![to_key]);
        }
    }

    #[test]
    fn test_custom_join_condition() {
        let mut graph = SemanticGraph::new();

        // Create models with custom join condition
        let orders = Model::new("orders", "order_id")
            .with_table("orders")
            .with_relationship(
                Relationship::many_to_one("customers")
                    .with_condition("{from}.customer_id = {to}.id AND {to}.active = true"),
            );

        let customers = Model::new("customers", "id").with_table("customers");

        graph.add_model(orders).unwrap();
        graph.add_model(customers).unwrap();

        // Verify custom condition is preserved in join path
        let path = graph.find_join_path("orders", "customers").unwrap();
        assert_eq!(path.steps.len(), 1);
        assert!(path.steps[0].custom_condition.is_some());
        assert!(path.steps[0]
            .custom_condition
            .as_ref()
            .unwrap()
            .contains("{from}.customer_id = {to}.id"));
    }

    #[test]
    fn test_default_relationship_uses_target_primary_key() {
        let mut graph = SemanticGraph::new();

        let orders = Model::new("orders", "order_id")
            .with_table("orders")
            .with_relationship(Relationship {
                name: "customers".to_string(),
                target_model: None,
                active: true,
                edge_id: None,
                r#type: RelationshipType::ManyToOne,
                foreign_key: Some("customer_id".to_string()),
                foreign_key_columns: None,
                primary_key: None,
                primary_key_columns: None,
                through: None,
                through_foreign_key: None,
                through_foreign_key_columns: None,
                related_foreign_key: None,
                related_foreign_key_columns: None,
                sql: None,
                metadata: None,
            });

        let customers = Model::new("customers", "customer_id").with_table("customers");

        graph.add_model(orders).unwrap();
        graph.add_model(customers).unwrap();

        let path = graph.find_join_path("orders", "customers").unwrap();
        assert_eq!(path.steps.len(), 1);
        assert_eq!(path.steps[0].from_key, "customer_id");
        assert_eq!(path.steps[0].to_key, "customer_id");
        assert_eq!(path.steps[0].from_keys, vec!["customer_id".to_string()]);
        assert_eq!(path.steps[0].to_keys, vec!["customer_id".to_string()]);
    }

    #[test]
    fn test_many_to_many_with_through_builds_two_hop_path() {
        let mut graph = SemanticGraph::new();

        let orders = Model::new("orders", "order_id")
            .with_table("orders")
            .with_relationship(Relationship {
                name: "products".to_string(),
                target_model: None,
                active: true,
                edge_id: Some("orders_products".to_string()),
                r#type: RelationshipType::ManyToMany,
                foreign_key: None,
                foreign_key_columns: None,
                primary_key: Some("product_id".to_string()),
                primary_key_columns: None,
                through: Some("order_items".to_string()),
                through_foreign_key: Some("order_id".to_string()),
                through_foreign_key_columns: None,
                related_foreign_key: Some("product_id".to_string()),
                related_foreign_key_columns: None,
                sql: None,
                metadata: None,
            });
        let order_items = Model::new("order_items", "id").with_table("order_items");
        let products = Model::new("products", "product_id").with_table("products");

        graph.add_model(orders).unwrap();
        graph.add_model(order_items).unwrap();
        graph.add_model(products).unwrap();

        let path = graph.find_join_path("orders", "products").unwrap();
        assert_eq!(path.steps.len(), 2);
        assert!(graph.is_bridge_instance("order_items"));
        assert!(!graph.is_bridge_instance("products"));

        // orders -> order_items
        assert_eq!(path.steps[0].from_model, "orders");
        assert_eq!(path.steps[0].to_model, "order_items");
        assert_eq!(path.steps[0].from_key, "order_id");
        assert_eq!(path.steps[0].to_key, "order_id");
        assert_eq!(path.steps[0].from_keys, vec!["order_id".to_string()]);
        assert_eq!(path.steps[0].to_keys, vec!["order_id".to_string()]);
        assert_eq!(path.steps[0].relationship_type, RelationshipType::OneToMany);
        assert_eq!(path.steps[0].edge_id.as_deref(), Some("orders_products"));

        // order_items -> products
        assert_eq!(path.steps[1].from_model, "order_items");
        assert_eq!(path.steps[1].to_model, "products");
        assert_eq!(path.steps[1].from_key, "product_id");
        assert_eq!(path.steps[1].to_key, "product_id");
        assert_eq!(path.steps[1].from_keys, vec!["product_id".to_string()]);
        assert_eq!(path.steps[1].to_keys, vec!["product_id".to_string()]);
        assert_eq!(path.steps[1].relationship_type, RelationshipType::ManyToOne);
        assert_eq!(path.steps[1].edge_id.as_deref(), Some("orders_products"));

        let reverse_path = graph.find_join_path("products", "orders").unwrap();
        assert_eq!(reverse_path.steps.len(), 2);
        assert!(reverse_path
            .steps
            .iter()
            .all(|step| step.edge_id.as_deref() == Some("orders_products")));
    }

    #[test]
    fn test_many_to_many_through_preserves_composite_primary_keys() {
        let mut graph = SemanticGraph::new();

        let orders = Model::new("orders", "tenant_id")
            .with_primary_key_columns(vec!["tenant_id".to_string(), "order_id".to_string()])
            .with_table("orders")
            .with_relationship(Relationship {
                name: "products".to_string(),
                target_model: None,
                active: true,
                edge_id: None,
                r#type: RelationshipType::ManyToMany,
                foreign_key: None,
                foreign_key_columns: None,
                primary_key: None,
                primary_key_columns: None,
                through: Some("order_items".to_string()),
                through_foreign_key: Some("order_id".to_string()),
                through_foreign_key_columns: Some(vec![
                    "tenant_id".to_string(),
                    "order_id".to_string(),
                ]),
                related_foreign_key: Some("product_id".to_string()),
                related_foreign_key_columns: Some(vec![
                    "tenant_id".to_string(),
                    "product_id".to_string(),
                ]),
                sql: None,
                metadata: None,
            });
        let order_items = Model::new("order_items", "id").with_table("order_items");
        let products = Model::new("products", "tenant_id")
            .with_primary_key_columns(vec!["tenant_id".to_string(), "product_id".to_string()])
            .with_table("products");

        graph.add_model(orders).unwrap();
        graph.add_model(order_items).unwrap();
        graph.add_model(products).unwrap();

        let path = graph.find_join_path("orders", "products").unwrap();
        assert_eq!(path.steps.len(), 2);
        assert_eq!(
            path.steps[0].from_keys,
            vec!["tenant_id".to_string(), "order_id".to_string()]
        );
        assert_eq!(
            path.steps[0].to_keys,
            vec!["tenant_id".to_string(), "order_id".to_string()]
        );
        assert_eq!(
            path.steps[1].from_keys,
            vec!["tenant_id".to_string(), "product_id".to_string()]
        );
        assert_eq!(
            path.steps[1].to_keys,
            vec!["tenant_id".to_string(), "product_id".to_string()]
        );
    }

    #[test]
    fn test_find_join_path_with_composite_keys() {
        let mut graph = SemanticGraph::new();

        let order_items = Model::new("order_items", "order_id")
            .with_primary_key_columns(vec!["order_id".to_string(), "item_id".to_string()])
            .with_table("order_items");
        let shipments = Model::new("shipments", "shipment_id")
            .with_table("shipments")
            .with_relationship(Relationship::many_to_one("order_items").with_key_columns(
                vec!["order_id".to_string(), "item_id".to_string()],
                vec!["order_id".to_string(), "item_id".to_string()],
            ));

        graph.add_model(order_items).unwrap();
        graph.add_model(shipments).unwrap();

        let path = graph.find_join_path("shipments", "order_items").unwrap();
        assert_eq!(path.steps.len(), 1);
        assert_eq!(path.steps[0].from_key, "order_id");
        assert_eq!(path.steps[0].to_key, "order_id");
        assert_eq!(
            path.steps[0].from_keys,
            vec!["order_id".to_string(), "item_id".to_string()]
        );
        assert_eq!(
            path.steps[0].to_keys,
            vec!["order_id".to_string(), "item_id".to_string()]
        );
    }

    #[test]
    fn test_add_model_duplicate_name() {
        let mut graph = SemanticGraph::new();
        let orders_one = Model::new("orders", "order_id").with_table("orders");
        let orders_two = Model::new("orders", "id").with_table("orders_v2");

        graph.add_model(orders_one).unwrap();
        let err = graph.add_model(orders_two).unwrap_err();
        assert!(err.to_string().contains("Model 'orders' already exists"));
    }

    #[test]
    fn test_add_parameter() {
        let mut graph = create_test_graph();
        let parameter = Parameter {
            name: "status".to_string(),
            parameter_type: ParameterType::String,
            description: None,
            label: None,
            default_value: Some(serde_json::Value::String("pending".to_string())),
            allowed_values: None,
            default_to_today: false,
        };
        graph.add_parameter(parameter).unwrap();
        assert!(graph.get_parameter("status").is_some());
    }

    #[test]
    fn test_add_parameter_duplicate() {
        let mut graph = create_test_graph();
        let parameter = Parameter {
            name: "status".to_string(),
            parameter_type: ParameterType::String,
            description: None,
            label: None,
            default_value: None,
            allowed_values: None,
            default_to_today: false,
        };
        graph.add_parameter(parameter.clone()).unwrap();
        let err = graph.add_parameter(parameter).unwrap_err();
        assert!(err.to_string().contains("already exists"));
    }

    #[test]
    fn bfs_best_dist_prunes_dense_unreachable_graph() {
        let mut graph = SemanticGraph::new();
        for i in 0..14 {
            let mut model = Model::new(format!("n{i}"), "id").with_table(format!("n{i}"));
            for j in (i + 1)..14 {
                model = model.with_relationship(
                    Relationship::many_to_one(format!("n{j}")).with_keys(format!("k{j}"), "id"),
                );
            }
            graph.add_model(model).unwrap();
        }
        graph
            .add_model(Model::new("isolated", "id").with_table("isolated"))
            .unwrap();
        assert!(matches!(
            graph.find_join_path("n0", "isolated"),
            Err(SqlctxError::NoJoinPath { .. })
        ));
    }

    #[test]
    fn cyclic_role_definitions_terminate_without_infinite_expansion() {
        let mut graph = SemanticGraph::new();
        graph
            .add_model(
                Model::new("a", "id")
                    .with_table("a")
                    .with_relationship(role("to_b", "b", "b_id")),
            )
            .unwrap();
        graph
            .add_model(
                Model::new("b", "id")
                    .with_table("b")
                    .with_relationship(role("to_a", "a", "a_id")),
            )
            .unwrap();
        assert!(graph.get_model("to_b").is_some());
        assert!(graph.get_model("to_a").is_some());
    }

    #[test]
    fn distinct_explicit_reverse_relationship_remains_ambiguous() {
        let mut graph = SemanticGraph::new();
        graph
            .add_model(
                Model::new("a", "id")
                    .with_table("a")
                    .with_relationship(Relationship::many_to_one("b").with_keys("b_id", "id")),
            )
            .unwrap();
        graph
            .add_model(
                Model::new("b", "id")
                    .with_table("b")
                    .with_relationship(Relationship::many_to_one("a").with_keys("alt_a_id", "id")),
            )
            .unwrap();
        assert!(matches!(
            graph.find_join_path("b", "a"),
            Err(SqlctxError::AmbiguousJoinPath { .. })
        ));
    }

    #[test]
    fn directed_population_paths_skips_leaf_to_leaf_ambiguity() {
        let mut graph = SemanticGraph::new();
        let mut r_left = Relationship::many_to_one("left").with_keys("left_id", "id");
        r_left.metadata = Some(serde_json::json!({"reversible": false}));
        let mut r_right = Relationship::many_to_one("right").with_keys("right_id", "id");
        r_right.metadata = Some(serde_json::json!({"reversible": false}));
        graph
            .add_model(
                Model::new("root", "id")
                    .with_table("root")
                    .with_relationship(r_left)
                    .with_relationship(r_right),
            )
            .unwrap();
        graph
            .add_model(
                Model::new("left", "id")
                    .with_table("left")
                    .with_relationship(Relationship::many_to_one("right").with_keys("k1", "id"))
                    .with_relationship(Relationship::many_to_one("right").with_keys("k2", "id")),
            )
            .unwrap();
        graph
            .add_model(Model::new("right", "id").with_table("right"))
            .unwrap();
        let required = HashSet::from(["root".into(), "left".into(), "right".into()]);
        let paths = graph.population_paths(&required, Some("root")).unwrap();
        assert!(!paths.is_empty());
    }

    #[test]
    fn repeated_employee_role_keeps_terminal_manager_edge() {
        let mut graph = SemanticGraph::new();
        graph
            .add_model(
                Model::new("employees", "id")
                    .with_table("staff")
                    .with_relationship(role("manager", "employees", "manager_id")),
            )
            .unwrap();
        graph
            .add_model(
                Model::new("orders", "id")
                    .with_table("orders")
                    .with_relationship(role("sales_rep", "employees", "rep_id")),
            )
            .unwrap();
        let path = graph.find_join_path("orders", "sales_rep$manager").unwrap();
        assert_eq!(path.steps.len(), 2);
        assert_eq!(path.steps[0].from_key, "rep_id");
        assert_eq!(path.steps[1].from_key, "manager_id");
        assert!(graph.get_model("sales_rep$manager$manager").is_none());
    }

    #[test]
    fn reciprocal_equality_joins_deduplicate_only_matching_columns() {
        for field in ["customer_id", "buyer_id"] {
            let mut graph = SemanticGraph::new();
            graph
                .add_model(
                    Model::new("orders", "id")
                        .with_table("orders")
                        .with_relationship(
                            Relationship::many_to_one("customers")
                                .with_condition("{from}.customer_id = {to}.id"),
                        ),
                )
                .unwrap();
            graph
                .add_model(
                    Model::new("customers", "id")
                        .with_table("customers")
                        .with_relationship(
                            Relationship::one_to_many("orders")
                                .with_condition(format!("{{from}}.id={{to}}.{field}")),
                        ),
                )
                .unwrap();
            for (a, b) in [("orders", "customers"), ("customers", "orders")] {
                let path = graph.find_join_path(a, b);
                if field == "customer_id" {
                    assert_eq!(path.unwrap().steps.len(), 1);
                } else {
                    assert!(matches!(path, Err(SqlctxError::AmbiguousJoinPath { .. })));
                }
            }
        }
    }

    #[test]
    fn layered_diamonds_propagate_ties_and_preferred_routes() {
        let mut graph = SemanticGraph::new();
        let mut context = HashSet::new();
        // Many equally short paths, but only two alternatives per layer.
        for i in 0..24 {
            let next = format!("hub{}", i + 1);
            let left = format!("left{i}");
            let right = format!("right{i}");
            context.insert(left.clone());
            for branch in [&left, &right] {
                graph
                    .add_model(
                        Model::new(branch.clone(), "id")
                            .with_table(branch.clone())
                            .with_relationship(Relationship::many_to_one(next.clone())),
                    )
                    .unwrap();
            }
            let hub = format!("hub{i}");
            graph
                .add_model(
                    Model::new(hub.clone(), "id")
                        .with_table(hub)
                        .with_relationship(Relationship::many_to_one(left))
                        .with_relationship(Relationship::many_to_one(right)),
                )
                .unwrap();
        }
        graph
            .add_model(Model::new("hub24", "id").with_table("end_table"))
            .unwrap();
        assert!(matches!(
            graph.find_join_path("hub0", "hub24"),
            Err(SqlctxError::AmbiguousJoinPath { .. })
        ));
        let preferred = graph
            .find_join_path_with_context("hub0", "hub24", Some(&context))
            .unwrap();
        assert_eq!(preferred.steps.len(), 48);
        assert!(preferred
            .steps
            .iter()
            .step_by(2)
            .all(|s| context.contains(&s.to_model)));
        context.remove("left0");
        assert!(matches!(
            graph.find_join_path_with_context("hub0", "hub24", Some(&context)),
            Err(SqlctxError::AmbiguousJoinPath { .. })
        ));
    }

    #[test]
    fn reciprocal_composite_joins_compare_every_key() {
        for second in ["part_b", "other"] {
            let mut graph = SemanticGraph::new();
            graph
                .add_model(
                    Model::new("orders", "part_a")
                        .with_table("raw_orders")
                        .with_primary_key_columns(vec!["part_a".into(), "part_b".into()])
                        .with_metric(Metric::sum("revenue", "amount"))
                        .with_relationship(Relationship::one_to_many("items").with_condition(
                            "{from}.part_a = {to}.part_a AND {from}.part_b = {to}.part_b",
                        )),
                )
                .unwrap();
            let condition =
                format!("{{from}}.part_a = {{to}}.part_a and {{from}}.{second} = {{to}}.part_b");
            graph
                .add_model(
                    Model::new("items", "id")
                        .with_table("raw_items")
                        .with_dimension(Dimension::categorical("category"))
                        .with_relationship(
                            Relationship::many_to_one("orders").with_condition(condition),
                        ),
                )
                .unwrap();
            for (from, to) in [("items", "orders"), ("orders", "items")] {
                let path = graph.find_join_path(from, to);
                if second == "part_b" {
                    assert_eq!(path.unwrap().steps.len(), 1);
                } else {
                    assert!(matches!(path, Err(SqlctxError::AmbiguousJoinPath { .. })));
                }
            }
        }
    }
}
