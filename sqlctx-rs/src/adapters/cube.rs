//! Cube.js adapter: imports Cube YAML (`cubes:`) into the semantic graph.

use regex::Regex;
use serde::{Deserialize, Serialize};

use crate::core::{
    rewrite_cube_qualifier, Aggregation, Dimension, DimensionType, Metric, MetricType, Model,
    Relationship, RelationshipType, Segment,
};
use crate::error::{Result, SqlctxError};

use super::{Adapter, ParsedDocument};

/// Adapter for importing Cube.js semantic definitions.
#[derive(Debug, Default, Clone, Copy)]
pub struct CubeAdapter;

impl CubeAdapter {
    pub fn new() -> Self {
        Self
    }

    /// Parse Cube YAML content into core models.
    pub fn parse_models(&self, content: &str) -> Result<Vec<Model>> {
        let config: CubeConfig = serde_yaml::from_str(content)
            .map_err(|e| SqlctxError::Validation(format!("YAML parse error: {e}")))?;
        config.try_into_models()
    }
}

// Cube allows vendor-specific metadata, so rejecting all unknown properties
// would also reject harmless descriptions. Reject unsupported execution
// features before deserializing the supported subset instead.
fn validate_cube_features(document: &serde_yaml::Value) -> Result<()> {
    use serde_yaml::Value;
    fn reject(node: &Value, path: &str, keys: &[&str]) -> Result<()> {
        for key in keys {
            if let Some(value) = node.get(*key) {
                if value.is_null()
                    || value.as_bool() == Some(false)
                    || value.as_sequence().is_some_and(Vec::is_empty)
                {
                    continue;
                }
                return Err(SqlctxError::Validation(format!(
                    "{path}.{key} is unsupported by the native Cube importer"
                )));
            }
        }
        Ok(())
    }
    reject(document, "Cube", &["views"])?;
    for (i, cube) in document["cubes"]
        .as_sequence()
        .into_iter()
        .flatten()
        .enumerate()
    {
        let path = format!("cubes[{i}]");
        reject(
            cube,
            &path,
            &[
                "access_policy",
                "accessPolicy",
                "extends",
                "default_filters",
                "defaultFilters",
            ],
        )?;
        for key in ["public", "shown"] {
            if cube.get(key).and_then(Value::as_bool) == Some(false) {
                return Err(SqlctxError::Validation(format!(
                    "{path}.{key}: hidden cubes are unsupported by the native Cube importer"
                )));
            }
        }
        for (j, field) in cube["dimensions"]
            .as_sequence()
            .into_iter()
            .flatten()
            .enumerate()
        {
            reject(
                field,
                &format!("{path}.dimensions[{j}]"),
                &[
                    "case",
                    "sub_query",
                    "subQuery",
                    "latitude",
                    "longitude",
                    "granularities",
                    "mask",
                ],
            )?;
            if let Some(kind) = field["type"].as_str() {
                if !matches!(kind, "string" | "time" | "boolean" | "number") {
                    return Err(SqlctxError::Validation(format!(
                        "{path}.dimensions[{j}].type '{kind}' is unsupported by the native Cube importer"
                    )));
                }
            }
        }
        for (j, measure) in cube["measures"]
            .as_sequence()
            .into_iter()
            .flatten()
            .enumerate()
        {
            reject(
                measure,
                &format!("{path}.measures[{j}]"),
                &[
                    "rolling_window",
                    "rollingWindow",
                    "multi_stage",
                    "multiStage",
                    "time_shift",
                    "timeShift",
                    "group_by",
                    "groupBy",
                    "reduce_by",
                    "reduceBy",
                    "add_group_by",
                    "addGroupBy",
                    "order_by",
                    "orderBy",
                    "mask",
                ],
            )?;
            if let Some(kind) = measure["type"].as_str() {
                if CubeMeasure::aggregation(kind).is_none() {
                    return Err(SqlctxError::Validation(format!(
                        "{path}.measures[{j}].type '{kind}' is unsupported by the native Cube importer"
                    )));
                }
            }
        }
    }
    Ok(())
}

impl Adapter for CubeAdapter {
    fn parse_document(&self, content: &str) -> Result<ParsedDocument> {
        Ok(ParsedDocument {
            models: self.parse_models(content)?,
            explicit_relationships: true,
            ..Default::default()
        })
    }
}

// =============================================================================
// Cube.js Format Schema
// =============================================================================

/// Root schema for Cube.js YAML files
#[derive(Debug, Clone, Serialize, Deserialize, Default)]
#[serde(try_from = "serde_yaml::Value")]
pub struct CubeConfig {
    #[serde(default)]
    pub cubes: Vec<CubeDefinition>,
}

impl TryFrom<serde_yaml::Value> for CubeConfig {
    type Error = SqlctxError;

    fn try_from(document: serde_yaml::Value) -> Result<Self> {
        #[derive(Deserialize)]
        struct Root {
            #[serde(default)]
            cubes: Vec<CubeDefinition>,
        }
        validate_cube_features(&document)?;
        let root: Root =
            serde_yaml::from_value(document).map_err(|e| SqlctxError::Validation(e.to_string()))?;
        Ok(Self { cubes: root.cubes })
    }
}

fn default_public() -> bool {
    true
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct CubeDefinition {
    pub name: String,
    #[serde(alias = "sqlTable")]
    pub sql_table: Option<String>,
    pub sql: Option<String>,
    pub description: Option<String>,
    #[serde(default)]
    pub dimensions: Vec<CubeDimension>,
    #[serde(default)]
    pub measures: Vec<CubeMeasure>,
    #[serde(default)]
    pub segments: Vec<CubeSegment>,
    #[serde(default)]
    pub joins: Vec<CubeJoin>,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct CubeJoin {
    pub name: String,
    pub sql: Option<String>,
    pub relationship: Option<String>,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct CubeDimension {
    pub name: String,
    #[serde(default = "default_public", alias = "shown")]
    pub public: bool,
    #[serde(default, alias = "primaryKey")]
    pub primary_key: bool,
    #[serde(rename = "type")]
    pub dim_type: Option<String>,
    pub sql: Option<String>,
    pub description: Option<String>,
    pub title: Option<String>,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct CubeMeasure {
    pub name: String,
    #[serde(default = "default_public", alias = "shown")]
    pub public: bool,
    #[serde(rename = "type")]
    pub measure_type: Option<String>,
    pub sql: Option<String>,
    pub description: Option<String>,
    pub title: Option<String>,
    #[serde(default)]
    pub filters: Vec<CubeFilter>,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct CubeFilter {
    pub sql: String,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct CubeSegment {
    pub name: String,
    #[serde(default = "default_public", alias = "shown")]
    pub public: bool,
    pub sql: String,
    pub description: Option<String>,
}

// =============================================================================
// Conversion to Core Types
// =============================================================================

impl CubeConfig {
    /// Compatibility API. Invalid imports yield no models, never a partial graph.
    /// Use [Self::try_into_models] to receive the validation error.
    pub fn into_models(self) -> Vec<Model> {
        self.try_into_models().unwrap_or_else(|error| {
            eprintln!("warning: Cube import failed: {error}");
            Vec::new()
        })
    }

    pub fn try_into_models(self) -> Result<Vec<Model>> {
        let mut models = self
            .cubes
            .into_iter()
            .map(CubeDefinition::into_model)
            .collect::<Result<Vec<_>>>()?;
        bind_cube_joins(models.iter_mut())?;
        Ok(models)
    }
}

impl CubeDefinition {
    fn into_model(self) -> Result<Model> {
        let primary_key_columns: Vec<_> = self
            .dimensions
            .iter()
            .filter(|dimension| dimension.primary_key)
            .map(|dimension| dimension.name.clone())
            .collect();

        let self_name = self.name.clone();
        let metadata = (!self.segments.is_empty())
            .then(|| serde_json::json!({"cube": {"physical_segments": true}}));
        let relationships = self
            .joins
            .into_iter()
            .map(|join| relationship_from_cube_join(&self_name, join))
            .collect::<Result<Vec<_>>>()?;

        Ok(Model {
            name: self.name,
            table: self.sql_table,
            sql: self.sql,
            source_uri: None,
            extends: None,
            primary_key: primary_key_columns.first().cloned().unwrap_or_default(),
            primary_key_columns,
            unique_keys: None,
            dimensions: self
                .dimensions
                .into_iter()
                .map(|d| d.into_dimension(&self_name))
                .collect(),
            metrics: self
                .measures
                .into_iter()
                .map(|m| m.into_metric(&self_name))
                .collect::<Result<Vec<_>>>()?,
            relationships,
            segments: self
                .segments
                .into_iter()
                .map(|s| s.into_segment(&self_name))
                .collect(),
            pre_aggregations: Vec::new(),
            required_filters: Vec::new(),
            required_filters_or_groups: Vec::new(),
            visibility: None,
            security: None,
            invariant_filters: Vec::new(),
            default_time_dimension: None,
            default_grain: None,
            label: None,
            description: self.description,
            metadata,
            meta: None,
        })
    }
}

impl CubeDimension {
    fn into_dimension(self, cube_name: &str) -> Dimension {
        let dim_type = match self.dim_type.as_deref() {
            Some("time") => DimensionType::Time,
            Some("boolean") => DimensionType::Boolean,
            Some("number") => DimensionType::Numeric,
            _ => DimensionType::Categorical, // string, etc.
        };

        // Strip ${CUBE}. prefix from SQL
        let sql = self
            .sql
            .map(|s| rewrite_cube_qualifier(&s, cube_name, None));

        Dimension {
            name: self.name,
            r#type: dim_type,
            logical_data_type: None,
            declared_is_time: None,
            sql,
            granularity: None,
            supported_granularities: None,
            label: self.title,
            description: self.description,
            metadata: None,
            meta: None,
            format: None,
            value_format_name: None,
            parent: None,
            window: None,
            public: self.public,
        }
    }
}

impl CubeMeasure {
    fn aggregation(kind: &str) -> Option<(MetricType, Option<Aggregation>)> {
        let agg = match kind {
            "count" => Aggregation::Count,
            "countDistinct" | "count_distinct" => Aggregation::CountDistinct,
            "countDistinctApprox" | "count_distinct_approx" => Aggregation::ApproxCountDistinct,
            "sum" => Aggregation::Sum,
            "avg" => Aggregation::Avg,
            "min" => Aggregation::Min,
            "max" => Aggregation::Max,
            "stddev" => Aggregation::Stddev,
            "stddev_pop" => Aggregation::StddevPop,
            "variance" => Aggregation::Variance,
            "variance_pop" => Aggregation::VariancePop,
            "number" => return Some((MetricType::Derived, None)),
            _ => return None,
        };
        Some((MetricType::Simple, Some(agg)))
    }

    fn into_metric(self, cube_name: &str) -> Result<Metric> {
        let kind = self.measure_type.as_deref().unwrap_or("count");
        let (metric_type, agg) = Self::aggregation(kind).ok_or_else(|| {
            SqlctxError::Validation(format!("Unsupported Cube measure type '{kind}'"))
        })?;
        let sql = self
            .sql
            .map(|s| rewrite_cube_qualifier(&s, cube_name, None));

        // Convert filters
        let filters = self
            .filters
            .into_iter()
            .map(|f| rewrite_cube_qualifier(&f.sql, cube_name, None))
            .collect();

        Ok(Metric {
            name: self.name,
            extends: None,
            logical_data_type: None,
            r#type: metric_type,
            agg,
            sql,
            sql_is_complete: false,
            count_big: false,
            numerator: None,
            denominator: None,
            offset_window: None,
            filters,
            label: self.title,
            description: self.description,
            metadata: None,
            meta: None,
            window: None,
            grain_to_date: None,
            window_expression: None,
            window_frame: None,
            window_order: None,
            base_metric: None,
            comparison_type: None,
            time_offset: None,
            calculation: None,
            entity: None,
            base_event: None,
            conversion_event: None,
            conversion_window: None,
            steps: None,
            cohort_event: None,
            activity_event: None,
            periods: None,
            retention_granularity: None,
            inner_metrics: None,
            entity_dimensions: None,
            having: None,
            fill_nulls_with: None,
            format: None,
            value_format_name: None,
            drill_fields: None,
            non_additive_dimension: None,
            non_additive_window: None,
            non_additive_window_groupings: None,
            public: self.public,
        })
    }
}

impl CubeSegment {
    fn into_segment(self, cube_name: &str) -> Segment {
        let sql = rewrite_cube_qualifier(&self.sql, cube_name, Some("{model}"));

        Segment {
            name: self.name,
            sql,
            description: self.description,
            public: self.public,
        }
    }
}

fn relationship_type(kind: Option<&str>) -> Option<RelationshipType> {
    match kind.map(str::to_ascii_lowercase).as_deref() {
        Some("one_to_one" | "onetoone" | "has_one" | "hasone") => Some(RelationshipType::OneToOne),
        Some("one_to_many" | "onetomany" | "has_many" | "hasmany") => {
            Some(RelationshipType::OneToMany)
        }
        Some("many_to_many" | "manytomany") => Some(RelationshipType::ManyToMany),
        Some("many_to_one" | "manytoone" | "belongs_to" | "belongsto") | None => {
            Some(RelationshipType::ManyToOne)
        }
        _ => None,
    }
}

/// Only match braces classified as SQL tokens, never text inside comments,
/// string literals or quoted identifiers. Match offsets are bytes, while
/// polyglot's spans count characters.
fn cube_member_offsets(sql: &str) -> Result<std::collections::HashSet<usize>> {
    use polyglot_sql::{dialects::Dialect, DialectType, TokenType};
    let tokens = Dialect::get(DialectType::DuckDB)
        .tokenize(sql)
        .map_err(|err| SqlctxError::SqlParse(err.to_string()))?;
    let bytes: Vec<_> = sql.char_indices().map(|(offset, _)| offset).collect();
    Ok(tokens
        .iter()
        .filter(|token| token.token_type == TokenType::LBrace)
        .map(|token| bytes[token.span.start])
        .collect())
}

/// The SQL emitter quotes the synthetic table name. Only unquote that
/// qualifier, since an authored key literal may contain the same text.
fn unquote_join_alias(sql: &str, alias: &str) -> Result<String> {
    use polyglot_sql::{dialects::Dialect, DialectType, TokenType};
    let tokens = Dialect::get(DialectType::DuckDB)
        .tokenize(sql)
        .map_err(|err| SqlctxError::SqlParse(err.to_string()))?;
    let mut chars: Vec<_> = sql.chars().collect();
    for window in tokens.windows(2).rev() {
        if matches!(
            window[0].token_type,
            TokenType::Identifier | TokenType::QuotedIdentifier
        ) && window[0].text == alias
            && window[1].token_type == TokenType::Dot
        {
            chars.splice(window[0].span.start..window[0].span.end, alias.chars());
        }
    }
    Ok(chars.into_iter().collect())
}

/// A plain equality can use structured keys, which bind semantic dimensions.
/// A trailing column always means the physical column, even when a dimension
/// has the same name. Custom predicates, conversely, always read raw columns
/// so they need the actual SQL for any in-brace computed member.
fn convert_cube_join(
    self_name: &str,
    join_name: &str,
    rel_type: RelationshipType,
    sql: &str,
    models: Option<(&Model, &Model)>,
) -> Result<Relationship> {
    use polyglot_sql::DialectType;
    let unsupported = || {
        SqlctxError::Validation(format!(
        "Unsupported Cube join '{self_name}' -> '{join_name}': expected references to both cubes"
    ))
    };
    let mut offsets = cube_member_offsets(sql)?;
    static MEMBER: once_cell::sync::Lazy<Regex> = once_cell::sync::Lazy::new(|| {
        Regex::new(r#"\$?\{(\w+)(?:\.(\w+))?\}(?:\s*\.\s*(\w+|"(?:[^"]|"")*"))?"#)
            .expect("valid Cube member regex")
    });
    let mut native = String::new();
    let mut residual = String::new();
    let mut from = None;
    let mut to = None;
    let mut raw_shadow = false;
    let mut last = 0;
    for captures in MEMBER.captures_iter(sql) {
        let full = captures.get(0).unwrap();
        let head = captures.get(1).unwrap();
        if !offsets.remove(&(head.start() - 1)) {
            continue;
        }
        let (side, owner, field) = match head.as_str() {
            name if name == "CUBE" || name == self_name => {
                ("from", models.map(|(m, _)| m), &mut from)
            }
            name if name == join_name => ("to", models.map(|(_, m)| m), &mut to),
            _ => return Err(unsupported()),
        };
        let member = captures.get(2);
        let column = captures.get(3);
        if member.is_some() && column.is_some() {
            return Err(unsupported());
        }
        let name = member.or(column).ok_or_else(unsupported)?.as_str();
        raw_shadow |= name.starts_with('"');
        *field = Some(name);
        let prefix = &sql[last..full.start()];
        native.push_str(prefix);
        residual.extend(prefix.chars().filter(|c| !c.is_whitespace()));
        residual.push('@');
        let alias = format!("{{{side}}}");
        if let Some(model) = owner.filter(|m| {
            m.get_dimension(name)
                .and_then(|d| d.sql.as_deref())
                .is_some_and(|s| s != name)
        }) {
            if member.is_some() {
                let bound =
                    crate::core::key_expression(model, name, Some(&alias), DialectType::DuckDB)?;
                let expression = polyglot_sql::generate(&bound, DialectType::DuckDB)
                    .map_err(|err| SqlctxError::SqlGeneration(err.to_string()))?;
                native.push_str(&format!("({})", unquote_join_alias(&expression, &alias)?));
            } else {
                raw_shadow = true;
                native.push_str(&format!("{alias}.{name}"));
            }
        } else {
            native.push_str(&format!("{alias}.{name}"));
        }
        last = full.end();
    }
    native.push_str(&sql[last..]);
    let (Some(from), Some(to)) = (from, to) else {
        return Err(unsupported());
    };
    if !offsets.is_empty() {
        return Err(unsupported());
    }
    let mut rel = Relationship::new(join_name);
    rel.r#type = rel_type.clone();
    if models.is_none() {
        rel.metadata = Some(serde_json::json!({"cube_join":sql}));
    }
    if !raw_shadow && residual == "@=@" && sql[last..].trim().is_empty() {
        match rel_type {
            RelationshipType::ManyToOne => return Ok(rel.with_keys(from, to)),
            RelationshipType::OneToMany => return Ok(rel.with_keys(to, from)),
            _ => {}
        }
    }
    Ok(rel.with_condition(native))
}

/// Directory loads can supply the target in a different file. Retain unresolved
/// predicates until both endpoints are present, then discard adapter metadata.
pub(crate) fn bind_cube_joins<'a>(models: impl Iterator<Item = &'a mut Model>) -> Result<()> {
    let mut models: Vec<_> = models.collect();
    let positions: std::collections::HashMap<_, _> = models
        .iter()
        .enumerate()
        .map(|(i, model)| (model.name.clone(), i))
        .collect();
    for i in 0..models.len() {
        for j in 0..models[i].relationships.len() {
            let origin = &models[i];
            let rel = &origin.relationships[j];
            let Some(sql) = rel
                .metadata
                .as_ref()
                .and_then(|meta| meta["cube_join"].as_str())
            else {
                continue;
            };
            let Some(&target) = positions.get(&rel.name) else {
                continue;
            };
            models[i].relationships[j] = convert_cube_join(
                &origin.name,
                &rel.name,
                rel.r#type.clone(),
                sql,
                Some((origin, models[target])),
            )?;
        }
    }
    Ok(())
}

fn relationship_from_cube_join(self_name: &str, join: CubeJoin) -> Result<Relationship> {
    let kind = relationship_type(join.relationship.as_deref()).ok_or_else(|| {
        SqlctxError::Validation(format!(
            "Unsupported Cube join relationship '{}' -> '{}'",
            self_name, join.name
        ))
    })?;
    convert_cube_join(
        self_name,
        &join.name,
        kind,
        join.sql.as_deref().unwrap_or_default(),
        None,
    )
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn cube_preserves_ordered_primary_key_members_and_raw_columns() {
        let yaml = r#"
cubes:
  - name: sales
    sql_table: sales
    dimensions:
      - {name: item, primary_key: true, sql: "{CUBE}.item_id"}
      - {name: amount, sql: amount}
      - {name: ticket, primaryKey: true, sql: "LOWER({CUBE}.ticket_id)"}
"#;
        let models = CubeAdapter.parse_models(yaml).unwrap();
        assert_eq!(models[0].primary_keys(), ["item", "ticket"]);
        assert_eq!(models[0].dimensions[0].sql.as_deref(), Some("item_id"));
        assert_eq!(
            models[0].dimensions[2].sql.as_deref(),
            Some("LOWER(ticket_id)")
        );
    }

    #[test]
    fn cube_rejects_unsupported_semantics_before_building_models() {
        for (key, extra) in [
            ("access_policy", "access_policy: [{group: viewer}]"),
            ("public", "public: false"),
            ("switch", "dimensions: [{name: currency, type: switch}]"),
            (
                "granularities",
                "dimensions: [{name: week, type: time, granularities: [{name: fiscal}]}]",
            ),
            ("rank", "measures: [{name: pos, type: rank}]"),
            (
                "running_total",
                "measures: [{name: total, type: running_total}]",
            ),
            (
                "addGroupBy",
                "measures: [{name: total, addGroupBy: [country]}]",
            ),
            ("mask", "measures: [{name: revenue, type: sum, mask: 1000}]"),
            ("case", "dimensions: [{name: tier, case: {}}]"),
            ("sub_query", "dimensions: [{name: total, sub_query: true}]"),
            (
                "rolling_window",
                "measures: [{name: revenue, type: sum, rolling_window: {}}]",
            ),
            (
                "time_shift",
                "measures: [{name: prior, time_shift: [{interval: 1 year}]}]",
            ),
            (
                "multi_stage",
                "measures: [{name: total, multi_stage: true}]",
            ),
        ] {
            let yaml = format!("cubes:\n  - name: orders\n    sql_table: orders\n    {extra}");
            let err = CubeAdapter.parse_models(&yaml).unwrap_err().to_string();
            assert!(err.contains(key), "{err}");
            assert!(serde_yaml::from_str::<CubeConfig>(&yaml).is_err());
        }
        assert!(CubeAdapter
            .parse_models("cubes: []\nviews: [{name: orders}]")
            .is_err());
        assert!(
            crate::load_from_string("views: [{name: orders, cubes: [{join_path: sales}]}]")
                .unwrap_err()
                .to_string()
                .contains("Cube.views")
        );
    }

    #[test]
    fn cube_preserves_member_visibility() {
        let graph = crate::load_from_string(
            r#"
cubes:
  - name: orders
    sql_table: orders
    dimensions: [{name: id, primaryKey: true, public: false}]
    measures: [{name: total, type: count, shown: false}]
    segments: [{name: open, sql: "{orders}.status = 'open'", public: false}]
"#,
        )
        .unwrap();
        let orders = graph.get_model("orders").unwrap();
        assert!(!orders.dimensions[0].public);
        assert!(!orders.metrics[0].public);
        assert!(!orders.segments[0].public);
        assert_eq!(orders.segments[0].get_sql("o"), "o.status = 'open'");
        let mut query = crate::SemanticQuery::new().with_metrics(vec!["orders.total".into()]);
        query.enforce_visibility = true;
        let error = crate::SqlGenerator::new(&graph)
            .generate(&query)
            .unwrap_err();
        assert!(error.to_string().contains("not public"), "{error}");
    }

    #[test]
    fn cube_join_distinguishes_raw_columns_and_computed_members_across_files() {
        let orders = r#"
  - name: orders
    sql_table: orders
    dimensions: [{name: id, primary_key: true}, {name: region_id}]
    measures: [{name: total, type: count}]
    joins: [{name: customers, relationship: belongsTo, sql: "{CUBE}.customer_id = TARGET"}]
"#;
        let customers = r#"
  - name: customers
    sql_table: customers
    dimensions:
      - {name: id, primary_key: true, sql: "LOWER({customers}.raw_id)"}
      - {name: city}
  - name: regions
    sql_table: regions
"#;
        for (target, expected) in [
            ("{customers}.id", "orders_cte.customer_id = customers_cte.id"),
            ("{customers.id}", "orders_cte.customer_id = LOWER(customers_cte.raw_id)"),
            ("{customers.id} AND {CUBE}.tenant = {customers}.tenant", "orders_cte.customer_id = (LOWER(customers_cte.raw_id)) AND orders_cte.tenant = customers_cte.tenant"),
        ] {
            let orders = orders.replace("TARGET", target);
            let single = crate::load_from_string(&format!("cubes:{orders}{customers}")).unwrap();
            let split = crate::config::load_literal_sources_with_metadata([
                ("orders.yml".into(), format!("cubes:{orders}")),
                ("customers.yml".into(), format!("cubes:{customers}")),
            ]).unwrap().graph;
            for graph in [single, split] {
                let model = graph.get_model("orders").unwrap();
                assert!(model.get_relationship("regions").is_none());
                let query = crate::SemanticQuery::new().with_metrics(vec!["orders.total".into()]).with_dimensions(vec!["customers.city".into()]);
                let sql = crate::SqlGenerator::new(&graph).generate(&query).unwrap();
                assert!(sql.contains(expected), "{sql}");
            }
        }
    }

    #[test]
    fn cube_join_aliases_leave_literals_intact_in_both_directions() {
        let graph = crate::load_from_string(
            r#"
cubes:
  - name: orders
    sql_table: orders
    dimensions: [{name: status}]
    measures: [{name: total, type: count}]
    joins:
      - name: customers
        relationship: one_to_one
        sql: >-
          {CUBE}.customer_id = {customers.id}
          AND {CUBE}.label = 'é {from} {to} __TEMP__'
  - name: customers
    sql_table: customers
    dimensions:
      - name: id
        sql: >-
          LOWER('"{to}".' || {CUBE}.raw_id)
      - {name: city}
    measures: [{name: total, type: count}]
"#,
        )
        .unwrap();
        for (metric, dimension) in [
            ("orders.total", "customers.city"),
            ("customers.total", "orders.status"),
        ] {
            let query = crate::SemanticQuery::new()
                .with_metrics(vec![metric.into()])
                .with_dimensions(vec![dimension.into()]);
            let sql = crate::SqlGenerator::new(&graph).generate(&query).unwrap();
            assert!(
                sql.contains("orders_cte.label = 'é {from} {to} __TEMP__'"),
                "{sql}"
            );
            assert!(
                sql.contains(r#"LOWER('"{to}".' || customers_cte.raw_id)"#),
                "{sql}"
            );
        }
    }

    #[test]
    fn cube_segments_read_physical_columns_even_when_a_dimension_shadows_them() {
        let graph = crate::load_from_string(
            r#"
cubes:
  - name: orders
    sql_table: orders
    dimensions: [{name: status, sql: "LOWER({CUBE}.real_status)"}]
    measures: [{name: total, type: count}]
    segments:
      - {name: paid, sql: "{CUBE}.status = 'ok'"}
      - {name: bare, sql: "status = 'ok'"}
"#,
        )
        .unwrap();
        for segment in ["paid", "bare"] {
            let query = crate::SemanticQuery::new()
                .with_metrics(vec!["orders.total".into()])
                .with_segments(vec![format!("orders.{segment}")])
                .with_filters(vec!["orders.status = 'active'".into()]);
            let sql = crate::SqlGenerator::new(&graph).generate(&query).unwrap();
            assert!(sql.contains("LOWER(real_status)"), "{sql}");
            assert!(sql.contains("status = 'ok'"), "{sql}");
        }
    }

    #[test]
    fn cube_join_preserves_quoted_references_and_legacy_direction() {
        let yaml = r#"
cubes:
  - name: users
    sql_table: users
    joins:
      - name: orders
        relationship: hasMany
        sql: >-
          {CUBE}.id = {orders}."buyer id" AND {CUBE}.label = 'é ${other.label}' /* {other.x} */
  - name: orders
    sql_table: orders
"#;
        let models = CubeAdapter.parse_models(yaml).unwrap();
        let rel = &models[0].relationships[0];
        assert_eq!(rel.r#type, RelationshipType::OneToMany);
        assert_eq!(
            rel.sql.as_deref(),
            Some(
                r#"{from}.id = {to}."buyer id" AND {from}.label = 'é ${other.label}' /* {other.x} */"#
            )
        );
    }

    #[test]
    fn test_parse_cube_yaml() {
        let yaml = r#"
cubes:
  - name: orders
    sql_table: orders

    dimensions:
      - name: status
        sql: "${CUBE}.status"
        type: string
      - name: created_at
        sql: "${CUBE}.created_at"
        type: time

    measures:
      - name: count
        type: count
      - name: revenue
        sql: "${CUBE}.amount"
        type: sum

    segments:
      - name: completed
        sql: "${CUBE}.status = 'completed'"
"#;

        let config: CubeConfig = serde_yaml::from_str(yaml).unwrap();
        assert_eq!(config.cubes.len(), 1);

        let models = config.into_models();
        let orders = &models[0];
        assert_eq!(orders.name, "orders");
        assert_eq!(orders.dimensions.len(), 2);
        assert_eq!(orders.metrics.len(), 2);
        assert_eq!(orders.segments.len(), 1);

        // Check ${CUBE} was stripped from dimension SQL
        assert_eq!(orders.dimensions[0].sql, Some("status".to_string()));

        // Check ${CUBE} was converted to {model} in segment
        assert_eq!(orders.segments[0].sql, "{model}.status = 'completed'");
    }

    #[test]
    fn test_strip_cube_placeholder() {
        let strip_cube_placeholder = |sql: &str| rewrite_cube_qualifier(sql, "orders", None);
        assert_eq!(strip_cube_placeholder("${CUBE}.status"), "status");
        assert_eq!(
            strip_cube_placeholder("${CUBE}.amount > 100"),
            "amount > 100"
        );
        let sql = r#"concat('é {CUBE}.x', {CUBE}.x, '${CUBE}.y', ${CUBE}.y, "{CUBE}.z") /* {CUBE}.comment */"#;
        assert_eq!(
            strip_cube_placeholder(sql),
            r#"concat('é {CUBE}.x', x, '${CUBE}.y', y, "{CUBE}.z") /* {CUBE}.comment */"#
        );
        assert_eq!(
            rewrite_cube_qualifier("{orders}.x = '${CUBE}.y'", "orders", Some("{model}")),
            "{model}.x = '${CUBE}.y'"
        );
    }

    #[test]
    fn test_cube_adapter_parse_document() {
        let yaml = r#"
cubes:
  - name: orders
    sql_table: orders
    measures:
      - name: revenue
        sql: "${CUBE}.amount"
        type: sum
"#;
        let parsed = CubeAdapter::new().parse_document(yaml).unwrap();
        assert_eq!(parsed.models.len(), 1);
        assert_eq!(parsed.models[0].name, "orders");
        assert!(parsed.models[0].primary_keys().is_empty());
        assert!(parsed.graph_metrics.is_empty());
        assert!(parsed.explicit_relationships);
    }

    #[test]
    fn test_cube_simple_many_to_one_join() {
        let yaml = r#"
cubes:
  - name: orders
    sql_table: orders
    joins:
      - name: customers
        sql: "${CUBE}.customer_id = ${customers.id}"
        relationship: many_to_one
  - name: customers
    sql_table: customers
"#;
        let config: CubeConfig = serde_yaml::from_str(yaml).unwrap();
        let models = config.into_models();
        let orders = models.iter().find(|m| m.name == "orders").unwrap();
        assert_eq!(orders.relationships.len(), 1);
        let rel = &orders.relationships[0];
        assert_eq!(rel.name, "customers");
        assert_eq!(rel.r#type, RelationshipType::ManyToOne);
        assert_eq!(rel.foreign_key.as_deref(), Some("customer_id"));
        assert_eq!(rel.primary_key.as_deref(), Some("id"));
        assert!(rel.sql.is_none());
    }

    #[test]
    fn test_cube_simple_one_to_many_join() {
        let yaml = r#"
cubes:
  - name: orders
    sql_table: orders
    joins:
      - name: line_items
        sql: "${CUBE}.id = ${line_items.order_id}"
        relationship: one_to_many
  - name: line_items
    sql_table: line_items
"#;
        let config: CubeConfig = serde_yaml::from_str(yaml).unwrap();
        let models = config.into_models();
        let orders = models.iter().find(|m| m.name == "orders").unwrap();
        let rel = &orders.relationships[0];
        assert_eq!(rel.r#type, RelationshipType::OneToMany);
        // FK lives on the related model, local key on this one.
        assert_eq!(rel.foreign_key.as_deref(), Some("order_id"));
        assert_eq!(rel.primary_key.as_deref(), Some("id"));
        assert!(rel.sql.is_none());
    }

    #[test]
    fn test_cube_composite_join_preserves_condition() {
        let yaml = r#"
cubes:
  - name: line_items
    sql_table: line_items
    joins:
      - name: orders
        sql: "${CUBE}.order_id = ${orders.id} AND ${CUBE}.tenant_id = ${orders.tenant_id}"
        relationship: many_to_one
  - name: orders
    sql_table: orders
"#;
        let config: CubeConfig = serde_yaml::from_str(yaml).unwrap();
        let models = config.into_models();
        let line_items = models.iter().find(|m| m.name == "line_items").unwrap();
        let rel = &line_items.relationships[0];
        assert_eq!(rel.r#type, RelationshipType::ManyToOne);
        assert_eq!(
            rel.sql.as_deref(),
            Some("{from}.order_id = {to}.id AND {from}.tenant_id = {to}.tenant_id")
        );
    }

    #[test]
    fn test_cube_one_to_one_single_brace_uses_condition() {
        // Diamond-style single-brace references with the local cube named explicitly.
        let yaml = r#"
cubes:
  - name: a
    sql_table: a
    joins:
      - name: b
        sql: "{a.id} = {b.id}"
        relationship: one_to_one
  - name: b
    sql_table: b
"#;
        let config: CubeConfig = serde_yaml::from_str(yaml).unwrap();
        let models = config.into_models();
        let a = models.iter().find(|m| m.name == "a").unwrap();
        let rel = &a.relationships[0];
        assert_eq!(rel.r#type, RelationshipType::OneToOne);
        // one_to_one is preserved as an explicit condition (engines diverge on FK/PK).
        assert_eq!(rel.sql.as_deref(), Some("{from}.id = {to}.id"));
    }

    #[test]
    fn test_cube_unparseable_join_is_rejected() {
        let yaml = r#"
cubes:
  - name: x
    sql_table: x
    joins:
      - name: y
        sql: "${z.a} = ${w.b}"
        relationship: many_to_one
  - name: y
    sql_table: y
"#;
        let config: CubeConfig = serde_yaml::from_str(yaml).unwrap();
        assert!(config.into_models().is_empty());
        let err = CubeAdapter.parse_models(yaml).unwrap_err().to_string();
        assert!(err.contains("Unsupported Cube join"), "{err}");
    }
}
