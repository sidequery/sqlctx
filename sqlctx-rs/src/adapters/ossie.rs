//! Forward Apache Ossie importer.
//!
//! This is intentionally separate from [`super::osi`], whose permissive legacy
//! behavior is retained for compatibility. The forward adapter is strict,
//! scope-preserving, target-aware, and fail-closed.

use std::cell::Cell;
use std::collections::{BTreeMap, BTreeSet, HashMap};

use polyglot_sql::{DialectType, Expression};
use serde::de::{self, MapAccess, SeqAccess, Visitor};
use serde::{Deserialize, Deserializer, Serialize};
use serde_json::{Map, Value};

use crate::core::{
    Dimension, DimensionType, Metric, MetricType, Model, Relationship, RelationshipType, Segment,
    SemanticGraph,
};
use crate::error::{Result, SqlctxError};

const VALIDATION_MODE: &str = "closed_structural_subset";
pub(super) const CURRENT_SCHEMA_REVISION: &str = "b6c702ed1c07e91382a69e870c875cbd19570828";
pub const LATEST_SCHEMA_REVISION: &str = "172a3e566f2fc9c0a733ebbb470e97c33d2bd8b1";
pub const DRAFT_SCHEMA_REVISION: &str = "d27a6beab519c8d3bf08ad5fc901c293205134eb";
pub const CONVERTER_SCHEMA_REVISION: &str = "aaa49bc0b9aeef121d537ec2d83dcc623db1a49b";
fn is_draft(revision: Option<&str>) -> bool {
    matches!(
        revision,
        Some(DRAFT_SCHEMA_REVISION | CONVERTER_SCHEMA_REVISION)
    )
}
pub(crate) fn supports_dataset_metrics(revision: Option<&str>) -> bool {
    revision == Some(LATEST_SCHEMA_REVISION) || is_draft(revision)
}
pub(crate) fn is_converter_scope(graph: &SemanticGraph) -> bool {
    graph.models().next().is_some()
        && graph.models().all(|model| {
            model
                .metadata
                .as_ref()
                .and_then(|metadata| metadata["ossie_schema_revision"].as_str())
                == Some(CONVERTER_SCHEMA_REVISION)
        })
}
/// Dataset measures are stored as qualified graph declarations in host catalogs.
pub(crate) fn dataset_metric_field(metric: &Metric) -> Option<(&str, &str)> {
    let owner = metric
        .metadata
        .as_ref()?
        .get("ossie_dataset_owner")?
        .as_str()?;
    let field = metric.name.strip_prefix(owner)?.strip_prefix('.')?;
    Some((owner, field))
}

const LATEST_SCHEMA_VERSION: &str = "0.2.0.dev0-latest";
const CURRENT_SCHEMA_VERSION: &str = "0.2.0.dev0-current";
const MAX_SOURCE_BYTES: usize = 16 * 1024 * 1024;
const MAX_PARSE_DEPTH: usize = 256;
const MAX_PARSE_NODES: usize = 100_000;
thread_local! {
    static PARSE_BUDGET: Cell<(usize, usize)> = const { Cell::new((0, 0)) };
}

struct ParseDepth;
impl Drop for ParseDepth {
    fn drop(&mut self) {
        PARSE_BUDGET.with(|budget| {
            let (nodes, depth) = budget.get();
            budget.set((nodes, depth.saturating_sub(1)));
        });
    }
}
const TEMPORAL_TYPES: &[&str] = &["Date", "Time", "DateTime", "DateTimeTz"];
const NUMERIC_TYPES: &[&str] = &["Integer", "Decimal", "Float"];
const DATA_TYPES: &[&str] = &[
    "String",
    "Integer",
    "Decimal",
    "Float",
    "Boolean",
    "Date",
    "Time",
    "DateTime",
    "DateTimeTz",
    "Opaque",
];
const DIALECTS_0_1_1: &[&str] = &[
    "ANSI_SQL",
    "SNOWFLAKE",
    "MDX",
    "TABLEAU",
    "DATABRICKS",
    "MAQL",
];
const DIALECTS_0_2_0: &[&str] = &[
    "ANSI_SQL",
    "SNOWFLAKE",
    "MDX",
    "TABLEAU",
    "DATABRICKS",
    "MAQL",
    "BIGQUERY",
    "SIGMA",
    "THOUGHTSPOT",
];
const DIALECTS_CURRENT: &[&str] = &[
    "ANSI_SQL",
    "SNOWFLAKE",
    "MDX",
    "TABLEAU",
    "DATABRICKS",
    "MAQL",
    "BIGQUERY",
    "SIGMA",
    "THOUGHTSPOT",
    "DAX",
    "OSSIE_SQL_2026",
];

/// Deserialize objects before converting to `Value`, which otherwise silently
/// overwrites duplicate JSON keys. The same contract applies to YAML mappings.
struct UniqueValue(Value);

impl<'de> Deserialize<'de> for UniqueValue {
    fn deserialize<D: Deserializer<'de>>(deserializer: D) -> std::result::Result<Self, D::Error> {
        let permitted = PARSE_BUDGET.with(|budget| {
            let (nodes, depth) = budget.get();
            budget.set((nodes + 1, depth + 1));
            nodes < MAX_PARSE_NODES && depth < MAX_PARSE_DEPTH
        });
        let _depth = ParseDepth;
        if !permitted {
            return Err(de::Error::custom("Ossie parser resource limit exceeded"));
        }
        struct UniqueVisitor;
        impl<'de> Visitor<'de> for UniqueVisitor {
            type Value = UniqueValue;
            fn expecting(&self, formatter: &mut std::fmt::Formatter) -> std::fmt::Result {
                formatter.write_str("a JSON-compatible value without duplicate keys")
            }
            fn visit_bool<E: de::Error>(self, value: bool) -> std::result::Result<Self::Value, E> {
                Ok(UniqueValue(Value::Bool(value)))
            }
            fn visit_i64<E: de::Error>(self, value: i64) -> std::result::Result<Self::Value, E> {
                Ok(UniqueValue(value.into()))
            }
            fn visit_u64<E: de::Error>(self, value: u64) -> std::result::Result<Self::Value, E> {
                Ok(UniqueValue(value.into()))
            }
            fn visit_f64<E: de::Error>(self, value: f64) -> std::result::Result<Self::Value, E> {
                serde_json::Number::from_f64(value)
                    .map(|value| UniqueValue(Value::Number(value)))
                    .ok_or_else(|| E::custom("non-finite numbers are not JSON values"))
            }
            fn visit_str<E: de::Error>(self, value: &str) -> std::result::Result<Self::Value, E> {
                Ok(UniqueValue(value.into()))
            }
            fn visit_string<E: de::Error>(
                self,
                value: String,
            ) -> std::result::Result<Self::Value, E> {
                Ok(UniqueValue(value.into()))
            }
            fn visit_unit<E: de::Error>(self) -> std::result::Result<Self::Value, E> {
                Ok(UniqueValue(Value::Null))
            }
            fn visit_none<E: de::Error>(self) -> std::result::Result<Self::Value, E> {
                Ok(UniqueValue(Value::Null))
            }
            fn visit_seq<A: SeqAccess<'de>>(
                self,
                mut sequence: A,
            ) -> std::result::Result<Self::Value, A::Error> {
                let mut values = Vec::new();
                while let Some(value) = sequence.next_element::<UniqueValue>()? {
                    values.push(value.0);
                }
                Ok(UniqueValue(Value::Array(values)))
            }
            fn visit_map<A: MapAccess<'de>>(
                self,
                mut mapping: A,
            ) -> std::result::Result<Self::Value, A::Error> {
                let mut values = Map::new();
                while let Some(key) = mapping.next_key::<String>()? {
                    if values.contains_key(&key) {
                        return Err(de::Error::custom(format!("duplicate key {key:?}")));
                    }
                    values.insert(key, mapping.next_value::<UniqueValue>()?.0);
                }
                Ok(UniqueValue(Value::Object(values)))
            }
        }
        deserializer.deserialize_any(UniqueVisitor)
    }
}

fn expand_yaml_merges(value: &mut Value) -> std::result::Result<(), String> {
    match value {
        Value::Array(values) => {
            for value in values {
                expand_yaml_merges(value)?;
            }
        }
        Value::Object(object) => {
            for value in object.values_mut() {
                expand_yaml_merges(value)?;
            }
            if let Some(merge) = object.remove("<<") {
                let mappings = match merge {
                    Value::Object(mapping) => vec![mapping],
                    Value::Array(values) => values
                        .into_iter()
                        .map(|value| match value {
                            Value::Object(mapping) => Ok(mapping),
                            _ => Err("YAML merge sequences must contain mappings".to_string()),
                        })
                        .collect::<std::result::Result<Vec<_>, _>>()?,
                    _ => {
                        return Err("YAML merge value must be a mapping or sequence of mappings"
                            .to_string())
                    }
                };
                // Explicit keys override merged defaults. In merge sequences,
                // earlier mappings take precedence over subsequent mappings.
                for mapping in mappings {
                    for (key, value) in mapping {
                        object.entry(key).or_insert(value);
                    }
                }
            }
        }
        _ => {}
    }
    Ok(())
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
enum DocumentKind {
    Logical,
    Ontology,
}

impl DocumentKind {
    fn label(self) -> &'static str {
        match self {
            Self::Logical => "logical",
            Self::Ontology => "ontology",
        }
    }
}

/// Source serialization is independent from the Ossie schema version.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum OssieSerialization {
    Json,
    Yaml,
}

impl OssieSerialization {
    pub fn parse(value: &str) -> std::result::Result<Self, String> {
        match value.trim().to_ascii_lowercase().as_str() {
            "json" => Ok(Self::Json),
            "yaml" | "yml" => Ok(Self::Yaml),
            other => Err(format!("unsupported Ossie serialization {other:?}")),
        }
    }
}

/// Consumer-specific compatibility contract.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum OssieConsumerProfile {
    OssieCore,
    Dbt112,
}

impl OssieConsumerProfile {
    pub fn parse(value: &str) -> std::result::Result<Self, String> {
        match value.trim().to_ascii_lowercase().as_str() {
            "ossie-core" => Ok(Self::OssieCore),
            "dbt-1.12" => Ok(Self::Dbt112),
            other => Err(format!("unsupported Ossie consumer profile {other:?}")),
        }
    }

    fn label(self) -> &'static str {
        match self {
            Self::OssieCore => "ossie-core",
            Self::Dbt112 => "dbt-1.12",
        }
    }
}

/// Executable SQL target. Non-SQL Ossie variants are preserved but never selected.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum OssieTarget {
    AnsiSql,
    DuckDb,
    Postgres,
    Snowflake,
    Databricks,
    BigQuery,
    ClickHouse,
    Spark,
}

impl OssieTarget {
    pub fn parse(value: &str) -> std::result::Result<Self, String> {
        match value.trim().to_ascii_uppercase().replace('-', "_").as_str() {
            "ANSI" | "ANSI_SQL" => Ok(Self::AnsiSql),
            "DUCKDB" => Ok(Self::DuckDb),
            "POSTGRES" | "POSTGRESQL" => Ok(Self::Postgres),
            "SNOWFLAKE" => Ok(Self::Snowflake),
            "DATABRICKS" => Ok(Self::Databricks),
            "BIGQUERY" | "BIG_QUERY" => Ok(Self::BigQuery),
            "CLICKHOUSE" => Ok(Self::ClickHouse),
            "SPARK" => Ok(Self::Spark),
            other => Err(format!(
                "unsupported executable Ossie target {other:?}; supported: ANSI_SQL, DUCKDB, POSTGRES, SNOWFLAKE, DATABRICKS, BIGQUERY, CLICKHOUSE, SPARK"
            )),
        }
    }

    pub fn label(self) -> &'static str {
        match self {
            Self::AnsiSql => "ANSI_SQL",
            Self::DuckDb => "DUCKDB",
            Self::Postgres => "POSTGRES",
            Self::Snowflake => "SNOWFLAKE",
            Self::Databricks => "DATABRICKS",
            Self::BigQuery => "BIGQUERY",
            Self::ClickHouse => "CLICKHOUSE",
            Self::Spark => "SPARK",
        }
    }

    fn parser_dialect(self) -> DialectType {
        match self {
            Self::AnsiSql | Self::DuckDb => DialectType::DuckDB,
            Self::Postgres => DialectType::PostgreSQL,
            Self::Snowflake => DialectType::Snowflake,
            Self::Databricks => DialectType::Databricks,
            Self::BigQuery => DialectType::BigQuery,
            Self::ClickHouse => DialectType::ClickHouse,
            Self::Spark => DialectType::Spark,
        }
    }
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize)]
pub struct OssieProfile {
    pub identifier: String,
    pub schema_version: String,
    pub consumer_profile: String,
    pub validation_schema_version: String,
    pub compatibility_alias_for: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub schema_revision: Option<String>,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize)]
pub struct OssieDiagnostic {
    pub code: String,
    pub severity: &'static str,
    pub message: String,
    pub instance_path: String,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub scope: Option<String>,
}

#[derive(Debug, Clone, Serialize)]
pub struct OssieStatus {
    pub valid: bool,
    pub executable: bool,
    pub validation_mode: &'static str,
    pub profile: Option<OssieProfile>,
    pub document_kind: Option<String>,
    pub scopes: Vec<String>,
    pub diagnostics: Vec<OssieDiagnostic>,
}

#[derive(Debug, Clone, Serialize)]
pub struct OssieCompiledScope {
    pub scope_id: String,
    pub semantic_model_index: usize,
    pub target_dialect: String,
    pub models: Vec<Model>,
    pub metrics: Vec<Metric>,
}

impl OssieCompiledScope {
    /// Build one graph without inferring dataset ownership from metric SQL.
    /// Ossie metrics belong to the semantic-model namespace, and may reference
    /// metrics declared later in the source document.
    pub fn into_graph(self) -> Result<SemanticGraph> {
        crate::semantic_input::with_semantic_stack(|| {
            let target =
                OssieTarget::parse(&self.target_dialect).map_err(SqlctxError::Validation)?;
            let mut graph = SemanticGraph::new();
            for model in self.models {
                graph.add_model(model)?;
            }
            let mut owners = HashMap::new();
            for metric in self.metrics {
                if let Some(owner) = metric
                    .metadata
                    .as_ref()
                    .and_then(|metadata| metadata.get("ossie_dataset_owner"))
                    .and_then(Value::as_str)
                {
                    owners.insert(metric.name.clone(), owner.to_string());
                }
                graph.add_metric_unvalidated(metric)?;
            }
            graph.set_metric_scopes(owners)?;
            validate_scope_dependencies(&graph, target)?;
            Ok(graph)
        })
    }
}

fn validate_scope_dependencies(graph: &SemanticGraph, target: OssieTarget) -> Result<()> {
    fn collect(value: &Value, graph: &SemanticGraph, dependencies: &mut Vec<String>) -> Result<()> {
        // Polyglot also stores an integer "column" in source spans.
        if let Some(column) = value.get("column").filter(|node| node.is_object()) {
            let field = column["name"]["name"].as_str().unwrap_or("");
            if let Some(model) = column["table"]["name"].as_str() {
                if graph.get_model(model).is_none() {
                    return Err(SqlctxError::Validation(format!(
                        "Unknown dataset '{model}'"
                    )));
                }
                // Logical fields and undeclared physical inputs were qualified
                // by the importer; neither is a metric dependency.
            } else if graph.get_metric(field).is_some() {
                dependencies.push(field.to_string());
            } else {
                return Err(SqlctxError::Validation(format!(
                    "Unresolved metric or ambiguous field '{field}'"
                )));
            }
            return Ok(());
        }
        match value {
            Value::Object(fields) => {
                for child in fields.values() {
                    collect(child, graph, dependencies)?;
                }
            }
            Value::Array(children) => {
                for child in children {
                    collect(child, graph, dependencies)?;
                }
            }
            _ => {}
        }
        Ok(())
    }
    fn visit(
        name: &str,
        edges: &HashMap<String, Vec<String>>,
        active: &mut BTreeSet<String>,
        complete: &mut BTreeSet<String>,
    ) -> Result<()> {
        if complete.contains(name) {
            return Ok(());
        }
        if !active.insert(name.to_string()) {
            return Err(SqlctxError::CircularDependency(name.to_string()));
        }
        for child in &edges[name] {
            visit(child, edges, active, complete)?;
        }
        active.remove(name);
        complete.insert(name.to_string());
        Ok(())
    }
    let mut edges = HashMap::new();
    for metric in graph.metrics() {
        let expression = parse_scalar_sql(metric.sql.as_deref().unwrap_or(""), target)
            .map_err(SqlctxError::SqlParse)?;
        let ast = serde_json::to_value(expression)
            .map_err(|error| SqlctxError::Validation(error.to_string()))?;
        let mut dependencies = Vec::new();
        collect(&ast, graph, &mut dependencies)?;
        edges.insert(metric.name.clone(), dependencies);
    }
    let mut active = BTreeSet::new();
    let mut complete = BTreeSet::new();
    for name in edges.keys() {
        visit(name, &edges, &mut active, &mut complete)?;
    }
    Ok(())
}

#[derive(Debug, Clone, Serialize)]
pub struct OssieCatalog {
    pub profile: OssieProfile,
    pub validation_mode: &'static str,
    pub scopes: Vec<OssieCompiledScope>,
    pub diagnostics: Vec<OssieDiagnostic>,
}

#[derive(Debug, Clone)]
struct InspectedDocument {
    root: Option<Value>,
    profile: Option<OssieProfile>,
    kind: Option<DocumentKind>,
    scope_ids: Vec<String>,
    diagnostics: Vec<OssieDiagnostic>,
    flat_root: bool,
}

impl InspectedDocument {
    fn status(&self) -> OssieStatus {
        let valid = self.diagnostics.iter().all(|d| d.severity != "error");
        OssieStatus {
            valid,
            executable: valid && self.kind == Some(DocumentKind::Logical),
            validation_mode: if self.kind == Some(DocumentKind::Logical) {
                "pinned_json_schema"
            } else {
                VALIDATION_MODE
            },
            profile: self.profile.clone(),
            document_kind: self.kind.map(|kind| kind.label().to_string()),
            scopes: self.scope_ids.clone(),
            diagnostics: self.diagnostics.clone(),
        }
    }
}

/// Strict forward adapter. It never dispatches through the legacy OSI adapter.
#[derive(Debug, Clone, Copy, Default)]
pub struct OssieForwardAdapter;

impl OssieForwardAdapter {
    pub fn inspect(
        &self,
        content: &str,
        serialization: OssieSerialization,
        consumer: OssieConsumerProfile,
    ) -> OssieStatus {
        self.inspect_with_revision(content, serialization, consumer, None)
    }

    pub fn inspect_with_revision(
        &self,
        content: &str,
        serialization: OssieSerialization,
        consumer: OssieConsumerProfile,
        schema_revision: Option<&str>,
    ) -> OssieStatus {
        crate::semantic_input::with_semantic_stack(|| {
            Ok(self
                .inspect_document(content, serialization, consumer, schema_revision)
                .status())
        })
        .unwrap_or_else(|error| OssieStatus {
            valid: false,
            executable: false,
            validation_mode: VALIDATION_MODE,
            profile: None,
            document_kind: None,
            scopes: Vec::new(),
            diagnostics: vec![diagnostic(
                "ossie.parse.resource_limit",
                error.to_string(),
                "",
                None,
            )],
        })
    }

    pub fn parse_catalog(
        &self,
        content: &str,
        serialization: OssieSerialization,
        consumer: OssieConsumerProfile,
        target: OssieTarget,
    ) -> Result<OssieCatalog> {
        self.parse_catalog_with_revision(content, serialization, consumer, target, None)
    }

    pub fn parse_catalog_with_revision(
        &self,
        content: &str,
        serialization: OssieSerialization,
        consumer: OssieConsumerProfile,
        target: OssieTarget,
        schema_revision: Option<&str>,
    ) -> Result<OssieCatalog> {
        crate::semantic_input::with_semantic_stack(|| {
            self.parse_catalog_inner(content, serialization, consumer, target, schema_revision)
        })
    }

    fn parse_catalog_inner(
        &self,
        content: &str,
        serialization: OssieSerialization,
        consumer: OssieConsumerProfile,
        target: OssieTarget,
        schema_revision: Option<&str>,
    ) -> Result<OssieCatalog> {
        let mut inspected =
            self.inspect_document(content, serialization, consumer, schema_revision);
        if inspected.diagnostics.iter().any(|d| d.severity == "error") {
            return Err(status_error(&inspected.status()));
        }
        if inspected.kind != Some(DocumentKind::Logical) {
            inspected.diagnostics.push(diagnostic(
                "ossie.handoff.document_not_executable",
                "The validated document is not a logical semantic-model document.",
                "",
                None,
            ));
            return Err(status_error(&inspected.status()));
        }

        let root = inspected
            .root
            .as_ref()
            .and_then(Value::as_object)
            .ok_or_else(|| {
                SqlctxError::Validation("validated Ossie root disappeared".to_string())
            })?;
        let semantic_models = root
            .get("semantic_model")
            .and_then(Value::as_array)
            .ok_or_else(|| {
                SqlctxError::Validation("validated Ossie scopes disappeared".to_string())
            })?;

        let profile = inspected.profile.clone().expect("valid logical profile");
        let mut diagnostics = inspected.diagnostics;
        let mut scopes = Vec::new();
        for (index, value) in semantic_models.iter().enumerate() {
            let scope_id = inspected.scope_ids[index].clone();
            let scope_pointer = if inspected.flat_root {
                String::new()
            } else {
                format!("/semantic_model/{index}")
            };
            if let Some(scope) = compile_scope(
                value,
                index,
                &scope_pointer,
                &scope_id,
                target,
                profile.schema_revision.as_deref(),
                &mut diagnostics,
            ) {
                scopes.push(scope);
            }
        }
        sort_diagnostics(&mut diagnostics);
        if diagnostics.iter().any(|d| d.severity == "error") {
            let status = OssieStatus {
                valid: false,
                executable: false,
                validation_mode: "pinned_json_schema",
                profile: Some(profile),
                document_kind: Some("logical".to_string()),
                scopes: inspected.scope_ids,
                diagnostics,
            };
            return Err(status_error(&status));
        }

        Ok(OssieCatalog {
            profile,
            validation_mode: "pinned_json_schema",
            scopes,
            diagnostics,
        })
    }

    pub fn select_scope(
        &self,
        content: &str,
        serialization: OssieSerialization,
        consumer: OssieConsumerProfile,
        target: OssieTarget,
        scope_id: Option<&str>,
    ) -> Result<OssieCompiledScope> {
        self.select_scope_with_revision(content, serialization, consumer, target, scope_id, None)
    }

    pub fn select_scope_with_revision(
        &self,
        content: &str,
        serialization: OssieSerialization,
        consumer: OssieConsumerProfile,
        target: OssieTarget,
        scope_id: Option<&str>,
        schema_revision: Option<&str>,
    ) -> Result<OssieCompiledScope> {
        let catalog = self.parse_catalog_with_revision(
            content,
            serialization,
            consumer,
            target,
            schema_revision,
        )?;
        match scope_id {
            Some(requested) => {
                let available = catalog
                    .scopes
                    .iter()
                    .map(|scope| scope.scope_id.as_str())
                    .collect::<Vec<_>>()
                    .join(", ");
                catalog
                    .scopes
                    .into_iter()
                    .find(|scope| scope.scope_id == requested)
                    .ok_or_else(|| {
                        SqlctxError::Validation(format!(
                            "Ossie scope {requested:?} not found; available: {available}"
                        ))
                    })
            }
            None if catalog.scopes.len() == 1 => Ok(catalog.scopes.into_iter().next().unwrap()),
            None if catalog.scopes.is_empty() => Err(SqlctxError::Validation(
                "Ossie document contains no executable scopes".to_string(),
            )),
            None => Err(SqlctxError::Validation(format!(
                "Ossie scope selection is ambiguous; select one explicitly: {}",
                catalog
                    .scopes
                    .iter()
                    .map(|scope| scope.scope_id.as_str())
                    .collect::<Vec<_>>()
                    .join(", ")
            ))),
        }
    }

    fn inspect_document(
        &self,
        content: &str,
        serialization: OssieSerialization,
        consumer: OssieConsumerProfile,
        schema_revision: Option<&str>,
    ) -> InspectedDocument {
        let schema_revision = schema_revision.map(|revision| match revision {
            "aaa49bc" => CONVERTER_SCHEMA_REVISION,
            "d27a6be" => DRAFT_SCHEMA_REVISION,
            "172a3e5" => LATEST_SCHEMA_REVISION,
            "b6c702e" => CURRENT_SCHEMA_REVISION,
            "831f48e" => "831f48e582731cf1ee2e65380ca5abf8157869c7",
            revision => revision,
        });
        PARSE_BUDGET.with(|budget| budget.set((0, 0)));
        let parsed = if content.len() > MAX_SOURCE_BYTES {
            Err("Ossie parser resource limit exceeded: source is larger than 16 MiB".to_string())
        } else {
            match serialization {
                OssieSerialization::Json => serde_json::from_str::<UniqueValue>(content)
                    .map(|value| value.0)
                    .map_err(|error| error.to_string()),
                OssieSerialization::Yaml => serde_yaml::from_str::<UniqueValue>(content)
                    .map_err(|error| error.to_string())
                    .and_then(|mut value| {
                        expand_yaml_merges(&mut value.0)?;
                        Ok(value.0)
                    }),
            }
        };
        let root: Value = match parsed {
            Ok(value) => value,
            Err(error) => {
                return InspectedDocument {
                    root: None,
                    profile: None,
                    kind: None,
                    scope_ids: Vec::new(),
                    flat_root: false,
                    diagnostics: vec![diagnostic(
                        if error.contains("resource limit") || error.contains("recursion limit") {
                            "ossie.parse.resource_limit"
                        } else if error.contains("duplicate key") {
                            "ossie.parse.duplicate_key"
                        } else {
                            "ossie.parse.invalid_syntax"
                        },
                        format!("Invalid Ossie input: {error}"),
                        "",
                        None,
                    )],
                };
            }
        };

        let Some(object) = root.as_object() else {
            return InspectedDocument {
                root: Some(root),
                profile: None,
                kind: None,
                scope_ids: Vec::new(),
                flat_root: false,
                diagnostics: vec![diagnostic(
                    "ossie.schema.type",
                    "The Ossie document root must be an object.",
                    "",
                    None,
                )],
            };
        };

        let kind = classify_document(object);
        let flat_root =
            kind == Some(DocumentKind::Logical) && !object.contains_key("semantic_model");
        let mut diagnostics = Vec::new();
        let mut profile = resolve_profile(object.get("version"), consumer, &mut diagnostics);
        if profile
            .as_ref()
            .is_some_and(|profile| profile.schema_version == "0.3.0.dev0")
            && !flat_root
        {
            diagnostics.push(diagnostic(
                "ossie.schema.profile_unsupported",
                "The pinned 0.3.0.dev0 profile requires a flat logical document.",
                "",
                None,
            ));
        }
        if kind == Some(DocumentKind::Ontology) && current_ontology_shape(object) {
            if let Some(profile) = profile.as_mut() {
                profile.schema_revision = Some(CURRENT_SCHEMA_REVISION.to_string());
            }
        }
        if flat_root {
            if let Some(profile) = profile.as_mut() {
                if !matches!(profile.schema_version.as_str(), "0.2.0.dev0" | "0.3.0.dev0") {
                    diagnostics.push(diagnostic(
                        "ossie.schema.profile_unsupported",
                        "Flat logical documents require version 0.2.0.dev0 or 0.3.0.dev0.",
                        "/version",
                        None,
                    ));
                }
                profile.schema_revision = Some(
                    if profile.schema_version == "0.3.0.dev0" {
                        if converter_logical_shape(object) {
                            CONVERTER_SCHEMA_REVISION
                        } else {
                            DRAFT_SCHEMA_REVISION
                        }
                    } else {
                        CURRENT_SCHEMA_REVISION
                    }
                    .to_string(),
                );
            }
        }
        if let Some(profile) = profile.as_mut() {
            if flat_root
                && profile.schema_version == "0.2.0.dev0"
                && latest_logical_shape(object)
                && schema_revision.is_none()
            {
                profile.schema_revision = Some(LATEST_SCHEMA_REVISION.to_string());
            }
            if let Some(revision) = schema_revision {
                if profile.schema_version == "0.3.0.dev0" && flat_root && is_draft(Some(revision)) {
                    profile.schema_revision = Some(revision.to_string());
                } else if profile.schema_version != "0.2.0.dev0"
                    || !matches!(
                        revision,
                        CURRENT_SCHEMA_REVISION
                            | LATEST_SCHEMA_REVISION
                            | "831f48e582731cf1ee2e65380ca5abf8157869c7"
                    )
                    || (flat_root && revision == "831f48e582731cf1ee2e65380ca5abf8157869c7")
                    || (!flat_root
                        && kind == Some(DocumentKind::Logical)
                        && revision != "831f48e582731cf1ee2e65380ca5abf8157869c7")
                {
                    diagnostics.push(diagnostic(
                        "ossie.schema.profile_unsupported",
                        "Unsupported schema revision for this document shape.",
                        "",
                        None,
                    ));
                } else {
                    profile.schema_revision = Some(revision.to_string());
                }
            }
            if let Some(revision) = profile.schema_revision.as_deref() {
                profile.identifier = format!(
                    "{}:{}@{revision}",
                    profile.consumer_profile, profile.schema_version
                );
            }
        }
        if kind == Some(DocumentKind::Logical) {
            if let Some(profile) = &profile {
                super::ossie_schema::validate(&root, profile, &mut diagnostics);
            }
        }
        // Keep the internal scope traversal shared. Source pointers are mapped
        // back to the flat document before returning diagnostics.
        let root = if flat_root {
            let mut scope = object.clone();
            scope.remove("version");
            serde_json::json!({"version": object.get("version"), "semantic_model": [scope]})
        } else {
            root
        };
        let object = root.as_object().expect("checked object root");
        let mut scope_ids = Vec::new();

        match kind {
            Some(DocumentKind::Logical) => {
                validate_logical_root(object, profile.as_ref(), &mut diagnostics);
                scope_ids = logical_scope_ids(object);
                let modern = profile.as_ref().is_some_and(|profile| {
                    supports_dataset_metrics(profile.schema_revision.as_deref())
                });
                let revision = profile.as_ref().and_then(|profile| profile.schema_revision.as_deref());
                let draft = is_draft(revision);
                if modern {
                    if !draft {
                        validate_latest_reserved_names(&root, "", &mut diagnostics);
                    }
                    validate_latest_variants(&root, draft, &mut diagnostics);
                }
                validate_semantics(object, &scope_ids, revision, &mut diagnostics);
            }
            Some(DocumentKind::Ontology) => validate_ontology_root(object, &mut diagnostics),
            None => diagnostics.push(diagnostic(
                "ossie.schema.document_family",
                "Document must contain exactly one of semantic_model or ontology/ontology_mappings.",
                "",
                None,
            )),
        }
        if flat_root {
            for diagnostic in &mut diagnostics {
                if let Some(pointer) = diagnostic.instance_path.strip_prefix("/semantic_model/0") {
                    diagnostic.instance_path = pointer.to_string();
                }
            }
        }
        sort_diagnostics(&mut diagnostics);

        InspectedDocument {
            root: Some(root),
            profile,
            kind,
            scope_ids,
            diagnostics,
            flat_root,
        }
    }
}

fn classify_document(root: &Map<String, Value>) -> Option<DocumentKind> {
    let logical = root.contains_key("semantic_model") || root.contains_key("datasets");
    let ontology = root.contains_key("ontology") || root.contains_key("ontology_mappings");
    match (logical, ontology) {
        (true, false) => Some(DocumentKind::Logical),
        (false, true) => Some(DocumentKind::Ontology),
        _ => None,
    }
}

fn validate_latest_reserved_names(
    value: &Value,
    pointer: &str,
    diagnostics: &mut Vec<OssieDiagnostic>,
) {
    fn calls_agg(value: &Value) -> bool {
        for kind in ["function", "aggregate_function"] {
            if value
                .get(kind)
                .and_then(|function| function.get("name"))
                .and_then(Value::as_str)
                .is_some_and(|name| name.eq_ignore_ascii_case("AGG"))
            {
                return true;
            }
        }
        match value {
            Value::Object(fields) => fields.values().any(calls_agg),
            Value::Array(values) => values.iter().any(calls_agg),
            _ => false,
        }
    }
    fn check_declaration(value: &Value, pointer: &str, diagnostics: &mut Vec<OssieDiagnostic>) {
        let Some(expression) = value.get("expression").and_then(Value::as_object) else {
            return;
        };
        let portable = expression.get("sql").and_then(Value::as_str).or_else(|| {
            expression
                .get("dialects")
                .and_then(Value::as_array)
                .into_iter()
                .flatten()
                .find(|variant| {
                    variant.get("dialect").and_then(Value::as_str) == Some("OSSIE_SQL_2026")
                })
                .and_then(|variant| variant.get("expression"))
                .and_then(Value::as_str)
        });
        if let Some(sql) = portable {
            if super::ossie_sql::parse_portable_expression(sql)
                .ok()
                .and_then(|ast| serde_json::to_value(ast).ok())
                .as_ref()
                .is_some_and(calls_agg)
            {
                diagnostics.push(diagnostic("ossie.semantic.expression.reserved_function", "AGG is reserved for measure queries and cannot appear in latest OSSIE_SQL_2026 model declarations.", format!("{pointer}/expression"), None));
            }
        }
    }
    // Only model declarations define executable expressions. AI context and
    // extension payloads can contain arbitrary lookalike objects and are opaque.
    for (scope_index, scope) in value
        .get("semantic_model")
        .and_then(Value::as_array)
        .into_iter()
        .flatten()
        .enumerate()
    {
        let scope_pointer = format!("{pointer}/semantic_model/{scope_index}");
        for (index, metric) in scope
            .get("metrics")
            .and_then(Value::as_array)
            .into_iter()
            .flatten()
            .enumerate()
        {
            check_declaration(
                metric,
                &format!("{scope_pointer}/metrics/{index}"),
                diagnostics,
            );
        }
        for (dataset_index, dataset) in scope
            .get("datasets")
            .and_then(Value::as_array)
            .into_iter()
            .flatten()
            .enumerate()
        {
            for collection in ["fields", "metrics"] {
                for (index, definition) in dataset
                    .get(collection)
                    .and_then(Value::as_array)
                    .into_iter()
                    .flatten()
                    .enumerate()
                {
                    check_declaration(
                        definition,
                        &format!("{scope_pointer}/datasets/{dataset_index}/{collection}/{index}"),
                        diagnostics,
                    );
                }
            }
        }
    }
}

fn agg_function(value: &Value) -> Option<&Value> {
    let mut current = value;
    while let Some(inner) = current.get("paren").and_then(|paren| paren.get("this")) {
        current = inner;
    }
    ["function", "aggregate_function"]
        .into_iter()
        .find_map(|kind| {
            current.get(kind).filter(|function| {
                function["name"]
                    .as_str()
                    .is_some_and(|name| name.eq_ignore_ascii_case("AGG"))
            })
        })
}

pub(crate) fn contains_agg(value: &Value) -> bool {
    agg_function(value).is_some()
        || match value {
            Value::Object(fields) => fields.values().any(contains_agg),
            Value::Array(values) => values.iter().any(contains_agg),
            _ => false,
        }
}

fn agg_argument(function: &Value) -> std::result::Result<&Value, String> {
    let args = function["args"]
        .as_array()
        .ok_or("AGG requires one qualified measure reference.")?;
    if args.len() != 1
        || function
            .get("qualified_name")
            .and_then(Value::as_array)
            .is_some_and(|parts| !parts.is_empty())
        || function.get("filter").is_some_and(|value| !value.is_null())
        || function.get("distinct").and_then(Value::as_bool) == Some(true)
    {
        return Err(
            "AGG requires one qualified measure reference and cannot use FILTER or DISTINCT."
                .into(),
        );
    }
    let column = args[0]
        .get("column")
        .ok_or("AGG requires one qualified measure reference.")?;
    if column.get("table").is_none_or(Value::is_null)
        || ["db", "catalog"]
            .iter()
            .any(|key| column.get(*key).is_some_and(|value| !value.is_null()))
    {
        return Err("AGG requires one two-part qualified measure reference.".into());
    }
    Ok(&args[0])
}

/// Bind measure references in the source language before target SQL generation
/// can add quoting to keyword identifiers (for example, a metric named rows).
/// Private placeholders keep already-lowered dataset expressions out of the
/// portable lowering pass; they are replaced after normal field binding.
fn compose_draft_metric(
    expression: Option<&Value>,
    target: OssieTarget,
    models: &[Model],
    metrics: &[Metric],
) -> std::result::Result<(Option<Value>, HashMap<String, String>), String> {
    fn identifier_key(value: &Value) -> String {
        let name = value["name"].as_str().unwrap_or("");
        if value["quoted"].as_bool() == Some(true) {
            name.to_string()
        } else {
            normalize_identifier(name)
        }
    }
    fn walk(
        value: &mut Value,
        models: &[Model],
        metrics: &[Metric],
        target: OssieTarget,
        compositions: &mut HashMap<String, String>,
    ) -> std::result::Result<(), String> {
        // Reject undeclared single-part references before inserting the
        // private columns used to carry AGG replacements through lowering.
        if value
            .get("column")
            .is_some_and(|column| column["table"].is_null())
        {
            return Err("Model metric references must name a declared dataset.field.".into());
        }
        if ["filter", "window_function", "within_group"]
            .iter()
            .any(|key| {
                value
                    .get(*key)
                    .and_then(|wrapper| wrapper.get("this"))
                    .and_then(agg_function)
                    .is_some()
            })
        {
            return Err("AGG does not accept FILTER, OVER or WITHIN GROUP.".into());
        }
        if let Some(function) = agg_function(value) {
            let argument = agg_argument(function)?;
            let column = &argument["column"];
            let dataset = identifier_key(&column["table"]);
            let name = identifier_key(&column["name"]);
            let model = models
                .iter()
                .find(|model| {
                    normalize_identifier(source_name(&model.name, &model.metadata)) == dataset
                })
                .ok_or_else(|| format!("Unknown dataset {dataset:?}."))?;
            let metric = metrics
                .iter()
                .find(|metric| {
                    metric
                        .metadata
                        .as_ref()
                        .and_then(|metadata| metadata["ossie_dataset_owner"].as_str())
                        == Some(model.name.as_str())
                        && normalize_identifier(source_name(&metric.name, &metric.metadata)) == name
                })
                .ok_or_else(|| {
                    format!("AGG requires a declared dataset metric, got {dataset}.{name}.")
                })?;
            let sql = metric
                .sql
                .as_deref()
                .ok_or("Dataset metric has no executable expression.")?;
            let measure = serde_json::to_value(parse_scalar_sql(sql, target)?)
                .map_err(|error| error.to_string())?;
            if !crate::sql::SqlGenerator::valid_ossie_measure(&measure) {
                return Err(format!(
                    "AGG requires a valid aggregate measure, got {dataset}.{name}."
                ));
            }
            let placeholder = format!("__ossie_composed_{}", compositions.len());
            compositions.insert(placeholder.clone(), sql.to_string());
            *value = serde_json::to_value(Expression::column(placeholder))
                .map_err(|error| error.to_string())?;
            return Ok(());
        }
        match value {
            Value::Object(fields) => {
                for child in fields.values_mut() {
                    walk(child, models, metrics, target, compositions)?;
                }
            }
            Value::Array(values) => {
                for child in values {
                    walk(child, models, metrics, target, compositions)?;
                }
            }
            _ => {}
        }
        Ok(())
    }
    let mut compositions = HashMap::new();
    let Some((sql, dialect)) = select_variant(expression, target) else {
        return Ok((expression.cloned(), compositions));
    };
    let portable = dialect == "OSSIE_SQL_2026";
    let parsed = if portable {
        super::ossie_sql::parse_portable_expression(&sql)?
    } else {
        parse_scalar_sql(&sql, target)?
    };
    let mut value = serde_json::to_value(parsed).map_err(|error| error.to_string())?;
    if !contains_agg(&value) {
        return Ok((expression.cloned(), compositions));
    }
    walk(&mut value, models, metrics, target, &mut compositions)?;
    let ast: Expression = serde_json::from_value(value).map_err(|error| error.to_string())?;
    let source = if portable {
        DialectType::Snowflake
    } else {
        target.parser_dialect()
    };
    let sql = polyglot_sql::generate(&ast, source).map_err(|error| error.to_string())?;
    let selected = if portable {
        serde_json::json!({"sql": sql})
    } else {
        serde_json::json!({"nonportable_dialects":[{"dialect":dialect, "expression":sql}]})
    };
    Ok((Some(selected), compositions))
}

/// Validate every known expression language, including variants not selected for
/// execution. Unknown vendor languages remain opaque, as required by Ossie.
fn validate_latest_variants(root: &Value, draft: bool, diagnostics: &mut Vec<OssieDiagnostic>) {
    fn key(value: &Value, label: &str) -> String {
        let name = value["name"].as_str().unwrap_or("");
        if value["quoted"].as_bool() == Some(true)
            && !matches!(label, "BIGQUERY" | "DATABRICKS" | "SPARK")
        {
            name.to_string()
        } else {
            normalize_identifier(name)
        }
    }
    fn tables(value: &Value, label: &str, names: &mut BTreeSet<String>) {
        if let Some(table) = value
            .get("column")
            .and_then(|column| column.get("table"))
            .filter(|table| !table.is_null())
        {
            names.insert(key(table, label));
        }
        match value {
            Value::Object(object) => {
                for child in object.values() {
                    tables(child, label, names);
                }
            }
            Value::Array(values) => {
                for child in values {
                    tables(child, label, names);
                }
            }
            _ => {}
        }
    }
    fn check(
        value: &Value,
        label: &str,
        owner: Option<&str>,
        fields: &HashMap<String, BTreeSet<String>>,
        metrics: &HashMap<String, BTreeSet<String>>,
        draft: bool,
        from_nonportable: bool,
    ) -> Result<()> {
        if draft && (label == "OSSIE_SQL_2026" || from_nonportable) {
            if let Some(function) = agg_function(value) {
                let argument = agg_argument(function).map_err(SqlctxError::Validation)?;
                let column = &argument["column"];
                let table = key(&column["table"], label);
                let name = key(&column["name"], label);
                let valid = if let Some(owner) = owner {
                    table == "SOURCE" && !fields[owner].contains("SOURCE")
                } else {
                    metrics
                        .get(&table)
                        .is_some_and(|names| names.contains(&name))
                };
                return if valid {
                    Ok(())
                } else {
                    Err(SqlctxError::Validation("AGG must reference dataset.metric in model metrics or source.measure in dataset metrics.".into()))
                };
            }
        }
        if let Some(column) = value.get("column").filter(|node| node.is_object()) {
            let field = key(&column["name"], label);
            let table = column
                .get("table")
                .filter(|table| !table.is_null())
                .map(|table| key(table, label));
            let extra_parts = ["db", "catalog"]
                .iter()
                .any(|name| column.get(*name).is_some_and(|value| !value.is_null()));
            if owner.is_some_and(|owner| {
                table.as_deref() == Some("SOURCE") && fields[owner].contains("SOURCE")
            }) {
                return Err(SqlctxError::Validation(
                    "A field named source shadows access to source columns.".into(),
                ));
            }
            let valid = if extra_parts {
                false
            } else if let Some(owner) = owner {
                match table.as_deref() {
                    None => fields[owner].contains(&field),
                    Some("SOURCE") => !fields[owner].contains("SOURCE"),
                    _ => false,
                }
            } else {
                table
                    .as_ref()
                    .and_then(|name| fields.get(name))
                    .is_some_and(|names| names.contains(&field))
            };
            if !valid {
                return Err(SqlctxError::Validation("Metric references must name declared local fields/source.column for dataset metrics or dataset.field for model metrics.".into()));
            }
        }
        if owner.is_none() {
            // Polyglot represents FILTER either as a wrapper or a typed
            // aggregate member; inspect both without skipping function children.
            if let Some(filter) = value.get("filter").filter(|value| !value.is_null()) {
                let mut names = BTreeSet::new();
                tables(value, label, &mut names);
                tables(filter, label, &mut names);
                if names.len() > 1 {
                    return Err(SqlctxError::Validation(
                        "FILTER predicate and arguments must reference the same dataset.".into(),
                    ));
                }
            }
        }
        match value {
            Value::Object(object) => {
                for child in object.values() {
                    check(
                        child,
                        label,
                        owner,
                        fields,
                        metrics,
                        draft,
                        from_nonportable,
                    )?;
                }
            }
            Value::Array(values) => {
                for child in values {
                    check(
                        child,
                        label,
                        owner,
                        fields,
                        metrics,
                        draft,
                        from_nonportable,
                    )?;
                }
            }
            _ => {}
        }
        Ok(())
    }
    for (scope_index, scope) in root["semantic_model"]
        .as_array()
        .into_iter()
        .flatten()
        .enumerate()
    {
        let scope_id = scope["name"].as_str();
        let datasets = scope["datasets"]
            .as_array()
            .map(Vec::as_slice)
            .unwrap_or_default();
        let fields = datasets
            .iter()
            .filter_map(|dataset| {
                Some((
                    normalize_identifier(dataset["name"].as_str()?),
                    dataset["fields"]
                        .as_array()
                        .into_iter()
                        .flatten()
                        .filter_map(|field| field["name"].as_str().map(normalize_identifier))
                        .collect::<BTreeSet<_>>(),
                ))
            })
            .collect::<HashMap<_, _>>();
        let base = format!("/semantic_model/{scope_index}");
        let metrics = datasets
            .iter()
            .filter_map(|dataset| {
                Some((
                    normalize_identifier(dataset["name"].as_str()?),
                    dataset["metrics"]
                        .as_array()
                        .into_iter()
                        .flatten()
                        .filter_map(|metric| metric["name"].as_str().map(normalize_identifier))
                        .collect::<BTreeSet<_>>(),
                ))
            })
            .collect::<HashMap<_, _>>();
        let mut declarations = Vec::new();
        for (i, dataset) in datasets.iter().enumerate() {
            let Some(name) = dataset["name"].as_str() else {
                continue;
            };
            for (j, metric) in dataset["metrics"]
                .as_array()
                .into_iter()
                .flatten()
                .enumerate()
            {
                declarations.push((
                    metric,
                    Some(normalize_identifier(name)),
                    format!("{base}/datasets/{i}/metrics/{j}/expression"),
                    true,
                ));
            }
            for (j, field) in dataset["fields"]
                .as_array()
                .into_iter()
                .flatten()
                .enumerate()
            {
                declarations.push((
                    field,
                    None,
                    format!("{base}/datasets/{i}/fields/{j}/expression"),
                    false,
                ));
            }
        }
        for (i, metric) in scope["metrics"]
            .as_array()
            .into_iter()
            .flatten()
            .enumerate()
        {
            declarations.push((metric, None, format!("{base}/metrics/{i}/expression"), true));
        }
        for (declaration, owner, pointer, metric) in declarations {
            let expression = &declaration["expression"];
            let mut variants = Vec::new();
            if let Some(sql) = expression["sql"].as_str() {
                variants.push(("OSSIE_SQL_2026", sql, false));
            }
            for variant in expression["dialects"].as_array().into_iter().flatten() {
                if let (Some(label), Some(sql)) =
                    (variant["dialect"].as_str(), variant["expression"].as_str())
                {
                    if label != "OSSIE_SQL_2026" || expression.get("sql").is_none() {
                        variants.push((label, sql, false));
                    }
                }
            }
            for variant in expression["nonportable_dialects"]
                .as_array()
                .into_iter()
                .flatten()
            {
                if let (Some(label), Some(sql)) =
                    (variant["dialect"].as_str(), variant["expression"].as_str())
                {
                    variants.push((label, sql, true));
                }
            }
            for (label, sql, from_nonportable) in variants {
                if sql.trim().is_empty() || label.trim().is_empty() {
                    diagnostics.push(diagnostic(
                        "ossie.semantic.expression.text_empty",
                        "Expression text and dialect must not be blank.",
                        &pointer,
                        scope_id,
                    ));
                    continue;
                }
                // `OSSIE_SQL_2026` inside `nonportable_dialects` is deliberately distinct
                // from portable `expression.sql` and is never selected for lowering.
                if from_nonportable && label == "OSSIE_SQL_2026" {
                    continue;
                }
                let dialect = match label {
                    "OSSIE_SQL_2026" | "SNOWFLAKE" => DialectType::Snowflake,
                    "ANSI_SQL" | "DUCKDB" => DialectType::DuckDB,
                    "POSTGRES" => DialectType::PostgreSQL,
                    "BIGQUERY" => DialectType::BigQuery,
                    "DATABRICKS" => DialectType::Databricks,
                    "SPARK" => DialectType::Spark,
                    "CLICKHOUSE" => DialectType::ClickHouse,
                    "TRINO" => DialectType::Trino,
                    "REDSHIFT" => DialectType::Redshift,
                    _ => continue,
                };
                let parsed = if label == "OSSIE_SQL_2026" {
                    super::ossie_sql::parse_portable_expression(sql)
                } else {
                    parse_scalar_sql_dialect(sql, dialect, label)
                };
                match parsed {
                    Ok(ast) if metric => {
                        let value = serde_json::to_value(ast).expect("serializable SQL AST");
                        if let Err(error) = check(
                            &value,
                            label,
                            owner.as_deref(),
                            &fields,
                            &metrics,
                            draft,
                            from_nonportable,
                        ) {
                            diagnostics.push(diagnostic(
                                "ossie.semantic.metric.reference_invalid",
                                error.to_string(),
                                &pointer,
                                scope_id,
                            ));
                        }
                    }
                    Ok(ast) => {
                        if draft
                            && label == "OSSIE_SQL_2026"
                            && contains_agg(
                                &serde_json::to_value(ast).expect("serializable SQL AST"),
                            )
                        {
                            diagnostics.push(diagnostic(
                                "ossie.semantic.expression.invalid_sql",
                                "Fields cannot evaluate measures with AGG.",
                                &pointer,
                                scope_id,
                            ));
                        }
                    }
                    Err(error) => diagnostics.push(diagnostic(
                        "ossie.semantic.expression.invalid_sql",
                        error,
                        &pointer,
                        scope_id,
                    )),
                }
            }
        }
    }
}

// Inspect declarations only. Opaque vendor payloads cannot select the profile.
fn converter_logical_shape(root: &Map<String, Value>) -> bool {
    let mut members = root
        .get("metrics")
        .and_then(Value::as_array)
        .into_iter()
        .flatten()
        .chain(
            root.get("datasets")
                .and_then(Value::as_array)
                .into_iter()
                .flatten()
                .flat_map(|dataset| {
                    ["fields", "metrics"]
                        .into_iter()
                        .flat_map(|key| dataset[key].as_array().into_iter().flatten())
                }),
        );
    // Only the earlier draft accepts dialects. A portable-only model must
    // keep the same calendar and query semantics when presentation metadata
    // is added or removed. Explicit revision pins still take precedence.
    !members.any(|member| member["expression"].get("dialects").is_some())
}

fn latest_logical_shape(root: &Map<String, Value>) -> bool {
    fn expression_latest(value: &Value) -> bool {
        value.get("sql").is_some()
            || value
                .get("dialects")
                .and_then(Value::as_array)
                .is_some_and(|variants| {
                    variants.iter().any(|variant| {
                        variant
                            .get("dialect")
                            .and_then(Value::as_str)
                            .is_some_and(|dialect| !DIALECTS_CURRENT.contains(&dialect))
                    })
                })
    }
    root.get("datasets")
        .and_then(Value::as_array)
        .into_iter()
        .flatten()
        .any(|dataset| {
            dataset.get("metrics").is_some()
                || dataset
                    .get("fields")
                    .and_then(Value::as_array)
                    .into_iter()
                    .flatten()
                    .any(|field| field.get("expression").is_some_and(expression_latest))
        })
        || root
            .get("metrics")
            .and_then(Value::as_array)
            .into_iter()
            .flatten()
            .any(|metric| metric.get("expression").is_some_and(expression_latest))
}

fn current_ontology_shape(root: &Map<String, Value>) -> bool {
    if root.contains_key("prefixes") {
        return true;
    }
    if root
        .get("ontology")
        .and_then(Value::as_array)
        .is_some_and(|concepts| {
            concepts.iter().any(|concept| {
                concept.get("iri").is_some()
                    || concept
                        .get("relationships")
                        .and_then(Value::as_array)
                        .is_some_and(|relationships| {
                            relationships
                                .iter()
                                .any(|relationship| relationship.get("iri").is_some())
                        })
            })
        })
    {
        return true;
    }
    root.get("ontology_mappings")
        .and_then(Value::as_array)
        .is_some_and(|mappings| {
            mappings.iter().any(|mapping| {
                mapping
                    .get("semantic_model")
                    .and_then(Value::as_object)
                    .is_some_and(|model| model.contains_key("version"))
            })
        })
}

fn resolve_profile(
    version: Option<&Value>,
    consumer: OssieConsumerProfile,
    diagnostics: &mut Vec<OssieDiagnostic>,
) -> Option<OssieProfile> {
    let Some(version) = version.and_then(Value::as_str) else {
        diagnostics.push(diagnostic(
            "ossie.schema.required",
            "A string Ossie version is required.",
            "/version",
            None,
        ));
        return None;
    };

    let (validation_version, alias) = match (consumer, version) {
        (OssieConsumerProfile::OssieCore, "0.1.1") => ("0.1.1", None),
        (OssieConsumerProfile::OssieCore, "0.2.0.dev0") => ("0.2.0.dev0", None),
        (OssieConsumerProfile::OssieCore, "0.3.0.dev0") => ("0.3.0.dev0", None),
        (OssieConsumerProfile::Dbt112, "0.1.0") => ("0.1.1", Some("0.1.1")),
        (OssieConsumerProfile::Dbt112, "0.1.1") => ("0.1.1", None),
        (OssieConsumerProfile::OssieCore, "0.1.0") => {
            diagnostics.push(diagnostic(
                "ossie.schema.profile_context_required",
                "Ossie 0.1.0 is only supported as the dbt-1.12 compatibility alias.",
                "/version",
                None,
            ));
            return None;
        }
        _ => {
            diagnostics.push(diagnostic(
                "ossie.schema.profile_unsupported",
                format!(
                    "Unsupported Ossie version {version:?} for consumer {}.",
                    consumer.label()
                ),
                "/version",
                None,
            ));
            return None;
        }
    };

    Some(OssieProfile {
        identifier: format!("{}:{version}", consumer.label()),
        schema_version: version.to_string(),
        consumer_profile: consumer.label().to_string(),
        validation_schema_version: validation_version.to_string(),
        compatibility_alias_for: alias.map(str::to_string),
        schema_revision: None,
    })
}

fn validate_logical_root(
    root: &Map<String, Value>,
    profile: Option<&OssieProfile>,
    diagnostics: &mut Vec<OssieDiagnostic>,
) {
    let validation_version = profile.map(|profile| {
        if supports_dataset_metrics(profile.schema_revision.as_deref()) {
            LATEST_SCHEMA_VERSION
        } else if profile.schema_revision.as_deref() == Some(CURRENT_SCHEMA_REVISION) {
            CURRENT_SCHEMA_VERSION
        } else {
            profile.validation_schema_version.as_str()
        }
    });
    reject_unknown(
        root,
        &["version", "dialects", "vendors", "semantic_model"],
        "",
        diagnostics,
        None,
    );
    let allowed_dialects = if validation_version == Some(CURRENT_SCHEMA_VERSION) {
        DIALECTS_CURRENT
    } else if validation_version == Some("0.2.0.dev0") {
        DIALECTS_0_2_0
    } else {
        DIALECTS_0_1_1
    };
    if let Some(dialects) = optional_array(root, "dialects", "", diagnostics, None) {
        for (index, dialect) in dialects.iter().enumerate() {
            if !dialect
                .as_str()
                .is_some_and(|value| allowed_dialects.contains(&value))
            {
                diagnostics.push(diagnostic(
                    "ossie.schema.enum",
                    "Unsupported document dialect for this profile.",
                    format!("/dialects/{index}"),
                    None,
                ));
            }
        }
    }
    if let Some(vendors) = optional_array(root, "vendors", "", diagnostics, None) {
        for (index, vendor) in vendors.iter().enumerate() {
            if !vendor.is_string() {
                diagnostics.push(diagnostic(
                    "ossie.schema.type",
                    "Expected a vendor string.",
                    format!("/vendors/{index}"),
                    None,
                ));
            }
        }
    }

    let Some(scopes) = required_array(root, "semantic_model", "", diagnostics, None) else {
        return;
    };
    for (scope_index, scope) in scopes.iter().enumerate() {
        let pointer = format!("/semantic_model/{scope_index}");
        let Some(scope) = require_object(scope, &pointer, diagnostics, None) else {
            continue;
        };
        reject_unknown(
            scope,
            &[
                "name",
                "description",
                "ai_context",
                "datasets",
                "relationships",
                "metrics",
                "custom_extensions",
                "nonportable_extensions",
            ],
            &pointer,
            diagnostics,
            None,
        );
        required_string(scope, "name", &pointer, diagnostics, None);
        let Some(datasets) = required_array(scope, "datasets", &pointer, diagnostics, None) else {
            continue;
        };
        if datasets.is_empty() {
            diagnostics.push(diagnostic(
                "ossie.schema.min_items",
                "Semantic-model datasets must contain at least one item.",
                format!("{pointer}/datasets"),
                None,
            ));
        }
        for (dataset_index, dataset) in datasets.iter().enumerate() {
            validate_dataset(
                dataset,
                &format!("{pointer}/datasets/{dataset_index}"),
                validation_version,
                diagnostics,
            );
        }
        if let Some(relationships) =
            optional_array(scope, "relationships", &pointer, diagnostics, None)
        {
            for (index, relationship) in relationships.iter().enumerate() {
                validate_relationship_schema(
                    relationship,
                    &format!("{pointer}/relationships/{index}"),
                    diagnostics,
                );
            }
        }
        if let Some(metrics) = optional_array(scope, "metrics", &pointer, diagnostics, None) {
            for (index, metric) in metrics.iter().enumerate() {
                validate_metric_schema(
                    metric,
                    &format!("{pointer}/metrics/{index}"),
                    validation_version,
                    diagnostics,
                );
            }
        }
    }
}

fn validate_dataset(
    value: &Value,
    pointer: &str,
    version: Option<&str>,
    diagnostics: &mut Vec<OssieDiagnostic>,
) {
    let Some(dataset) = require_object(value, pointer, diagnostics, None) else {
        return;
    };
    let allowed = if version == Some(LATEST_SCHEMA_VERSION) {
        &[
            "name",
            "source",
            "primary_key",
            "unique_keys",
            "description",
            "ai_context",
            "fields",
            "metrics",
            "custom_extensions",
            "nonportable_extensions",
        ][..]
    } else {
        &[
            "name",
            "source",
            "primary_key",
            "unique_keys",
            "description",
            "ai_context",
            "fields",
            "custom_extensions",
            "nonportable_extensions",
        ][..]
    };
    reject_unknown(dataset, allowed, pointer, diagnostics, None);
    if version == Some(LATEST_SCHEMA_VERSION) {
        if let Some(metrics) = optional_array(dataset, "metrics", pointer, diagnostics, None) {
            for (index, metric) in metrics.iter().enumerate() {
                validate_metric_schema(
                    metric,
                    &format!("{pointer}/metrics/{index}"),
                    version,
                    diagnostics,
                );
            }
        }
    }
    required_string(dataset, "name", pointer, diagnostics, None);
    if let Some(source) = required_string(dataset, "source", pointer, diagnostics, None) {
        if ![
            OssieTarget::DuckDb,
            OssieTarget::Postgres,
            OssieTarget::Snowflake,
            OssieTarget::Databricks,
            OssieTarget::BigQuery,
            OssieTarget::ClickHouse,
            OssieTarget::Spark,
        ]
        .iter()
        .any(|target| classify_source(source, *target).is_some())
        {
            diagnostics.push(diagnostic(
                "ossie.lowering.source_ambiguous",
                "Dataset source is neither a table reference nor one SQL query.",
                format!("{pointer}/source"),
                None,
            ));
        }
    }
    validate_string_array(
        dataset.get("primary_key"),
        &format!("{pointer}/primary_key"),
        diagnostics,
        None,
    );
    validate_nested_string_array(
        dataset.get("unique_keys"),
        &format!("{pointer}/unique_keys"),
        diagnostics,
        None,
    );
    if version == Some(LATEST_SCHEMA_VERSION)
        && dataset
            .get("unique_keys")
            .and_then(Value::as_array)
            .is_some_and(Vec::is_empty)
    {
        diagnostics.push(diagnostic(
            "ossie.schema.min_items",
            "unique_keys must contain at least one key when present.",
            format!("{pointer}/unique_keys"),
            None,
        ));
    }
    if let Some(fields) = optional_array(dataset, "fields", pointer, diagnostics, None) {
        for (index, field) in fields.iter().enumerate() {
            validate_field_schema(
                field,
                &format!("{pointer}/fields/{index}"),
                version,
                diagnostics,
            );
        }
    }
}

fn validate_field_schema(
    value: &Value,
    pointer: &str,
    version: Option<&str>,
    diagnostics: &mut Vec<OssieDiagnostic>,
) {
    let Some(field) = require_object(value, pointer, diagnostics, None) else {
        return;
    };
    let allowed = if matches!(
        version,
        Some("0.2.0.dev0") | Some(CURRENT_SCHEMA_VERSION) | Some(LATEST_SCHEMA_VERSION)
    ) {
        &[
            "name",
            "expression",
            "dimension",
            "label",
            "display_name",
            "extended_metadata",
            "description",
            "datatype",
            "ai_context",
            "custom_extensions",
            "nonportable_extensions",
        ][..]
    } else {
        &[
            "name",
            "expression",
            "dimension",
            "label",
            "description",
            "ai_context",
            "custom_extensions",
            "nonportable_extensions",
        ][..]
    };
    reject_unknown(field, allowed, pointer, diagnostics, None);
    required_string(field, "name", pointer, diagnostics, None);
    validate_expression_schema(
        field.get("expression"),
        &format!("{pointer}/expression"),
        version,
        diagnostics,
    );
    validate_data_type(
        field.get("datatype"),
        &format!("{pointer}/datatype"),
        diagnostics,
    );
    if let Some(dimension) = field.get("dimension") {
        if let Some(dimension) = require_object(
            dimension,
            &format!("{pointer}/dimension"),
            diagnostics,
            None,
        ) {
            reject_unknown(
                dimension,
                &["is_time"],
                &format!("{pointer}/dimension"),
                diagnostics,
                None,
            );
            if let Some(is_time) = dimension.get("is_time") {
                if !is_time.is_boolean() {
                    diagnostics.push(diagnostic(
                        "ossie.schema.type",
                        "dimension.is_time must be a boolean.",
                        format!("{pointer}/dimension/is_time"),
                        None,
                    ));
                }
            }
        }
    }
}

fn validate_metric_schema(
    value: &Value,
    pointer: &str,
    version: Option<&str>,
    diagnostics: &mut Vec<OssieDiagnostic>,
) {
    let Some(metric) = require_object(value, pointer, diagnostics, None) else {
        return;
    };
    let allowed = if matches!(
        version,
        Some("0.2.0.dev0") | Some(CURRENT_SCHEMA_VERSION) | Some(LATEST_SCHEMA_VERSION)
    ) {
        &[
            "name",
            "expression",
            "display_name",
            "extended_metadata",
            "description",
            "datatype",
            "ai_context",
            "custom_extensions",
            "nonportable_extensions",
        ][..]
    } else {
        &[
            "name",
            "expression",
            "description",
            "ai_context",
            "custom_extensions",
            "nonportable_extensions",
        ][..]
    };
    reject_unknown(metric, allowed, pointer, diagnostics, None);
    required_string(metric, "name", pointer, diagnostics, None);
    validate_expression_schema(
        metric.get("expression"),
        &format!("{pointer}/expression"),
        version,
        diagnostics,
    );
    validate_data_type(
        metric.get("datatype"),
        &format!("{pointer}/datatype"),
        diagnostics,
    );
}

fn validate_relationship_schema(
    value: &Value,
    pointer: &str,
    diagnostics: &mut Vec<OssieDiagnostic>,
) {
    let Some(relationship) = require_object(value, pointer, diagnostics, None) else {
        return;
    };
    reject_unknown(
        relationship,
        &[
            "name",
            "from",
            "to",
            "from_columns",
            "to_columns",
            "cardinality",
            "ai_context",
            "custom_extensions",
            "nonportable_extensions",
        ],
        pointer,
        diagnostics,
        None,
    );
    for key in ["name", "from", "to"] {
        required_string(relationship, key, pointer, diagnostics, None);
    }
    for key in ["from_columns", "to_columns"] {
        let columns = required_array(relationship, key, pointer, diagnostics, None);
        if columns.is_some_and(Vec::is_empty) {
            diagnostics.push(diagnostic(
                "ossie.schema.min_items",
                format!("Relationship {key} must not be empty."),
                format!("{pointer}/{key}"),
                None,
            ));
        }
        validate_string_array(
            relationship.get(key),
            &format!("{pointer}/{key}"),
            diagnostics,
            None,
        );
    }
}

fn validate_expression_schema(
    value: Option<&Value>,
    pointer: &str,
    version: Option<&str>,
    diagnostics: &mut Vec<OssieDiagnostic>,
) {
    let Some(value) = value else {
        diagnostics.push(diagnostic(
            "ossie.schema.required",
            "An expression is required.",
            pointer
                .rsplit_once('/')
                .map(|(parent, _)| parent)
                .unwrap_or(""),
            None,
        ));
        return;
    };
    let Some(expression) = require_object(value, pointer, diagnostics, None) else {
        return;
    };
    let latest = version == Some(LATEST_SCHEMA_VERSION);
    reject_unknown(
        expression,
        if latest {
            &["sql", "dialects", "nonportable_dialects"]
        } else {
            &["dialects"][..]
        },
        pointer,
        diagnostics,
        None,
    );
    if latest && expression.contains_key("sql") {
        required_string(expression, "sql", pointer, diagnostics, None);
    }
    let variants_key = if latest && expression.contains_key("nonportable_dialects") {
        "nonportable_dialects"
    } else {
        "dialects"
    };
    let variants = if latest && expression.contains_key("sql") {
        optional_array(expression, variants_key, pointer, diagnostics, None)
    } else {
        required_array(expression, variants_key, pointer, diagnostics, None)
    };
    let Some(variants) = variants else {
        return;
    };
    if variants.is_empty() {
        diagnostics.push(diagnostic(
            "ossie.schema.min_items",
            "Expression dialects must contain at least one item.",
            format!("{pointer}/{variants_key}"),
            None,
        ));
    }
    let allowed_dialects = if version == Some(CURRENT_SCHEMA_VERSION) {
        DIALECTS_CURRENT
    } else if version == Some("0.2.0.dev0") {
        DIALECTS_0_2_0
    } else {
        DIALECTS_0_1_1
    };
    let mut seen = BTreeSet::new();
    for (index, variant) in variants.iter().enumerate() {
        let variant_pointer = format!("{pointer}/{variants_key}/{index}");
        let Some(variant) = require_object(variant, &variant_pointer, diagnostics, None) else {
            continue;
        };
        reject_unknown(
            variant,
            &["dialect", "expression"],
            &variant_pointer,
            diagnostics,
            None,
        );
        let dialect = required_string(variant, "dialect", &variant_pointer, diagnostics, None);
        let text = required_string(variant, "expression", &variant_pointer, diagnostics, None);
        // Nonportable variants are opaque, but their labels and payloads must
        // still have content even when portable SQL takes precedence.
        if variants_key == "nonportable_dialects" {
            for (key, value, code) in [
                (
                    "dialect",
                    dialect,
                    "ossie.semantic.expression.dialect_empty",
                ),
                ("expression", text, "ossie.semantic.expression.text_empty"),
            ] {
                if value.is_some_and(|s| s.trim().is_empty()) {
                    diagnostics.push(diagnostic(
                        code,
                        "Expression text and dialect must not be blank.",
                        format!("{variant_pointer}/{key}"),
                        None,
                    ));
                }
            }
        }
        if let Some(dialect) = dialect {
            let normalized = dialect.trim().to_ascii_uppercase();
            if !latest && !allowed_dialects.contains(&dialect) {
                diagnostics.push(diagnostic(
                    "ossie.schema.enum",
                    format!("Unsupported expression dialect {dialect:?} for this profile."),
                    format!("{variant_pointer}/dialect"),
                    None,
                ));
            } else if !seen.insert(normalized.clone()) {
                diagnostics.push(diagnostic(
                    "ossie.semantic.expression.dialect_duplicate",
                    format!("Duplicate expression dialect {normalized:?}."),
                    format!("{variant_pointer}/dialect"),
                    None,
                ));
            }
        }
    }
}

fn validate_data_type(
    value: Option<&Value>,
    pointer: &str,
    diagnostics: &mut Vec<OssieDiagnostic>,
) {
    let Some(value) = value else {
        return;
    };
    match value.as_str() {
        Some(value) if DATA_TYPES.contains(&value) => {}
        Some(value) => diagnostics.push(diagnostic(
            "ossie.schema.enum",
            format!("Unsupported logical datatype {value:?}."),
            pointer,
            None,
        )),
        None => diagnostics.push(diagnostic(
            "ossie.schema.type",
            "Logical datatype must be a string.",
            pointer,
            None,
        )),
    }
}

fn validate_ontology_root(root: &Map<String, Value>, diagnostics: &mut Vec<OssieDiagnostic>) {
    reject_unknown(
        root,
        &[
            "version",
            "name",
            "description",
            "ai_context",
            "ontology",
            "ontology_mappings",
            "requires",
            "prefixes",
        ],
        "",
        diagnostics,
        None,
    );
    required_string(root, "name", "", diagnostics, None);
    if root.get("version").and_then(Value::as_str) != Some("0.2.0.dev0") {
        diagnostics.push(diagnostic(
            "ossie.schema.const",
            "Ontology documents require version 0.2.0.dev0.",
            "/version",
            None,
        ));
    }
    validate_string_array(root.get("requires"), "/requires", diagnostics, None);
    if let Some(prefixes) = root.get("prefixes") {
        if !prefixes
            .as_object()
            .is_some_and(|prefixes| prefixes.values().all(Value::is_string))
        {
            diagnostics.push(diagnostic(
                "ossie.schema.type",
                "Ontology prefixes must map strings to IRI strings.",
                "/prefixes",
                None,
            ));
        }
    }
    if !root.contains_key("ontology") {
        diagnostics.push(diagnostic(
            "ossie.schema.required",
            "An ontology array is required.",
            "",
            None,
        ));
    }
    if let Some(ontology) = root.get("ontology") {
        if ontology.as_array().is_some_and(Vec::is_empty) {
            diagnostics.push(diagnostic(
                "ossie.schema.min_items",
                "Ontology must contain at least one component.",
                "/ontology",
                None,
            ));
        }
        if !ontology.is_array() {
            diagnostics.push(diagnostic(
                "ossie.schema.type",
                "ontology must be an array.",
                "/ontology",
                None,
            ));
        }
    }
    if let Some(mappings) = root.get("ontology_mappings") {
        if !mappings.is_array() {
            diagnostics.push(diagnostic(
                "ossie.schema.type",
                "ontology_mappings must be an array.",
                "/ontology_mappings",
                None,
            ));
        }
    }
}

fn logical_scope_ids(root: &Map<String, Value>) -> Vec<String> {
    let Some(scopes) = root.get("semantic_model").and_then(Value::as_array) else {
        return Vec::new();
    };
    let names = scopes
        .iter()
        .map(|scope| {
            scope
                .as_object()
                .and_then(|scope| scope.get("name"))
                .and_then(Value::as_str)
                .unwrap_or("")
                .to_string()
        })
        .collect::<Vec<_>>();
    let mut counts: HashMap<String, usize> = HashMap::new();
    for name in &names {
        *counts.entry(normalize_identifier(name)).or_insert(0) += 1;
    }
    names
        .into_iter()
        .enumerate()
        .map(|(index, name)| {
            if counts
                .get(&normalize_identifier(&name))
                .copied()
                .unwrap_or(0)
                > 1
            {
                format!("{name}@{index}")
            } else {
                name
            }
        })
        .collect()
}

fn validate_semantics(
    root: &Map<String, Value>,
    scope_ids: &[String],
    revision: Option<&str>,
    diagnostics: &mut Vec<OssieDiagnostic>,
) {
    let Some(scopes) = root.get("semantic_model").and_then(Value::as_array) else {
        return;
    };
    if !supports_dataset_metrics(revision) {
        duplicate_names(
            scopes,
            "/semantic_model",
            "ossie.semantic.semantic_model.name_duplicate",
            None,
            diagnostics,
        );
    }
    for (scope_index, scope_value) in scopes.iter().enumerate() {
        let Some(scope) = scope_value.as_object() else {
            continue;
        };
        let scope_id = scope_ids.get(scope_index).cloned();
        let scope_pointer = format!("/semantic_model/{scope_index}");
        let datasets = scope.get("datasets").and_then(Value::as_array);
        let metrics = scope.get("metrics").and_then(Value::as_array);
        let relationships = scope.get("relationships").and_then(Value::as_array);
        if let Some(datasets) = datasets {
            duplicate_names(
                datasets,
                &format!("{scope_pointer}/datasets"),
                "ossie.semantic.dataset.name_duplicate",
                scope_id.as_deref(),
                diagnostics,
            );
            for (dataset_index, dataset) in datasets.iter().enumerate() {
                if let Some(dataset) = dataset.as_object() {
                    validate_declared_keys(
                        dataset,
                        &format!("{scope_pointer}/datasets/{dataset_index}"),
                        scope_id.as_deref(),
                        diagnostics,
                    );
                }
                if let Some(metrics) = dataset.get("metrics").and_then(Value::as_array) {
                    duplicate_names(
                        metrics,
                        &format!("{scope_pointer}/datasets/{dataset_index}/metrics"),
                        "ossie.semantic.metric.name_duplicate",
                        scope_id.as_deref(),
                        diagnostics,
                    );
                    let fields = dataset
                        .get("fields")
                        .and_then(Value::as_array)
                        .into_iter()
                        .flatten()
                        .filter_map(|field| field.get("name").and_then(Value::as_str))
                        .map(normalize_identifier)
                        .collect::<BTreeSet<_>>();
                    for (index, metric) in metrics.iter().enumerate() {
                        if metric
                            .get("name")
                            .and_then(Value::as_str)
                            .is_some_and(|name| fields.contains(&normalize_identifier(name)))
                        {
                            diagnostics.push(diagnostic(
                                "ossie.semantic.metric.field_name_collision",
                                "Dataset fields and metrics share one namespace.",
                                format!(
                                    "{scope_pointer}/datasets/{dataset_index}/metrics/{index}/name"
                                ),
                                scope_id.as_deref(),
                            ));
                        }
                    }
                }
                if let Some(fields) = dataset
                    .as_object()
                    .and_then(|dataset| dataset.get("fields"))
                    .and_then(Value::as_array)
                {
                    duplicate_names(
                        fields,
                        &format!("{scope_pointer}/datasets/{dataset_index}/fields"),
                        "ossie.semantic.field.name_duplicate",
                        scope_id.as_deref(),
                        diagnostics,
                    );
                }
            }
        }
        if let Some(metrics) = metrics {
            duplicate_names(
                metrics,
                &format!("{scope_pointer}/metrics"),
                "ossie.semantic.metric.name_duplicate",
                scope_id.as_deref(),
                diagnostics,
            );
        }
        if let Some(relationships) = relationships {
            duplicate_names(
                relationships,
                &format!("{scope_pointer}/relationships"),
                "ossie.semantic.relationship.name_duplicate",
                scope_id.as_deref(),
                diagnostics,
            );
            validate_relationship_references(
                datasets.map(Vec::as_slice).unwrap_or(&[]),
                relationships,
                scope_index,
                scope_id.as_deref(),
                revision != Some(CONVERTER_SCHEMA_REVISION),
                diagnostics,
            );
        }
    }
}

fn validate_declared_keys(
    dataset: &Map<String, Value>,
    pointer: &str,
    scope: Option<&str>,
    diagnostics: &mut Vec<OssieDiagnostic>,
) {
    let fields = dataset
        .get("fields")
        .and_then(Value::as_array)
        .into_iter()
        .flatten()
        .filter_map(|field| field.get("name").and_then(Value::as_str))
        .map(normalize_identifier)
        .collect::<BTreeSet<_>>();
    let mut keys = Vec::new();
    if let Some(key) = dataset.get("primary_key").and_then(Value::as_array) {
        keys.push(("primary_key".to_string(), key));
    }
    if let Some(unique_keys) = dataset.get("unique_keys").and_then(Value::as_array) {
        for (index, key) in unique_keys.iter().enumerate() {
            if let Some(key) = key.as_array() {
                keys.push((format!("unique_keys/{index}"), key));
            }
        }
    }
    let mut seen_unique_keys = BTreeSet::new();
    for (path, columns) in keys {
        let key_pointer = format!("{pointer}/{path}");
        if columns.is_empty() {
            diagnostics.push(diagnostic(
                "ossie.semantic.dataset.key_empty",
                "Declared primary and unique keys must contain at least one field.",
                &key_pointer,
                scope,
            ));
            continue;
        }
        let mut valid = true;
        let mut seen_columns = BTreeSet::new();
        for (index, column) in columns.iter().enumerate() {
            let Some(column) = column.as_str() else {
                valid = false;
                continue;
            };
            let normalized = normalize_identifier(column);
            if !fields.contains(&normalized) {
                valid = false;
                diagnostics.push(diagnostic(
                    "ossie.semantic.dataset.key_field_unknown",
                    format!("Declared key field {column:?} is not declared in this dataset."),
                    format!("{key_pointer}/{index}"),
                    scope,
                ));
            }
            if !seen_columns.insert(normalized) {
                valid = false;
                diagnostics.push(diagnostic(
                    "ossie.semantic.dataset.key_column_duplicate",
                    format!(
                        "Declared key repeats field {column:?} after identifier normalization."
                    ),
                    format!("{key_pointer}/{index}"),
                    scope,
                ));
            }
        }
        // A primary key may also be listed as a unique key. Duplicate unique
        // declarations compare column sets, independently of declaration order.
        if valid && path.starts_with("unique_keys/") && !seen_unique_keys.insert(seen_columns) {
            diagnostics.push(warning_diagnostic(
                "ossie.semantic.dataset.key_duplicate",
                "Declared unique key duplicates an earlier unique key.",
                key_pointer,
                scope,
            ));
        }
    }
}

fn relationship_type(relationship: &Map<String, Value>) -> RelationshipType {
    // The pinned schema checks the enum before compilation.
    match relationship.get("cardinality").and_then(Value::as_str) {
        Some("OneToMany") => RelationshipType::OneToMany,
        Some("OneToOne") => RelationshipType::OneToOne,
        _ => RelationshipType::ManyToOne,
    }
}

fn is_declared_key(dataset: &Map<String, Value>, columns: &[Value]) -> bool {
    let columns = normalized_column_set(columns);
    let primary = dataset.get("primary_key").and_then(Value::as_array);
    let unique = dataset
        .get("unique_keys")
        .and_then(Value::as_array)
        .into_iter()
        .flatten()
        .filter_map(Value::as_array);
    primary
        .into_iter()
        .chain(unique)
        .any(|key| normalized_column_set(key) == columns)
}

fn validate_relationship_references(
    datasets: &[Value],
    relationships: &[Value],
    scope_index: usize,
    scope_id: Option<&str>,
    require_declared_key: bool,
    diagnostics: &mut Vec<OssieDiagnostic>,
) {
    let mut dataset_by_name = BTreeMap::new();
    for dataset in datasets {
        let Some(dataset) = dataset.as_object() else {
            continue;
        };
        let Some(name) = dataset.get("name").and_then(Value::as_str) else {
            continue;
        };
        dataset_by_name.insert(normalize_identifier(name), dataset);
    }
    for (relationship_index, relationship) in relationships.iter().enumerate() {
        let Some(relationship) = relationship.as_object() else {
            continue;
        };
        let pointer = format!("/semantic_model/{scope_index}/relationships/{relationship_index}");
        let from = relationship.get("from").and_then(Value::as_str);
        let to = relationship.get("to").and_then(Value::as_str);
        let from_dataset =
            from.and_then(|name| dataset_by_name.get(&normalize_identifier(name)).copied());
        let to_dataset =
            to.and_then(|name| dataset_by_name.get(&normalize_identifier(name)).copied());
        if from.is_some() && from_dataset.is_none() {
            diagnostics.push(diagnostic(
                "ossie.semantic.relationship.from_dataset_unknown",
                "Relationship source dataset does not exist uniquely in this scope.",
                format!("{pointer}/from"),
                scope_id,
            ));
        }
        if to.is_some() && to_dataset.is_none() {
            diagnostics.push(diagnostic(
                "ossie.semantic.relationship.to_dataset_unknown",
                "Relationship target dataset does not exist uniquely in this scope.",
                format!("{pointer}/to"),
                scope_id,
            ));
        }
        let from_columns = relationship.get("from_columns").and_then(Value::as_array);
        let to_columns = relationship.get("to_columns").and_then(Value::as_array);
        if let (Some(from_columns), Some(to_columns)) = (from_columns, to_columns) {
            if from_columns.len() != to_columns.len() {
                diagnostics.push(diagnostic(
                    "ossie.semantic.relationship.key_arity_mismatch",
                    "Relationship source and target key arrays must have equal length.",
                    &pointer,
                    scope_id,
                ));
            }
            validate_key_fields(
                from_dataset,
                from_columns,
                "from",
                &format!("{pointer}/from_columns"),
                scope_id,
                diagnostics,
            );
            let valid_target = validate_key_fields(
                to_dataset,
                to_columns,
                "to",
                &format!("{pointer}/to_columns"),
                scope_id,
                diagnostics,
            );
            // The converter profile defines reachability by declared cardinality.
            // Keys are optional and home rows are identified before joining.
            if require_declared_key && valid_target {
                if let Some(target) = to_dataset {
                    if !is_declared_key(target, to_columns) {
                        diagnostics.push(diagnostic(
                            "ossie.semantic.relationship.target_key_not_unique",
                            "Relationship target columns are not a declared primary or unique key.",
                            format!("{pointer}/to_columns"),
                            scope_id,
                        ));
                    }
                }
            }
        }
    }
}

fn validate_key_fields(
    dataset: Option<&Map<String, Value>>,
    columns: &[Value],
    side: &str,
    pointer: &str,
    scope: Option<&str>,
    diagnostics: &mut Vec<OssieDiagnostic>,
) -> bool {
    let Some(dataset) = dataset else {
        return false;
    };
    let fields = dataset
        .get("fields")
        .and_then(Value::as_array)
        .map(|fields| {
            fields
                .iter()
                .filter_map(Value::as_object)
                .filter_map(|field| field.get("name"))
                .filter_map(Value::as_str)
                .map(normalize_identifier)
                .collect::<BTreeSet<_>>()
        })
        .unwrap_or_default();
    let mut valid = true;
    for (index, column) in columns.iter().enumerate() {
        if let Some(column) = column.as_str() {
            if !fields.contains(&normalize_identifier(column)) {
                valid = false;
                diagnostics.push(diagnostic(
                    format!("ossie.semantic.relationship.{side}_key_field_unknown"),
                    format!("Relationship {side} key field {column:?} is not declared."),
                    format!("{pointer}/{index}"),
                    scope,
                ));
            }
        }
    }
    valid
}

fn reject_unsupported_runtime_extensions(
    object: &Map<String, Value>,
    pointer: &str,
    scope_id: &str,
    diagnostics: &mut Vec<OssieDiagnostic>,
) {
    for key in ["custom_extensions", "nonportable_extensions"] {
        let Some(entries) = object.get(key).and_then(Value::as_array) else {
            continue;
        };
        for (idx, entry) in entries.iter().enumerate() {
            let Some(ext) = entry.as_object() else {
                continue;
            };
            let vendor = ext
                .get("vendor_name")
                .or_else(|| ext.get("vendor"))
                .and_then(Value::as_str)
                .unwrap_or("");
            if vendor.eq_ignore_ascii_case("SQLCTX") || vendor.eq_ignore_ascii_case("SIDEMANTIC") {
                diagnostics.push(diagnostic(
                    "ossie.lowering.unsupported_runtime_extension",
                    format!(
                        "Unsupported {vendor} runtime extension cannot be safely lowered without enforcing attached policies."
                    ),
                    format!("{pointer}/{key}/{idx}"),
                    Some(scope_id),
                ));
            }
        }
    }
}

fn compile_scope(
    value: &Value,
    scope_index: usize,
    scope_pointer: &str,
    scope_id: &str,
    target: OssieTarget,
    schema_revision: Option<&str>,
    diagnostics: &mut Vec<OssieDiagnostic>,
) -> Option<OssieCompiledScope> {
    let latest = supports_dataset_metrics(schema_revision);
    let draft = is_draft(schema_revision);
    let converter = schema_revision == Some(CONVERTER_SCHEMA_REVISION);
    let scope = value.as_object()?;
    reject_unsupported_runtime_extensions(scope, scope_pointer, scope_id, diagnostics);
    let datasets = scope.get("datasets")?.as_array()?;
    let dataset_names = runtime_names(
        &datasets
            .iter()
            .filter_map(|dataset| dataset.get("name").and_then(Value::as_str))
            .map(str::to_string)
            .collect::<Vec<_>>(),
    );
    let mut models = Vec::new();
    let mut model_index = HashMap::new();
    let mut dataset_member_names: Vec<HashMap<String, String>> = Vec::new();

    for (dataset_index, dataset) in datasets.iter().enumerate() {
        let dataset = dataset.as_object()?;
        reject_unsupported_runtime_extensions(
            dataset,
            &format!("{scope_pointer}/datasets/{dataset_index}"),
            scope_id,
            diagnostics,
        );
        let name = dataset.get("name")?.as_str()?.to_string();
        let source = dataset.get("source")?.as_str()?.to_string();
        let runtime_name = dataset_names.get(&name)?.clone();
        let Some((is_query, table)) = classify_source(&source, target) else {
            diagnostics.push(diagnostic(
                "ossie.lowering.source_ambiguous",
                format!(
                    "Dataset source for {name:?} is neither a table reference nor one SQL query."
                ),
                format!("{scope_pointer}/datasets/{dataset_index}/source"),
                Some(scope_id),
            ));
            continue;
        };
        let source_field_names = dataset
            .get("fields")
            .and_then(Value::as_array)
            .into_iter()
            .flatten()
            .filter_map(Value::as_object)
            .filter_map(|field| field.get("name"))
            .filter_map(Value::as_str)
            .map(str::to_string)
            .collect::<Vec<_>>();
        let source_metric_names = dataset
            .get("metrics")
            .and_then(Value::as_array)
            .into_iter()
            .flatten()
            .filter_map(Value::as_object)
            .filter_map(|metric| metric.get("name"))
            .filter_map(Value::as_str)
            .map(str::to_string)
            .collect::<Vec<_>>();
        let mut combined_member_names = source_field_names.clone();
        combined_member_names.extend(source_metric_names);
        let member_runtime_names = runtime_names(&combined_member_names);
        let field_names = source_field_names
            .iter()
            .map(|name| {
                (
                    normalize_identifier(name),
                    member_runtime_names[name].clone(),
                )
            })
            .collect::<HashMap<_, _>>();
        let canonical_columns = |values: &[Value]| {
            values
                .iter()
                .filter_map(Value::as_str)
                .filter_map(|name| field_names.get(&normalize_identifier(name)).cloned())
                .collect::<Vec<_>>()
        };
        let keys = dataset
            .get("primary_key")
            .and_then(Value::as_array)
            .map(|values| canonical_columns(values))
            .unwrap_or_default();
        let unique_keys = dataset
            .get("unique_keys")
            .and_then(Value::as_array)
            .map(|keys| {
                keys.iter()
                    .filter_map(Value::as_array)
                    .map(|key| canonical_columns(key))
                    .collect::<Vec<_>>()
            })
            .filter(|keys| !keys.is_empty());
        let mut dimensions = Vec::new();
        for (field_index, field) in dataset
            .get("fields")
            .and_then(Value::as_array)
            .into_iter()
            .flatten()
            .enumerate()
        {
            let Some(field) = field.as_object() else {
                continue;
            };
            reject_unsupported_runtime_extensions(
                field,
                &format!("{scope_pointer}/datasets/{dataset_index}/fields/{field_index}"),
                scope_id,
                diagnostics,
            );
            let Some(field_name) = field.get("name").and_then(Value::as_str) else {
                continue;
            };
            let pointer =
                format!("{scope_pointer}/datasets/{dataset_index}/fields/{field_index}/expression");
            let selected =
                match lower_selected_expression(field.get("expression"), target, converter) {
                    Ok(selected) => selected,
                    Err(message) => {
                        diagnostics.push(diagnostic(
                            "ossie.lowering.expression_invalid",
                            message,
                            pointer,
                            Some(scope_id),
                        ));
                        continue;
                    }
                };
            let Some(sql) = selected else {
                diagnostics.push(diagnostic(
                    "ossie.lowering.expression_unavailable",
                    format!(
                        "Field {name}.{field_name} has no {} or ANSI_SQL expression.",
                        target.label()
                    ),
                    pointer,
                    Some(scope_id),
                ));
                continue;
            };
            let sql = match bind_row_sql(sql, target, draft.then_some((&name, table.as_deref()))) {
                Ok(sql) => sql,
                Err(message) => {
                    diagnostics.push(diagnostic(
                        "ossie.lowering.expression_invalid",
                        message,
                        pointer,
                        Some(scope_id),
                    ));
                    continue;
                }
            };
            let logical_data_type = field
                .get("datatype")
                .and_then(Value::as_str)
                .map(str::to_string);
            let declared_is_time = field
                .get("dimension")
                .and_then(Value::as_object)
                .and_then(|dimension| dimension.get("is_time"))
                .and_then(Value::as_bool);
            let effective_is_time = declared_is_time.unwrap_or_else(|| {
                logical_data_type
                    .as_deref()
                    .is_some_and(|value| TEMPORAL_TYPES.contains(&value))
            });
            let dimension_type = if effective_is_time {
                DimensionType::Time
            } else if logical_data_type.as_deref() == Some("Boolean") {
                DimensionType::Boolean
            } else if logical_data_type
                .as_deref()
                .is_some_and(|value| NUMERIC_TYPES.contains(&value))
            {
                DimensionType::Numeric
            } else {
                DimensionType::Categorical
            };
            let mut metadata = serde_json::json!({"ossie_source_name": field_name});
            if converter && !field.contains_key("dimension") {
                metadata["ossie_measure_only"] = true.into();
            }
            dimensions.push(Dimension {
                name: member_runtime_names[field_name].clone(),
                r#type: dimension_type,
                logical_data_type,
                declared_is_time,
                sql: Some(sql),
                granularity: None,
                supported_granularities: None,
                label: optional_string(field, "label")
                    .or_else(|| optional_string(field, "display_name")),
                description: optional_string(field, "description"),
                metadata: preserve_extensions(Some(metadata), field),
                meta: None,
                format: None,
                value_format_name: None,
                parent: None,
                window: None,
                public: true,
            });
        }

        let mut metadata = serde_json::json!({"ossie_source_name": name, "ossie_scope_name": scope_id, "ossie_target_dialect": target.label(), "ossie_schema_revision": if latest { schema_revision } else { None }, "ossie_source_kind": if is_query { "query" } else { "table" }});
        if let Some(extensions) = scope.get("nonportable_extensions") {
            metadata["ossie_scope_nonportable_extensions"] = extensions.clone();
        }
        let model = Model {
            name: runtime_name,
            table: (!is_query).then_some(source.clone()),
            sql: is_query.then_some(source),
            source_uri: None,
            extends: None,
            primary_key: keys.first().cloned().unwrap_or_default(),
            primary_key_columns: keys,
            unique_keys,
            dimensions,
            metrics: Vec::new(),
            relationships: Vec::new(),
            segments: Vec::<Segment>::new(),
            required_filters: Vec::new(),
            required_filters_or_groups: Vec::new(),
            visibility: None,
            security: None,
            invariant_filters: Vec::new(),
            pre_aggregations: Vec::new(),
            default_time_dimension: None,
            default_grain: None,
            label: None,
            description: optional_string(dataset, "description"),
            metadata: preserve_extensions(Some(metadata), dataset),
            meta: None,
        };
        model_index.insert(normalize_identifier(&name), models.len());
        models.push(model);
        dataset_member_names.push(member_runtime_names);
    }

    for (rel_index, relationship) in scope
        .get("relationships")
        .and_then(Value::as_array)
        .into_iter()
        .flatten()
        .enumerate()
    {
        let Some(relationship) = relationship.as_object() else {
            continue;
        };
        reject_unsupported_runtime_extensions(
            relationship,
            &format!("{scope_pointer}/relationships/{rel_index}"),
            scope_id,
            diagnostics,
        );
        let Some(edge_id) = relationship.get("name").and_then(Value::as_str) else {
            continue;
        };
        let Some(from) = relationship.get("from").and_then(Value::as_str) else {
            continue;
        };
        let Some(to) = relationship.get("to").and_then(Value::as_str) else {
            continue;
        };
        let Some(from_index) = model_index.get(&normalize_identifier(from)).copied() else {
            continue;
        };
        let Some(to_index) = model_index.get(&normalize_identifier(to)).copied() else {
            continue;
        };
        let from_field_names = models[from_index]
            .dimensions
            .iter()
            .map(|field| {
                (
                    normalize_identifier(source_name(&field.name, &field.metadata)),
                    field.name.clone(),
                )
            })
            .collect::<HashMap<_, _>>();
        let to_field_names = models[to_index]
            .dimensions
            .iter()
            .map(|field| {
                (
                    normalize_identifier(source_name(&field.name, &field.metadata)),
                    field.name.clone(),
                )
            })
            .collect::<HashMap<_, _>>();
        let from_columns = relationship
            .get("from_columns")
            .and_then(Value::as_array)
            .map(|values| {
                values
                    .iter()
                    .filter_map(Value::as_str)
                    .filter_map(|name| from_field_names.get(&normalize_identifier(name)).cloned())
                    .collect::<Vec<_>>()
            })
            .unwrap_or_default();
        let to_columns = relationship
            .get("to_columns")
            .and_then(Value::as_array)
            .map(|values| {
                values
                    .iter()
                    .filter_map(Value::as_str)
                    .filter_map(|name| to_field_names.get(&normalize_identifier(name)).cloned())
                    .collect::<Vec<_>>()
            })
            .unwrap_or_default();
        let target_name = models[to_index].name.clone();
        // The graph stores keys from the perspective of the one side for
        // OneToMany and OneToOne. Preserve the order of each column pair.
        let kind = relationship_type(relationship);
        let (foreign_keys, primary_keys) = if kind == RelationshipType::ManyToOne {
            (from_columns, to_columns)
        } else {
            (to_columns, from_columns)
        };
        models[from_index].relationships.push(Relationship {
            name: target_name,
            target_model: None,
            active: true,
            edge_id: Some(edge_id.to_string()),
            r#type: kind,
            foreign_key: foreign_keys.first().cloned(),
            foreign_key_columns: Some(foreign_keys),
            primary_key: primary_keys.first().cloned(),
            primary_key_columns: Some(primary_keys),
            through: None,
            through_foreign_key: None,
            through_foreign_key_columns: None,
            related_foreign_key: None,
            related_foreign_key_columns: None,
            sql: None,
            metadata: preserve_extensions(None, relationship),
        });
    }

    let mut metrics = Vec::new();
    if latest {
        for (dataset_index, dataset) in datasets.iter().enumerate() {
            let Some(dataset_name) = dataset.get("name").and_then(Value::as_str) else {
                continue;
            };
            let Some(&owner) = model_index.get(&normalize_identifier(dataset_name)) else {
                continue;
            };
            let declarations = dataset
                .get("metrics")
                .and_then(Value::as_array)
                .into_iter()
                .flatten()
                .collect::<Vec<_>>();
            let aliases = &dataset_member_names[owner];
            for (metric_index, metric) in declarations.iter().enumerate() {
                let Some(metric) = metric.as_object() else {
                    continue;
                };
                reject_unsupported_runtime_extensions(
                    metric,
                    &format!("{scope_pointer}/datasets/{dataset_index}/metrics/{metric_index}"),
                    scope_id,
                    diagnostics,
                );
                let Some(name) = metric.get("name").and_then(Value::as_str) else {
                    continue;
                };
                let pointer = format!(
                    "{scope_pointer}/datasets/{dataset_index}/metrics/{metric_index}/expression"
                );
                let dialect = selected_expression_dialect(metric.get("expression"), target)
                    .unwrap_or_default();
                let sql = lower_selected_expression(metric.get("expression"), target, converter)
                    .and_then(|sql| {
                        sql.ok_or_else(|| {
                            "No executable expression for the selected target.".to_string()
                        })
                    })
                    .and_then(|sql| {
                        bind_latest_metric_sql(
                            &sql,
                            &mut models,
                            Some(owner),
                            target,
                            &dialect,
                            draft,
                            &HashMap::new(),
                        )
                    });
                match sql {
                    Ok(sql) => {
                        let mut parsed =
                            Metric::new(format!("{}.{}", models[owner].name, aliases[name]));
                        parsed.r#type = MetricType::Derived;
                        parsed.agg = None;
                        parsed.sql = Some(sql);
                        parsed.sql_is_complete = true;
                        parsed.description = optional_string(metric, "description");
                        parsed.label = optional_string(metric, "display_name");
                        parsed.logical_data_type = optional_string(metric, "datatype");
                        parsed.metadata = preserve_extensions(
                            Some(serde_json::json!({"ossie_expression_dialect": dialect,
                            "ossie_target_dialect": target.label(), "ossie_source_name": name,
                            "ossie_dataset_metric": true, "ossie_dataset_metric_index": metric_index, "ossie_dataset_owner": models[owner].name})),
                            metric,
                        );
                        metrics.push(parsed);
                    }
                    Err(message) => diagnostics.push(diagnostic(
                        "ossie.lowering.metric_unexecutable",
                        message,
                        pointer,
                        Some(scope_id),
                    )),
                }
            }
        }
    }
    let metric_source_names = scope
        .get("metrics")
        .and_then(Value::as_array)
        .into_iter()
        .flatten()
        .filter_map(|metric| metric.get("name").and_then(Value::as_str))
        .map(str::to_string)
        .collect::<Vec<_>>();
    let metric_runtime_names = runtime_names(&metric_source_names);
    let metric_names = metric_source_names
        .iter()
        .map(|name| {
            (
                normalize_identifier(name),
                metric_runtime_names[name].clone(),
            )
        })
        .collect::<HashMap<_, _>>();
    for (metric_index, metric) in scope
        .get("metrics")
        .and_then(Value::as_array)
        .into_iter()
        .flatten()
        .enumerate()
    {
        let Some(metric) = metric.as_object() else {
            continue;
        };
        reject_unsupported_runtime_extensions(
            metric,
            &format!("{scope_pointer}/metrics/{metric_index}"),
            scope_id,
            diagnostics,
        );
        let Some(name) = metric.get("name").and_then(Value::as_str) else {
            continue;
        };
        let pointer = format!("{scope_pointer}/metrics/{metric_index}/expression");
        let (expression, compositions) = if draft {
            match compose_draft_metric(metric.get("expression"), target, &models, &metrics) {
                Ok(result) => result,
                Err(message) => {
                    diagnostics.push(diagnostic(
                        "ossie.lowering.metric_unexecutable",
                        message,
                        &pointer,
                        Some(scope_id),
                    ));
                    continue;
                }
            }
        } else {
            (metric.get("expression").cloned(), HashMap::new())
        };
        let selected = match lower_selected_expression(expression.as_ref(), target, converter) {
            Ok(selected) => selected,
            Err(message) => {
                diagnostics.push(diagnostic(
                    "ossie.lowering.expression_invalid",
                    message,
                    pointer,
                    Some(scope_id),
                ));
                continue;
            }
        };
        let Some(sql) = selected else {
            diagnostics.push(diagnostic(
                "ossie.lowering.expression_unavailable",
                format!(
                    "Metric {name:?} has no {} or ANSI_SQL expression.",
                    target.label()
                ),
                pointer,
                Some(scope_id),
            ));
            continue;
        };
        if let Err(message) = validate_scalar_sql(&sql, target) {
            diagnostics.push(diagnostic(
                "ossie.lowering.expression_invalid",
                message,
                pointer,
                Some(scope_id),
            ));
            continue;
        }
        let expression_dialect =
            selected_expression_dialect(metric.get("expression"), target).unwrap_or_default();
        let bound = if latest {
            bind_latest_metric_sql(
                &sql,
                &mut models,
                None,
                target,
                &expression_dialect,
                draft,
                &compositions,
            )
        } else {
            bind_metric_sql(&sql, &models, &metric_names, target, &expression_dialect)
        };
        let sql = match bound {
            Ok(sql) => sql,
            Err(message) => {
                diagnostics.push(diagnostic(
                    "ossie.lowering.metric_unexecutable",
                    message,
                    pointer,
                    Some(scope_id),
                ));
                continue;
            }
        };
        let mut parsed = Metric::new(&metric_runtime_names[name]);
        parsed.r#type = MetricType::Derived;
        parsed.agg = None;
        parsed.sql = Some(sql);
        parsed.sql_is_complete = true;
        parsed.description = optional_string(metric, "description");
        parsed.label = optional_string(metric, "display_name");
        parsed.metadata = preserve_extensions(
            Some(serde_json::json!({
                "ossie_expression_dialect": expression_dialect,
                "ossie_target_dialect": target.label(),
                "ossie_source_name": name,
            })),
            metric,
        );
        parsed.logical_data_type = metric
            .get("datatype")
            .and_then(Value::as_str)
            .map(str::to_string);
        metrics.push(parsed);
    }

    Some(OssieCompiledScope {
        scope_id: scope_id.to_string(),
        semantic_model_index: scope_index,
        target_dialect: target.label().to_string(),
        models,
        metrics,
    })
}

fn preserve_extensions(
    mut metadata: Option<Value>,
    declaration: &Map<String, Value>,
) -> Option<Value> {
    for key in [
        "nonportable_extensions",
        "extended_metadata",
        "display_name",
    ] {
        if let Some(value) = declaration.get(key) {
            metadata.get_or_insert_with(|| serde_json::json!({}))[format!("ossie_{key}")] =
                value.clone();
        }
    }
    metadata
}

fn classify_source(source: &str, target: OssieTarget) -> Option<(bool, Option<String>)> {
    if let Ok(expressions) =
        crate::semantic_input::dialects::parse_many(source, target.parser_dialect())
    {
        if expressions.len() != 1 {
            return None;
        }
        if matches!(
            expressions[0],
            Expression::Select(_)
                | Expression::Union(_)
                | Expression::Intersect(_)
                | Expression::Except(_)
                | Expression::Subquery(_)
                | Expression::Values(_)
        ) {
            let ast = serde_json::to_value(&expressions[0]).ok()?;
            fn empty_select(value: &Value) -> bool {
                if value.get("select").is_some_and(|select| {
                    select
                        .get("expressions")
                        .and_then(Value::as_array)
                        .is_none_or(Vec::is_empty)
                }) {
                    return true;
                }
                match value {
                    Value::Object(object) => object.values().any(empty_select),
                    Value::Array(values) => values.iter().any(empty_select),
                    _ => false,
                }
            }
            if empty_select(&ast) {
                return None;
            }
            return Some((true, None));
        }
    }
    if source.split_whitespace().next().is_some_and(|word| {
        matches!(
            word.to_ascii_uppercase().as_str(),
            "SELECT"
                | "WITH"
                | "VALUES"
                | "INSERT"
                | "UPDATE"
                | "DELETE"
                | "CREATE"
                | "DROP"
                | "ALTER"
                | "TRUNCATE"
                | "CALL"
        )
    }) {
        return None;
    }
    let parsed = crate::semantic_input::dialects::parse_many(
        &format!("SELECT * FROM {source}"),
        target.parser_dialect(),
    )
    .ok()?;
    if parsed.len() != 1 {
        return None;
    }
    let Expression::Select(select) = &parsed[0] else {
        return None;
    };
    let from = select.from.as_ref()?;
    if from.expressions.len() != 1
        || !select.joins.is_empty()
        || select.where_clause.is_some()
        || select.group_by.is_some()
        || select.having.is_some()
        || select.order_by.is_some()
        || select.limit.is_some()
        || select.offset.is_some()
        || select.qualify.is_some()
        || select.with.is_some()
    {
        return None;
    }
    let Expression::Table(table) = &from.expressions[0] else {
        return None;
    };
    if table.alias.is_some() || !table.column_aliases.is_empty() || table.name.name.is_empty() {
        return None;
    }
    let name = if table.name.quoted {
        table.name.name.clone()
    } else {
        normalize_identifier(&table.name.name)
    };
    Some((false, Some(name)))
}

#[cfg(test)]
fn source_is_query(source: &str, target: OssieTarget) -> bool {
    matches!(classify_source(source, target), Some((true, _)))
}

fn select_variant(value: Option<&Value>, target: OssieTarget) -> Option<(String, String)> {
    let value = value?.as_object()?;
    let mut exact = None;
    let mut ansi = None;
    let mut portable = value
        .get("sql")
        .and_then(Value::as_str)
        .map(|sql| (sql.to_string(), "OSSIE_SQL_2026".to_string()));
    let nonportable = value.get("nonportable_dialects");
    let variants = nonportable
        .or_else(|| value.get("dialects"))
        .and_then(Value::as_array)
        .into_iter()
        .flatten();
    for variant in variants {
        let variant = variant.as_object()?;
        let dialect = variant.get("dialect")?.as_str()?.to_ascii_uppercase();
        let expression = variant.get("expression")?.as_str()?.to_string();
        if dialect == target.label() && dialect != "ANSI_SQL" && exact.is_none() {
            exact = Some((expression.clone(), dialect.clone()));
        }
        if dialect == "ANSI_SQL" && ansi.is_none() {
            ansi = Some((expression.clone(), dialect.clone()));
        }
        if nonportable.is_none() && dialect == "OSSIE_SQL_2026" && portable.is_none() {
            portable = Some((expression, dialect));
        }
    }
    if target == OssieTarget::Spark {
        exact.or(ansi).or(portable)
    } else if nonportable.is_some() {
        // Only top-level sql is portable in the converter profile, even
        // when a nonportable variant happens to be named OSSIE_SQL_2026.
        portable.or(exact).or(ansi)
    } else {
        exact.or(portable).or(ansi)
    }
}

#[cfg(test)]
fn select_expression(value: Option<&Value>, target: OssieTarget) -> Option<String> {
    select_variant(value, target).map(|(sql, _)| sql)
}

fn selected_expression_dialect(value: Option<&Value>, target: OssieTarget) -> Option<String> {
    select_variant(value, target).map(|(_, dialect)| dialect)
}

fn lower_selected_expression(
    value: Option<&Value>,
    target: OssieTarget,
    converter: bool,
) -> std::result::Result<Option<String>, String> {
    let Some((sql, dialect)) = select_variant(value, target) else {
        return Ok(None);
    };
    if dialect == "OSSIE_SQL_2026" {
        if target == OssieTarget::Spark {
            return Err(
                "Unsupported OSSIE_SQL_2026 target SPARK; supply SPARK or ANSI_SQL.".into(),
            );
        }
        super::ossie_sql::lower_profile_sql(&sql, target.parser_dialect(), converter).map(Some)
    } else {
        Ok(Some(sql))
    }
}

fn validate_scalar_sql(sql: &str, target: OssieTarget) -> std::result::Result<(), String> {
    parse_scalar_sql(sql, target).map(|_| ())
}

fn parse_scalar_sql(sql: &str, target: OssieTarget) -> std::result::Result<Expression, String> {
    crate::semantic_input::with_semantic_stack(|| {
        parse_scalar_sql_inner(sql, target).map_err(SqlctxError::SqlParse)
    })
    .map_err(|error| error.to_string())
}

fn parse_scalar_sql_inner(
    sql: &str,
    target: OssieTarget,
) -> std::result::Result<Expression, String> {
    parse_scalar_sql_dialect(sql, target.parser_dialect(), target.label())
}

fn parse_scalar_sql_dialect(
    sql: &str,
    dialect: DialectType,
    label: &str,
) -> std::result::Result<Expression, String> {
    let wrapped = format!("SELECT {sql}");
    let mut statements = crate::semantic_input::dialects::parse_many(&wrapped, dialect)
        .map_err(|error| format!("Invalid {} SQL expression: {error}", label))?;
    if statements.len() != 1 {
        return Err("Expected exactly one scalar SQL expression.".into());
    }
    let Expression::Select(mut select) = statements.remove(0) else {
        return Err(format!("Expected one scalar {} SQL expression.", label));
    };
    let has_query_clauses = select.from.is_some()
        || !select.joins.is_empty()
        || select.where_clause.is_some()
        || select.group_by.is_some()
        || select.having.is_some()
        || select.qualify.is_some()
        || select.order_by.is_some()
        || select.limit.is_some()
        || select.offset.is_some()
        || select.with.is_some()
        || select.distinct;
    if select.expressions.len() != 1 || has_query_clauses {
        return Err(format!(
            "Expected one scalar {} SQL expression without query clauses.",
            label
        ));
    }
    let expression = select.expressions.remove(0);
    if matches!(
        expression,
        Expression::Alias(_) | Expression::Aliases(_) | Expression::Star(_)
    ) {
        return Err("Expected a scalar value without a projection alias or wildcard.".into());
    }
    let ast = serde_json::to_value(&expression).map_err(|error| error.to_string())?;
    let contains_query = ast_contains_query(&ast);
    if contains_query {
        return Err(format!(
            "Expected one scalar {} SQL expression without a nested query.",
            label
        ));
    }
    Ok(expression)
}

fn ast_contains_query(value: &Value) -> bool {
    match value {
        Value::Object(object) => {
            object.keys().any(|key| {
                matches!(
                    key.as_str(),
                    "select"
                        | "subquery"
                        | "union"
                        | "intersect"
                        | "except"
                        | "values"
                        | "insert"
                        | "update"
                        | "delete"
                        | "create"
                        | "drop"
                        | "command"
                )
            }) || object.values().any(ast_contains_query)
        }
        Value::Array(values) => values.iter().any(ast_contains_query),
        _ => false,
    }
}

fn bind_row_sql(
    sql: String,
    target: OssieTarget,
    local: Option<(&str, Option<&str>)>,
) -> std::result::Result<String, String> {
    let expression = parse_scalar_sql(&sql, target)?;
    let value = serde_json::to_value(&expression).map_err(|error| error.to_string())?;
    fn has_aggregate(value: &Value, windowed: bool) -> bool {
        // OVER protects the outer aggregate only. Its arguments, partition
        // and ordering expressions must still preserve source rows.
        if let Some(window) = value.get("window_function") {
            return has_aggregate(&window["this"], true) || has_aggregate(&window["over"], false);
        }
        if windowed {
            for key in ["filter", "within_group", "ignore_nulls", "respect_nulls"] {
                if let Some(wrapper) = value.get(key).and_then(Value::as_object) {
                    return wrapper
                        .iter()
                        .any(|(name, child)| has_aggregate(child, name == "this"));
                }
            }
        } else if crate::core::is_aggregate_ast_node(value) {
            return true;
        }
        match value {
            Value::Object(object) => object.values().any(|child| has_aggregate(child, false)),
            Value::Array(values) => values.iter().any(|child| has_aggregate(child, false)),
            _ => false,
        }
    }
    if has_aggregate(&value, false) || (local.is_some() && contains_agg(&value)) {
        return Err(
            "Ossie dataset fields are row-level expressions and cannot contain aggregates.".into(),
        );
    }
    let Some((dataset, table)) = local else {
        return Ok(sql);
    };
    let dataset = normalize_identifier(dataset);
    let changed = Cell::new(false);
    let bound = polyglot_sql::traversal::transform_all(expression, &|node| {
        let invalid = || {
            polyglot_sql::Error::Generate(
                "Field expressions must refer to columns of their source.".into(),
            )
        };
        match node {
            Expression::Star(_) | Expression::Dot(_) => Err(invalid()),
            Expression::Column(mut column) if column.table.is_some() => {
                let qualifier = column.table.take().unwrap();
                let key = if qualifier.quoted {
                    qualifier.name
                } else {
                    normalize_identifier(&qualifier.name)
                };
                if key != "SOURCE" && key != dataset && table != Some(key.as_str()) {
                    return Err(invalid());
                }
                changed.set(true);
                Ok(Expression::Column(column))
            }
            _ => Ok(node),
        }
    })
    .map_err(|error| error.to_string())?;
    if changed.get() {
        crate::semantic_input::dialects::emit(
            bound,
            target.parser_dialect(),
            target.parser_dialect(),
        )
        .map_err(|e| e.to_string())
    } else {
        Ok(sql)
    }
}

fn bind_latest_metric_sql(
    sql: &str,
    models: &mut [Model],
    owner: Option<usize>,
    target: OssieTarget,
    expression_dialect: &str,
    draft: bool,
    compositions: &HashMap<String, String>,
) -> std::result::Result<String, String> {
    fn identifier_key(value: &Value, dialect: &str) -> String {
        let name = value["name"].as_str().unwrap_or("");
        if value["quoted"].as_bool() == Some(true)
            && !matches!(dialect, "BIGQUERY" | "DATABRICKS" | "SPARK")
        {
            name.to_string()
        } else {
            normalize_identifier(name)
        }
    }
    fn identifier(name: &str) -> Value {
        serde_json::json!({"name": name, "quoted": false})
    }
    fn hidden_field(model: &mut Model, sql: String, prefix: &str) -> String {
        if let Some(field) = model
            .dimensions
            .iter()
            .find(|field| !field.public && field.sql.as_ref() == Some(&sql))
        {
            return field.name.clone();
        }
        let mut name = prefix.to_string();
        let mut index = 0;
        while model
            .dimensions
            .iter()
            .any(|field| field.name.eq_ignore_ascii_case(&name))
        {
            index += 1;
            name = format!("{prefix}_{index}");
        }
        let mut field = Dimension::new(&name);
        field.sql = Some(sql);
        field.public = false;
        field.metadata = Some(serde_json::json!({"ossie_private_input": true}));
        model.dimensions.push(field);
        name
    }
    // After inlining an AGG call the wide planner must still know the home
    // population of SUM(1), COUNT(DISTINCT 1), etc. Keep DISTINCT and FILTER
    // on the aggregate, and anchor its value argument to a non-null row slot.
    fn anchor_constant(value: &mut Value, model: &mut Model) -> std::result::Result<(), String> {
        fn has_column(value: &Value) -> bool {
            match value {
                Value::Object(fields) => {
                    fields.contains_key("column") || fields.values().any(has_column)
                }
                Value::Array(values) => values.iter().any(has_column),
                _ => false,
            }
        }
        let Some(payload) = value
            .as_object_mut()
            .and_then(|o| o.values_mut().next())
            .and_then(Value::as_object_mut)
        else {
            return Ok(());
        };
        let argument = if payload.contains_key("this") {
            payload.get_mut("this")
        } else {
            payload
                .get_mut("args")
                .and_then(Value::as_array_mut)
                .and_then(|args| args.first_mut())
        };
        let Some(argument) = argument.filter(|arg| !arg.is_null() && !has_column(arg)) else {
            return Ok(());
        };
        let input: Expression =
            serde_json::from_value(argument.clone()).map_err(|e| e.to_string())?;
        let name = hidden_field(model, "1".to_string(), "__ossie_row");
        let condition = Expression::IsNull(Box::new(polyglot_sql::expressions::IsNull {
            this: Expression::qualified_column(&model.name, name),
            not: true,
            postfix_form: false,
        }));
        *argument = serde_json::to_value(Expression::Case(Box::new(
            polyglot_sql::expressions::Case {
                operand: None,
                whens: vec![(condition, input)],
                else_: Some(Expression::null()),
                comments: vec![],
                inferred_type: None,
            },
        )))
        .map_err(|e| e.to_string())?;
        Ok(())
    }
    fn walk(
        value: &mut Value,
        models: &mut [Model],
        owner: Option<usize>,
        target: OssieTarget,
        dialect: &str,
        draft: bool,
        compositions: &HashMap<String, String>,
    ) -> std::result::Result<(), String> {
        if draft {
            if let Some(function) = agg_function(value) {
                agg_argument(function)?;
                if owner.is_some() {
                    return Err("AGG(source.measure) requires source measure-relation metadata; this importer does not support source measure relations.".into());
                }
                return Err("Unbound AGG measure reference.".into());
            }
        }
        if let Some(column) = value.get_mut("column").and_then(Value::as_object_mut) {
            if column.get("table").is_none_or(Value::is_null) {
                if let Some(sql) = column["name"]["name"]
                    .as_str()
                    .and_then(|name| compositions.get(name))
                {
                    *value = serde_json::to_value(parse_scalar_sql(sql, target)?)
                        .map_err(|error| error.to_string())?;
                    return Ok(());
                }
            }
            let field_key = identifier_key(&column["name"], dialect);
            let qualifier = column
                .get("table")
                .filter(|table| !table.is_null())
                .map(|table| identifier_key(table, dialect));
            let (index, physical) = if let Some(owner) = owner {
                if let Some(qualifier) = qualifier {
                    if !qualifier.eq_ignore_ascii_case("source") {
                        return Err("Dataset-scoped metrics reference their fields by unqualified name, or source.column.".into());
                    }
                    if models[owner].dimensions.iter().any(|field| {
                        field.public
                            && normalize_identifier(source_name(&field.name, &field.metadata))
                                == "SOURCE"
                    }) {
                        return Err("A field named source shadows access to source columns.".into());
                    }
                    (owner, true)
                } else {
                    (owner, false)
                }
            } else {
                let qualifier = qualifier.ok_or_else(|| "Model-scoped metric references must be qualified dataset.field; metrics cannot reference other metrics.".to_string())?;
                let index = models
                    .iter()
                    .position(|model| {
                        normalize_identifier(source_name(&model.name, &model.metadata)) == qualifier
                    })
                    .ok_or_else(|| format!("Unknown dataset {qualifier:?}."))?;
                (index, false)
            };
            let name = if physical {
                let mut physical = column.clone();
                physical.remove("table");
                physical.remove("db");
                physical.remove("catalog");
                let expression: Expression =
                    serde_json::from_value(serde_json::json!({"column": physical}))
                        .map_err(|error| error.to_string())?;
                let sql = polyglot_sql::generate(&expression, target.parser_dialect())
                    .map_err(|error| error.to_string())?;
                hidden_field(&mut models[index], sql, "__ossie_source")
            } else {
                models[index].dimensions.iter().find(|field| field.public && normalize_identifier(source_name(&field.name, &field.metadata)) == field_key)
                    .map(|field| field.name.clone()).ok_or_else(|| format!("Unknown declared dataset field {field_key:?}; metrics cannot reference other metrics or undeclared source columns."))?
            };
            column.insert("name".into(), identifier(&name));
            column.insert("table".into(), identifier(&models[index].name));
            return Ok(());
        }
        // Anchor COUNT(*) to the declaring dataset without borrowing the query's
        // other populations. The private constant is non-null for every row.
        if let Some(owner) = owner {
            if let Some(count) = value.get_mut("count").and_then(Value::as_object_mut) {
                if count.get("star").and_then(Value::as_bool) == Some(true) {
                    let name = hidden_field(&mut models[owner], "1".to_string(), "__ossie_row");
                    count.insert("star".into(), Value::Bool(false));
                    count.insert(
                        "this".into(),
                        serde_json::to_value(Expression::qualified_column(
                            &models[owner].name,
                            name,
                        ))
                        .map_err(|error| error.to_string())?,
                    );
                    if let Some(predicate) = count.get_mut("filter") {
                        walk(
                            predicate,
                            models,
                            Some(owner),
                            target,
                            dialect,
                            draft,
                            compositions,
                        )?;
                    }
                    return Ok(());
                }
            }
        }
        match value {
            Value::Object(fields) => {
                for child in fields.values_mut() {
                    walk(child, models, owner, target, dialect, draft, compositions)?;
                }
            }
            Value::Array(values) => {
                for child in values {
                    walk(child, models, owner, target, dialect, draft, compositions)?;
                }
            }
            _ => {}
        }
        if let Some(owner) = owner.filter(|_| crate::core::is_aggregate_ast_node(value)) {
            anchor_constant(value, &mut models[owner])?;
        }
        Ok(())
    }
    fn check_single_dataset_filters(value: &Value) -> std::result::Result<(), String> {
        fn collect_tables(node: &Value, names: &mut BTreeSet<String>) {
            if let Some(table) = node
                .get("column")
                .and_then(|col| col.get("table"))
                .and_then(|t| t.get("name"))
                .and_then(Value::as_str)
            {
                names.insert(table.to_ascii_uppercase());
            }
            match node {
                Value::Object(map) => {
                    for child in map.values() {
                        collect_tables(child, names);
                    }
                }
                Value::Array(items) => {
                    for child in items {
                        collect_tables(child, names);
                    }
                }
                _ => {}
            }
        }
        if let Some(filter) = value.get("filter").filter(|v| !v.is_null()) {
            let mut names = BTreeSet::new();
            collect_tables(value, &mut names);
            collect_tables(filter, &mut names);
            if names.len() > 1 {
                return Err(
                    "FILTER predicate and arguments must reference the same dataset.".into(),
                );
            }
        }
        match value {
            Value::Object(map) => {
                for child in map.values() {
                    check_single_dataset_filters(child)?;
                }
            }
            Value::Array(items) => {
                for child in items {
                    check_single_dataset_filters(child)?;
                }
            }
            _ => {}
        }
        Ok(())
    }
    let mut value =
        serde_json::to_value(parse_scalar_sql(sql, target)?).map_err(|error| error.to_string())?;
    // Model-level argument grain is resolved by the Layer 3 query compiler.
    // Columnless aggregate declarations remain valid Layer 1 source models.
    walk(
        &mut value,
        models,
        owner,
        target,
        expression_dialect,
        draft,
        compositions,
    )?;
    if owner.is_none() {
        check_single_dataset_filters(&value)?;
    }
    let expression = serde_json::from_value(value).map_err(|error| error.to_string())?;
    crate::semantic_input::dialects::emit(
        expression,
        target.parser_dialect(),
        target.parser_dialect(),
    )
    .map_err(|error| error.to_string())
}

fn bind_metric_sql(
    sql: &str,
    models: &[Model],
    metrics: &HashMap<String, String>,
    target: OssieTarget,
    expression_dialect: &str,
) -> std::result::Result<String, String> {
    let expression = parse_scalar_sql(sql, target)?;
    let mut value = serde_json::to_value(expression).map_err(|error| error.to_string())?;
    fn key(identifier: &Value, expression_dialect: &str) -> String {
        let name = identifier["name"].as_str().unwrap_or("");
        if identifier["quoted"].as_bool() == Some(true)
            && !matches!(expression_dialect, "BIGQUERY" | "DATABRICKS" | "SPARK")
        {
            name.to_string()
        } else {
            normalize_identifier(name)
        }
    }
    fn runtime_identifier(name: &str) -> Value {
        serde_json::json!({"name": name, "quoted": name.starts_with('"')})
    }
    fn bind(
        value: &mut Value,
        models: &[Model],
        metrics: &HashMap<String, String>,
        expression_dialect: &str,
    ) -> std::result::Result<bool, String> {
        if let Some(column) = value.get_mut("column").and_then(Value::as_object_mut) {
            let field_key = key(&column["name"], expression_dialect);
            if column.get("table").is_none_or(Value::is_null) {
                if let Some(name) = metrics.get(&field_key) {
                    if column["name"]["name"].as_str() != Some(name.as_str()) {
                        column.insert("name".into(), runtime_identifier(name));
                        return Ok(true);
                    }
                    return Ok(false);
                }
            }
            let model = if column.get("table").is_some_and(|table| !table.is_null()) {
                let table_key = key(&column["table"], expression_dialect);
                Some(
                    models
                        .iter()
                        .find(|model| {
                            normalize_identifier(source_name(&model.name, &model.metadata))
                                == table_key
                        })
                        .ok_or_else(|| {
                            format!(
                                "Unknown logical dataset in column reference {:?}.",
                                column["table"]["name"]
                            )
                        })?,
                )
            } else {
                let candidates = models
                    .iter()
                    .filter(|model| {
                        model.dimensions.iter().any(|field| {
                            normalize_identifier(source_name(&field.name, &field.metadata))
                                == field_key
                        })
                    })
                    .collect::<Vec<_>>();
                if candidates.len() == 1 {
                    Some(candidates[0])
                } else if candidates.is_empty() && models.len() == 1 {
                    Some(&models[0])
                } else {
                    None
                }
            };
            if let Some(model) = model {
                let field = model.dimensions.iter().find(|field| {
                    normalize_identifier(source_name(&field.name, &field.metadata)) == field_key
                });
                let field_name = field
                    .map(|field| field.name.as_str())
                    .unwrap_or_else(|| column["name"]["name"].as_str().unwrap_or(""));
                if column["table"]["name"].as_str() != Some(model.name.as_str())
                    || column["name"]["name"].as_str() != Some(field_name)
                {
                    let field_name = field_name.to_string();
                    column.insert("table".into(), runtime_identifier(&model.name));
                    column.insert("name".into(), runtime_identifier(&field_name));
                    return Ok(true);
                }
            }
            return Ok(false);
        }
        let mut changed = false;
        match value {
            Value::Object(object) => {
                for child in object.values_mut() {
                    changed |= bind(child, models, metrics, expression_dialect)?;
                }
            }
            Value::Array(values) => {
                for child in values {
                    changed |= bind(child, models, metrics, expression_dialect)?;
                }
            }
            _ => {}
        }
        Ok(changed)
    }
    if !bind(&mut value, models, metrics, expression_dialect)? {
        return Ok(sql.to_string());
    }
    let expression: Expression =
        serde_json::from_value(value).map_err(|error| error.to_string())?;
    polyglot_sql::generate(&expression, target.parser_dialect()).map_err(|error| error.to_string())
}

fn duplicate_names(
    values: &[Value],
    pointer: &str,
    code: &str,
    scope: Option<&str>,
    diagnostics: &mut Vec<OssieDiagnostic>,
) {
    let mut first = BTreeMap::new();
    for (index, value) in values.iter().enumerate() {
        let Some(name) = value
            .as_object()
            .and_then(|value| value.get("name"))
            .and_then(Value::as_str)
        else {
            continue;
        };
        if !identifier_syntax_valid(name) {
            diagnostics.push(diagnostic("ossie.semantic.identifier.invalid", "Expected an ANSI regular identifier or a non-empty double-quoted identifier with doubled interior quotes.", format!("{pointer}/{index}/name"), scope));
        }
        if identifier_length(name) > 128 {
            diagnostics.push(diagnostic(
                "ossie.semantic.identifier.length_exceeded",
                "Ossie identifiers are limited to 128 decoded characters.",
                format!("{pointer}/{index}/name"),
                scope,
            ));
        }
        if let Some(first_index) = first.insert(normalize_identifier(name), index) {
            diagnostics.push(diagnostic(
                code,
                format!("Duplicate name {name:?}; first declared at index {first_index}."),
                format!("{pointer}/{index}/name"),
                scope,
            ));
        }
    }
}

fn normalize_identifier(identifier: &str) -> String {
    if identifier.len() >= 2 && identifier.starts_with('"') && identifier.ends_with('"') {
        identifier[1..identifier.len() - 1].replace("\"\"", "\"")
    } else {
        identifier.to_uppercase()
    }
}

fn identifier_length(identifier: &str) -> usize {
    if identifier.starts_with('"') && identifier.ends_with('"') && identifier.len() >= 2 {
        normalize_identifier(identifier).chars().count()
    } else {
        identifier.chars().count()
    }
}

fn identifier_syntax_valid(identifier: &str) -> bool {
    if identifier.starts_with('"') {
        if identifier.len() < 3 || !identifier.ends_with('"') {
            return false;
        }
        let mut body = identifier[1..identifier.len() - 1].chars();
        while let Some(character) = body.next() {
            if character == '\0' || character == '"' && body.next() != Some('"') {
                return false;
            }
        }
        return true;
    }
    let mut characters = identifier.chars();
    characters
        .next()
        .is_some_and(|character| character == '_' || character.is_alphabetic())
        && characters.all(|character| character == '_' || character.is_alphanumeric())
}

fn source_name<'a>(name: &'a str, metadata: &'a Option<Value>) -> &'a str {
    metadata
        .as_ref()
        .and_then(|metadata| metadata.get("ossie_source_name"))
        .and_then(Value::as_str)
        .unwrap_or(name)
}

fn is_reserved_sql_word(candidate: &str) -> bool {
    matches!(
        candidate.to_ascii_lowercase().as_str(),
        "select"
            | "from"
            | "where"
            | "true"
            | "false"
            | "null"
            | "and"
            | "or"
            | "not"
            | "case"
            | "when"
            | "then"
            | "else"
            | "end"
            | "as"
            | "order"
            | "group"
            | "by"
            | "having"
            | "limit"
            | "offset"
            | "join"
            | "inner"
            | "left"
            | "right"
            | "full"
            | "outer"
            | "cross"
            | "on"
            | "in"
            | "is"
            | "like"
            | "ilike"
            | "between"
            | "exists"
            | "source"
            | "table"
            | "values"
            | "union"
            | "intersect"
            | "except"
            | "distinct"
            | "all"
            | "with"
            | "over"
            | "partition"
            | "asc"
            | "desc"
            | "cast"
            | "create"
            | "drop"
            | "alter"
            | "insert"
            | "update"
            | "delete"
            | "set"
            | "into"
            | "using"
    )
}

fn runtime_names(names: &[String]) -> HashMap<String, String> {
    let quoted = |name: &str| name.len() >= 2 && name.starts_with('"') && name.ends_with('"');
    let candidates = names
        .iter()
        .map(|name| {
            (
                name.clone(),
                if quoted(name) {
                    normalize_identifier(name)
                } else {
                    name.clone()
                },
            )
        })
        .collect::<HashMap<_, _>>();
    let mut counts = HashMap::new();
    for candidate in candidates.values() {
        *counts
            .entry(candidate.to_ascii_lowercase())
            .or_insert(0usize) += 1;
    }
    let mut used = candidates
        .values()
        .map(|candidate| candidate.to_ascii_lowercase())
        .collect::<BTreeSet<_>>();
    let mut ordered = names.to_vec();
    ordered.sort();
    let mut result = HashMap::new();
    for name in ordered {
        let candidate = &candidates[&name];
        let mut characters = candidate.chars();
        let safe = characters
            .next()
            .is_some_and(|character| character.is_ascii_alphabetic() || character == '_')
            && characters.all(|character| character.is_ascii_alphanumeric() || character == '_')
            && !is_reserved_sql_word(candidate);
        if safe && (!quoted(&name) || counts[&candidate.to_ascii_lowercase()] == 1) {
            result.insert(name, candidate.clone());
            continue;
        }
        // Stable non-security identifier fingerprint, shared with Python lowering.
        let fingerprint = name.bytes().fold(0xcbf29ce484222325u64, |hash, byte| {
            (hash ^ u64::from(byte)).wrapping_mul(0x100000001b3)
        });
        let base = format!("__ossie_{fingerprint:016x}");
        let mut candidate = base.clone();
        let mut suffix = 1;
        while used.contains(&candidate.to_ascii_lowercase()) {
            candidate = format!("{base}_{suffix}");
            suffix += 1;
        }
        used.insert(candidate.to_ascii_lowercase());
        result.insert(name, candidate);
    }
    result
}

fn normalized_strings(values: &[Value]) -> Vec<String> {
    values
        .iter()
        .filter_map(Value::as_str)
        .map(normalize_identifier)
        .collect()
}

fn normalized_column_set(values: &[Value]) -> BTreeSet<String> {
    normalized_strings(values).into_iter().collect()
}

fn reject_unknown(
    object: &Map<String, Value>,
    allowed: &[&str],
    pointer: &str,
    diagnostics: &mut Vec<OssieDiagnostic>,
    scope: Option<&str>,
) {
    for key in object.keys().filter(|key| !allowed.contains(&key.as_str())) {
        diagnostics.push(diagnostic(
            "ossie.schema.additional_properties",
            format!("Unexpected property {key:?}."),
            pointer,
            scope,
        ));
    }
    validate_metadata(object, pointer, diagnostics, scope);
}

fn validate_metadata(
    object: &Map<String, Value>,
    pointer: &str,
    diagnostics: &mut Vec<OssieDiagnostic>,
    scope: Option<&str>,
) {
    for name in ["description", "label"] {
        if object.get(name).is_some_and(|value| !value.is_string()) {
            diagnostics.push(diagnostic(
                "ossie.schema.type",
                format!("{name} must be a string."),
                format!("{pointer}/{name}"),
                scope,
            ));
        }
    }
    if let Some(context) = object.get("ai_context") {
        if let Some(context) = context.as_object() {
            if context
                .get("instructions")
                .is_some_and(|value| !value.is_string())
            {
                diagnostics.push(diagnostic(
                    "ossie.schema.type",
                    "AI instructions must be a string.",
                    format!("{pointer}/ai_context/instructions"),
                    scope,
                ));
            }
            for name in ["synonyms", "examples"] {
                if let Some(values) = context.get(name) {
                    if !values
                        .as_array()
                        .is_some_and(|values| values.iter().all(Value::is_string))
                    {
                        diagnostics.push(diagnostic(
                            "ossie.schema.type",
                            format!("AI {name} must be an array of strings."),
                            format!("{pointer}/ai_context/{name}"),
                            scope,
                        ));
                    }
                }
            }
        } else if !context.is_string() {
            diagnostics.push(diagnostic(
                "ossie.schema.type",
                "ai_context must be a string or object.",
                format!("{pointer}/ai_context"),
                scope,
            ));
        }
    }
    if let Some(extensions) =
        optional_array(object, "custom_extensions", pointer, diagnostics, scope)
    {
        for (index, extension) in extensions.iter().enumerate() {
            let extension_pointer = format!("{pointer}/custom_extensions/{index}");
            if let Some(extension) =
                require_object(extension, &extension_pointer, diagnostics, scope)
            {
                for key in extension
                    .keys()
                    .filter(|key| !matches!(key.as_str(), "vendor_name" | "data"))
                {
                    diagnostics.push(diagnostic(
                        "ossie.schema.additional_properties",
                        format!("Unexpected extension property {key:?}."),
                        &extension_pointer,
                        scope,
                    ));
                }
                for key in ["vendor_name", "data"] {
                    match extension.get(key) {
                        None => diagnostics.push(diagnostic(
                            "ossie.schema.required",
                            format!("Required extension property {key:?} is missing."),
                            &extension_pointer,
                            scope,
                        )),
                        Some(value) if !value.is_string() => diagnostics.push(diagnostic(
                            "ossie.schema.type",
                            format!("Extension {key} must be a string."),
                            format!("{extension_pointer}/{key}"),
                            scope,
                        )),
                        _ => {}
                    }
                }
            }
        }
    }
}

fn require_object<'a>(
    value: &'a Value,
    pointer: &str,
    diagnostics: &mut Vec<OssieDiagnostic>,
    scope: Option<&str>,
) -> Option<&'a Map<String, Value>> {
    match value.as_object() {
        Some(value) => Some(value),
        None => {
            diagnostics.push(diagnostic(
                "ossie.schema.type",
                "Expected an object.",
                pointer,
                scope,
            ));
            None
        }
    }
}

fn required_array<'a>(
    object: &'a Map<String, Value>,
    key: &str,
    pointer: &str,
    diagnostics: &mut Vec<OssieDiagnostic>,
    scope: Option<&str>,
) -> Option<&'a Vec<Value>> {
    let Some(value) = object.get(key) else {
        diagnostics.push(diagnostic(
            "ossie.schema.required",
            format!("Required property {key:?} is missing."),
            pointer,
            scope,
        ));
        return None;
    };
    match value.as_array() {
        Some(value) => Some(value),
        None => {
            diagnostics.push(diagnostic(
                "ossie.schema.type",
                format!("Property {key:?} must be an array."),
                format!("{pointer}/{key}"),
                scope,
            ));
            None
        }
    }
}

fn optional_array<'a>(
    object: &'a Map<String, Value>,
    key: &str,
    pointer: &str,
    diagnostics: &mut Vec<OssieDiagnostic>,
    scope: Option<&str>,
) -> Option<&'a Vec<Value>> {
    let value = object.get(key)?;
    match value.as_array() {
        Some(value) => Some(value),
        None => {
            diagnostics.push(diagnostic(
                "ossie.schema.type",
                format!("Property {key:?} must be an array."),
                format!("{pointer}/{key}"),
                scope,
            ));
            None
        }
    }
}

fn required_string<'a>(
    object: &'a Map<String, Value>,
    key: &str,
    pointer: &str,
    diagnostics: &mut Vec<OssieDiagnostic>,
    scope: Option<&str>,
) -> Option<&'a str> {
    let Some(value) = object.get(key) else {
        diagnostics.push(diagnostic(
            "ossie.schema.required",
            format!("Required property {key:?} is missing."),
            pointer,
            scope,
        ));
        return None;
    };
    match value.as_str().filter(|value| !value.is_empty()) {
        Some(value) => {
            if matches!(key, "from" | "to") && identifier_length(value) > 128 {
                diagnostics.push(diagnostic(
                    "ossie.semantic.identifier.length_exceeded",
                    "Ossie identifiers are limited to 128 decoded characters.",
                    format!("{pointer}/{key}"),
                    scope,
                ));
            }
            Some(value)
        }
        None => {
            diagnostics.push(diagnostic(
                "ossie.schema.type",
                format!("Property {key:?} must be a non-empty string."),
                format!("{pointer}/{key}"),
                scope,
            ));
            None
        }
    }
}

fn validate_string_array(
    value: Option<&Value>,
    pointer: &str,
    diagnostics: &mut Vec<OssieDiagnostic>,
    scope: Option<&str>,
) {
    let Some(value) = value else {
        return;
    };
    let Some(values) = value.as_array() else {
        diagnostics.push(diagnostic(
            "ossie.schema.type",
            "Expected an array of strings.",
            pointer,
            scope,
        ));
        return;
    };
    for (index, value) in values.iter().enumerate() {
        if value.as_str().filter(|value| !value.is_empty()).is_none() {
            diagnostics.push(diagnostic(
                "ossie.schema.type",
                "Expected a non-empty string.",
                format!("{pointer}/{index}"),
                scope,
            ));
        }
    }
}

fn validate_nested_string_array(
    value: Option<&Value>,
    pointer: &str,
    diagnostics: &mut Vec<OssieDiagnostic>,
    scope: Option<&str>,
) {
    let Some(value) = value else {
        return;
    };
    let Some(values) = value.as_array() else {
        diagnostics.push(diagnostic(
            "ossie.schema.type",
            "Expected an array of string arrays.",
            pointer,
            scope,
        ));
        return;
    };
    for (index, value) in values.iter().enumerate() {
        validate_string_array(
            Some(value),
            &format!("{pointer}/{index}"),
            diagnostics,
            scope,
        );
    }
}

fn optional_string(object: &Map<String, Value>, key: &str) -> Option<String> {
    object.get(key).and_then(Value::as_str).map(str::to_string)
}

pub(super) fn diagnostic(
    code: impl Into<String>,
    message: impl Into<String>,
    instance_path: impl Into<String>,
    scope: Option<&str>,
) -> OssieDiagnostic {
    OssieDiagnostic {
        code: code.into(),
        severity: "error",
        message: message.into(),
        instance_path: instance_path.into(),
        scope: scope.map(str::to_string),
    }
}

pub(super) fn warning_diagnostic(
    code: impl Into<String>,
    message: impl Into<String>,
    instance_path: impl Into<String>,
    scope: Option<&str>,
) -> OssieDiagnostic {
    OssieDiagnostic {
        code: code.into(),
        severity: "warning",
        message: message.into(),
        instance_path: instance_path.into(),
        scope: scope.map(str::to_string),
    }
}

fn sort_diagnostics(diagnostics: &mut [OssieDiagnostic]) {
    diagnostics.sort_by(|left, right| {
        (&left.instance_path, &left.code, &left.scope).cmp(&(
            &right.instance_path,
            &right.code,
            &right.scope,
        ))
    });
}

fn status_error(status: &OssieStatus) -> SqlctxError {
    let payload = serde_json::to_string(status).unwrap_or_else(|_| "{}".to_string());
    SqlctxError::Validation(format!("Ossie strict handoff rejected input: {payload}"))
}

#[cfg(test)]
mod tests {
    use super::*;

    fn flat_document() -> Value {
        serde_json::json!({
            "version": "0.2.0.dev0", "name": "commerce",
            "datasets": [{"name": "Orders", "source": "SELECT 10 AS amount UNION ALL SELECT 20 AS amount",
                "fields": [{"name": "Amount", "expression": {"dialects": [{"dialect": "ANSI_SQL", "expression": "amount * 2"}]}}]}],
            "metrics": [{"name": "total", "expression": {"dialects": [{"dialect": "ANSI_SQL", "expression": "SUM(orders.amount)"}]}}]
        })
    }

    #[test]
    fn flat_expression_import_preserves_logical_complete_sql() {
        let scope = OssieForwardAdapter
            .select_scope(
                &flat_document().to_string(),
                OssieSerialization::Json,
                OssieConsumerProfile::OssieCore,
                OssieTarget::DuckDb,
                None,
            )
            .unwrap();
        assert_eq!(scope.models[0].name, "Orders");
        assert_eq!(scope.metrics[0].sql.as_deref(), Some("SUM(Orders.Amount)"));
        assert!(scope.metrics[0].sql_is_complete);
        assert!(scope.metrics[0].agg.is_none());
        assert_eq!(
            scope.metrics[0].metadata.as_ref().unwrap()["ossie_expression_dialect"],
            "ANSI_SQL"
        );
    }

    #[test]
    fn unsafe_sources_fail_inspection_and_compilation() {
        for source in [
            "DELETE FROM orders",
            "1 + 2",
            "SELECT",
            "orders; DROP TABLE orders",
            "orders AS aliased",
        ] {
            let mut document = flat_document();
            document["datasets"][0]["source"] = source.into();
            let content = document.to_string();
            let status = OssieForwardAdapter.inspect(
                &content,
                OssieSerialization::Json,
                OssieConsumerProfile::OssieCore,
            );
            assert!(!status.valid && !status.executable, "{source}: {status:?}");
            assert!(
                OssieForwardAdapter
                    .parse_catalog(
                        &content,
                        OssieSerialization::Json,
                        OssieConsumerProfile::OssieCore,
                        OssieTarget::DuckDb
                    )
                    .is_err(),
                "{source}"
            );
        }
    }

    #[test]
    fn graph_boundary_validates_complete_expressions_and_dependency_cycles() {
        for sql in [
            "STDDEV_SAMP(orders.amount)",
            "VAR_POP(orders.amount)",
            "QUANTILE_CONT(orders.amount, 0.5 ORDER BY orders.amount DESC)",
        ] {
            let mut document = flat_document();
            document["metrics"][0]["expression"]["dialects"][0]["expression"] = sql.into();
            let scope = OssieForwardAdapter
                .select_scope(
                    &document.to_string(),
                    OssieSerialization::Json,
                    OssieConsumerProfile::OssieCore,
                    OssieTarget::DuckDb,
                    None,
                )
                .unwrap();
            assert!(scope.into_graph().is_ok(), "{sql}");
        }
        for (second, valid) in [("SUM(orders.amount)", true), ("total + 1", false)] {
            let mut document = flat_document();
            document["metrics"][0]["expression"]["dialects"][0]["expression"] = "later + 1".into();
            document["metrics"].as_array_mut().unwrap().push(serde_json::json!({"name":"later", "expression":{"dialects":[{"dialect":"ANSI_SQL", "expression":second}]}}));
            let scope = OssieForwardAdapter
                .select_scope(
                    &document.to_string(),
                    OssieSerialization::Json,
                    OssieConsumerProfile::OssieCore,
                    OssieTarget::DuckDb,
                    None,
                )
                .unwrap();
            assert_eq!(scope.into_graph().is_ok(), valid, "{second}");
        }
    }

    #[test]
    fn row_aggregates_and_projection_aliases_fail_closed() {
        for expression in [
            "SUM(amount)",
            "STDDEV(amount)",
            "COUNT(*)",
            "amount AS renamed",
            "*",
            "SUM((SELECT 1))",
        ] {
            let mut document = flat_document();
            document["datasets"][0]["fields"][0]["expression"]["dialects"][0]["expression"] =
                expression.into();
            let error = OssieForwardAdapter
                .parse_catalog(
                    &document.to_string(),
                    OssieSerialization::Json,
                    OssieConsumerProfile::OssieCore,
                    OssieTarget::DuckDb,
                )
                .unwrap_err();
            assert!(
                error
                    .to_string()
                    .contains("ossie.lowering.expression_invalid"),
                "{expression}: {error}"
            );
        }
    }

    #[test]
    fn quoted_and_regular_source_names_have_distinct_runtime_bindings() {
        let mut document = flat_document();
        let mut quoted = document["datasets"][0].clone();
        quoted["name"] = "\"Orders\"".into();
        document["datasets"].as_array_mut().unwrap().push(quoted);
        document["metrics"].as_array_mut().unwrap().push(serde_json::json!({
            "name": "quoted", "expression": {"dialects": [{"dialect": "ANSI_SQL", "expression": "SUM(\"Orders\".amount)"}]}
        }));
        let scope = OssieForwardAdapter
            .select_scope(
                &document.to_string(),
                OssieSerialization::Json,
                OssieConsumerProfile::OssieCore,
                OssieTarget::DuckDb,
                None,
            )
            .unwrap();
        assert_ne!(
            scope.models[0].name.to_lowercase(),
            scope.models[1].name.to_lowercase()
        );
        assert_eq!(
            scope.models[1].metadata.as_ref().unwrap()["ossie_source_name"],
            "\"Orders\""
        );
        assert!(scope.metrics[1]
            .sql
            .as_ref()
            .unwrap()
            .contains(&scope.models[1].name));
    }

    #[test]
    fn duplicate_json_keys_and_invalid_metadata_are_rejected() {
        let duplicate = r#"{"version":"0.2.0.dev0","name":"first","name":"second","datasets":[{"name":"orders","source":"orders"}]}"#;
        let status = OssieForwardAdapter.inspect(
            duplicate,
            OssieSerialization::Json,
            OssieConsumerProfile::OssieCore,
        );
        assert!(!status.valid);
        assert_eq!(status.diagnostics[0].code, "ossie.parse.duplicate_key");
        for (name, value) in [
            ("description", serde_json::json!(42)),
            ("ai_context", serde_json::json!([])),
            (
                "custom_extensions",
                serde_json::json!([{"vendor_name":"example","data":{}}]),
            ),
        ] {
            let mut document = flat_document();
            document["datasets"][0][name] = value;
            assert!(
                !OssieForwardAdapter
                    .inspect(
                        &document.to_string(),
                        OssieSerialization::Json,
                        OssieConsumerProfile::OssieCore
                    )
                    .valid,
                "{name}"
            );
        }
    }

    #[test]
    fn yaml_merge_overrides_are_preserved_and_expansion_is_bounded() {
        let content = r#"
version: 0.2.0.dev0
name: commerce
datasets:
  - name: orders
    source: orders
    fields:
      - &field
        name: amount
        expression: {dialects: [{dialect: ANSI_SQL, expression: amount}]}
      - <<: *field
        name: other_amount
"#;
        let status = OssieForwardAdapter.inspect(
            content,
            OssieSerialization::Yaml,
            OssieConsumerProfile::OssieCore,
        );
        assert!(status.valid, "{status:?}");
        let oversized = format!("{}0{}", "[".repeat(300), "]".repeat(300));
        assert!(
            !OssieForwardAdapter
                .inspect(
                    &oversized,
                    OssieSerialization::Json,
                    OssieConsumerProfile::OssieCore
                )
                .valid
        );
    }

    #[test]
    fn current_ontology_prefixes_are_valid_but_not_executable() {
        let document = serde_json::json!({"version":"0.2.0.dev0", "name":"business",
            "prefixes":{"ex":"https://example.com/"}, "requires":[], "ontology":[{"concept":"Order", "type":"EntityType", "iri":"ex:Order"}]});
        let status = OssieForwardAdapter.inspect(
            &document.to_string(),
            OssieSerialization::Json,
            OssieConsumerProfile::OssieCore,
        );
        assert!(status.valid, "{status:?}");
        assert!(!status.executable);
        assert_eq!(
            status.profile.unwrap().schema_revision.as_deref(),
            Some(CURRENT_SCHEMA_REVISION)
        );
    }

    #[test]
    fn ontology_revision_detects_all_current_markers_without_prefixes() {
        for marker in [
            "legacy",
            "concept_iri",
            "relationship_iri",
            "embedded_model",
        ] {
            let mut document = serde_json::json!({
                "version": "0.2.0.dev0", "name": "business",
                "ontology": [{"concept": "Order", "type": "EntityType"}]
            });
            match marker {
                "concept_iri" => {
                    document["ontology"][0]["iri"] = "https://example.com/Order".into();
                }
                "relationship_iri" => {
                    document["ontology"][0]["relationships"] = serde_json::json!([{
                        "name": "related", "roles": [{"concept": "Order", "name": "other"}],
                        "verbalizes": [],
                        "iri": "https://example.com/related"
                    }]);
                }
                "embedded_model" => {
                    document["ontology_mappings"] = serde_json::json!([{
                        "semantic_model": flat_document(), "concept_mappings": []
                    }]);
                }
                _ => {}
            }
            for serialization in [OssieSerialization::Json, OssieSerialization::Yaml] {
                let content = match serialization {
                    OssieSerialization::Json => document.to_string(),
                    OssieSerialization::Yaml => serde_yaml::to_string(&document).unwrap(),
                };
                let status = OssieForwardAdapter.inspect(
                    &content,
                    serialization,
                    OssieConsumerProfile::OssieCore,
                );
                assert!(status.valid, "{marker}: {status:?}");
                assert!(!status.executable);
                assert_eq!(
                    status.profile.unwrap().schema_revision.as_deref(),
                    (marker != "legacy").then_some(CURRENT_SCHEMA_REVISION),
                    "{marker}"
                );
            }
        }
    }

    const MULTI_SCOPE: &str = r#"
version: 0.2.0.dev0
semantic_model:
  - name: commerce
    datasets:
      - name: orders
        source: analytics.orders
        primary_key: [id]
        fields:
          - name: id
            datatype: Integer
            dimension: {is_time: false}
            expression:
              dialects:
                - {dialect: ANSI_SQL, expression: id}
                - {dialect: BIGQUERY, expression: SAFE_CAST(id AS INT64)}
                - {dialect: MDX, expression: "[Orders].[Id]"}
  - name: operations
    datasets:
      - name: orders
        source: operations.orders
"#;

    #[test]
    fn profile_contracts_are_explicit() {
        let core = OssieForwardAdapter.inspect(
            "{\"version\":\"0.1.1\",\"semantic_model\":[]}",
            OssieSerialization::Json,
            OssieConsumerProfile::OssieCore,
        );
        assert!(core.valid);
        assert_eq!(core.profile.unwrap().identifier, "ossie-core:0.1.1");

        let alias = OssieForwardAdapter.inspect(
            "{\"version\":\"0.1.0\",\"semantic_model\":[]}",
            OssieSerialization::Json,
            OssieConsumerProfile::Dbt112,
        );
        assert!(alias.valid);
        let profile = alias.profile.unwrap();
        assert_eq!(profile.identifier, "dbt-1.12:0.1.0");
        assert_eq!(profile.compatibility_alias_for.as_deref(), Some("0.1.1"));

        let dbt_released = OssieForwardAdapter.inspect(
            "{\"version\":\"0.1.1\",\"semantic_model\":[]}",
            OssieSerialization::Json,
            OssieConsumerProfile::Dbt112,
        );
        assert!(dbt_released.valid, "{:?}", dbt_released.diagnostics);
        assert_eq!(dbt_released.profile.unwrap().identifier, "dbt-1.12:0.1.1");
    }

    #[test]
    fn executable_targets_cover_runtime_dialects() {
        assert_eq!(OssieTarget::parse("duckdb"), Ok(OssieTarget::DuckDb));
        assert_eq!(OssieTarget::parse("postgresql"), Ok(OssieTarget::Postgres));
        assert_eq!(OssieTarget::parse("snowflake"), Ok(OssieTarget::Snowflake));
        assert_eq!(
            OssieTarget::parse("databricks"),
            Ok(OssieTarget::Databricks)
        );
        assert_eq!(OssieTarget::parse("bigquery"), Ok(OssieTarget::BigQuery));
    }

    #[test]
    fn expression_selection_is_exact_then_ansi_for_every_runtime_target() {
        let expression = serde_json::json!({
            "dialects": [
                {"dialect": "ANSI_SQL", "expression": "ansi_value"},
                {"dialect": "SNOWFLAKE", "expression": "snowflake_value"},
                {"dialect": "DATABRICKS", "expression": "databricks_value"},
                {"dialect": "BIGQUERY", "expression": "bigquery_value"}
            ]
        });

        assert_eq!(
            select_expression(Some(&expression), OssieTarget::Snowflake).as_deref(),
            Some("snowflake_value")
        );
        assert_eq!(
            select_expression(Some(&expression), OssieTarget::Databricks).as_deref(),
            Some("databricks_value")
        );
        assert_eq!(
            select_expression(Some(&expression), OssieTarget::BigQuery).as_deref(),
            Some("bigquery_value")
        );
        assert_eq!(
            select_expression(Some(&expression), OssieTarget::DuckDb).as_deref(),
            Some("ansi_value")
        );
        assert_eq!(
            select_expression(Some(&expression), OssieTarget::Postgres).as_deref(),
            Some("ansi_value")
        );
    }

    #[test]
    fn source_classification_handles_relations_and_all_query_shapes() {
        for source in [
            "SELECT * FROM raw.orders",
            "(SELECT * FROM raw.orders)",
            "WITH recent AS (SELECT * FROM raw.orders) SELECT * FROM recent",
            "VALUES (1)",
        ] {
            assert!(source_is_query(source, OssieTarget::DuckDb), "{source}");
        }
        for source in ["analytics.orders", "\"analytics\".\"orders\""] {
            assert!(!source_is_query(source, OssieTarget::DuckDb), "{source}");
        }
    }

    #[test]
    fn regular_identifier_references_bind_to_declared_runtime_names() {
        let content = r#"
version: 0.2.0.dev0
semantic_model:
  - name: Commerce
    datasets:
      - name: Orders
        source: analytics.orders
        primary_key: [ID]
        fields:
          - name: Id
            expression: {dialects: [{dialect: ANSI_SQL, expression: id}]}
          - name: Customer_Id
            expression: {dialects: [{dialect: ANSI_SQL, expression: customer_id}]}
      - name: Customers
        source: analytics.customers
        primary_key: [id]
        fields:
          - name: ID
            expression: {dialects: [{dialect: ANSI_SQL, expression: id}]}
    relationships:
      - name: Order_Customer
        from: ORDERS
        to: customers
        from_columns: [CUSTOMER_ID]
        to_columns: [Id]
"#;
        let catalog = OssieForwardAdapter
            .parse_catalog(
                content,
                OssieSerialization::Yaml,
                OssieConsumerProfile::OssieCore,
                OssieTarget::DuckDb,
            )
            .unwrap();
        let scope = &catalog.scopes[0];
        assert_eq!(scope.models[0].primary_keys(), vec!["Id"]);
        let relationship = &scope.models[0].relationships[0];
        assert_eq!(relationship.name, "Customers");
        assert_eq!(relationship.foreign_key_columns(), vec!["Customer_Id"]);
        assert_eq!(relationship.primary_key_columns(), vec!["ID"]);
    }

    #[test]
    fn scalar_validation_rejects_query_constructs() {
        for sql in [
            "id FROM orders",
            "id WHERE active",
            "(SELECT id FROM orders)",
            "id IN (SELECT id FROM orders)",
        ] {
            assert!(
                validate_scalar_sql(sql, OssieTarget::DuckDb).is_err(),
                "{sql}"
            );
        }
        assert!(
            validate_scalar_sql("CASE WHEN active THEN id ELSE 0 END", OssieTarget::DuckDb).is_ok()
        );
    }

    #[test]
    fn scopes_remain_separate_and_selection_is_explicit() {
        let adapter = OssieForwardAdapter;
        let catalog = adapter
            .parse_catalog(
                MULTI_SCOPE,
                OssieSerialization::Yaml,
                OssieConsumerProfile::OssieCore,
                OssieTarget::BigQuery,
            )
            .unwrap();
        assert_eq!(
            catalog
                .scopes
                .iter()
                .map(|scope| scope.scope_id.as_str())
                .collect::<Vec<_>>(),
            vec!["commerce", "operations"]
        );
        assert_eq!(
            catalog.scopes[0].models[0].dimensions[0].sql.as_deref(),
            Some("SAFE_CAST(id AS INT64)")
        );
        assert_eq!(
            catalog.scopes[0].models[0].dimensions[0].declared_is_time,
            Some(false)
        );
        assert!(adapter
            .select_scope(
                MULTI_SCOPE,
                OssieSerialization::Yaml,
                OssieConsumerProfile::OssieCore,
                OssieTarget::BigQuery,
                None,
            )
            .unwrap_err()
            .to_string()
            .contains("ambiguous"));
        let operations = adapter
            .select_scope(
                MULTI_SCOPE,
                OssieSerialization::Yaml,
                OssieConsumerProfile::OssieCore,
                OssieTarget::BigQuery,
                Some("operations"),
            )
            .unwrap();
        assert_eq!(
            operations.models[0].table.as_deref(),
            Some("operations.orders")
        );
    }

    #[test]
    fn ansi_fallback_ignores_non_sql_variants() {
        let scope = OssieForwardAdapter
            .select_scope(
                MULTI_SCOPE,
                OssieSerialization::Yaml,
                OssieConsumerProfile::OssieCore,
                OssieTarget::AnsiSql,
                Some("commerce"),
            )
            .unwrap();
        assert_eq!(scope.models[0].dimensions[0].sql.as_deref(), Some("id"));
    }

    #[test]
    fn non_sql_only_expression_fails_closed() {
        let document = r#"
version: 0.2.0.dev0
semantic_model:
  - name: commerce
    datasets:
      - name: orders
        source: analytics.orders
        fields:
          - name: id
            expression:
              dialects:
                - {dialect: MDX, expression: "[Orders].[Id]"}
"#;

        let error = OssieForwardAdapter
            .select_scope(
                document,
                OssieSerialization::Yaml,
                OssieConsumerProfile::OssieCore,
                OssieTarget::BigQuery,
                Some("commerce"),
            )
            .unwrap_err();
        assert!(error
            .to_string()
            .contains("ossie.lowering.expression_unavailable"));
    }

    #[test]
    fn nonportable_dialects_validated_for_ddl_unknown_refs_and_cross_dataset_filter() {
        let doc = serde_json::json!({
            "version": "0.3.0.dev0",
            "name": "shop",
            "datasets": [
                {
                    "name": "orders",
                    "source": "orders",
                    "fields": [{"name": "amount", "expression": {"sql": "amount"}}],
                    "metrics": [{
                        "name": "bad_ddl",
                        "expression": {
                            "nonportable_dialects": [
                                {"dialect": "DUCKDB", "expression": "SUM(amount); DROP TABLE orders"}
                            ]
                        }
                    }]
                }
            ]
        });
        let status = OssieForwardAdapter.inspect(
            &doc.to_string(),
            OssieSerialization::Json,
            OssieConsumerProfile::OssieCore,
        );
        assert!(!status.valid, "{status:?}");

        let cross_filter = serde_json::json!({
            "version": "0.3.0.dev0",
            "name": "shop",
            "datasets": [
                {
                    "name": "orders",
                    "source": "orders",
                    "fields": [{"name": "amount", "expression": {"sql": "amount"}}]
                },
                {
                    "name": "customers",
                    "source": "customers",
                    "fields": [{"name": "vip", "expression": {"sql": "vip"}}]
                }
            ],
            "metrics": [{
                "name": "cross_filtered",
                "expression": {
                    "nonportable_dialects": [
                        {"dialect": "DUCKDB", "expression": "SUM(orders.amount) FILTER (WHERE customers.vip)"}
                    ]
                }
            }]
        });
        let status = OssieForwardAdapter.inspect(
            &cross_filter.to_string(),
            OssieSerialization::Json,
            OssieConsumerProfile::OssieCore,
        );
        assert!(!status.valid, "{status:?}");
    }

    #[test]
    fn sqlctx_runtime_extension_fails_closed_during_lowering() {
        let doc = r#"
version: 0.2.0.dev0
semantic_model:
  - name: secured
    custom_extensions:
      - vendor_name: SQLCTX
        data: '{"format":"sqlctx.runtime","version":1,"graph":{}}'
    datasets:
      - name: orders
        source: analytics.orders
        fields:
          - name: id
            expression: {dialects: [{dialect: ANSI_SQL, expression: id}]}
"#;
        let err = OssieForwardAdapter
            .parse_catalog(
                doc,
                OssieSerialization::Yaml,
                OssieConsumerProfile::OssieCore,
                OssieTarget::DuckDb,
            )
            .unwrap_err()
            .to_string();
        assert!(
            err.contains("ossie.lowering.unsupported_runtime_extension"),
            "{err}"
        );
    }

    #[test]
    fn runtime_names_mangles_sql_reserved_keywords_and_preserves_profile_revision() {
        let names = runtime_names(&[
            "\"select\"".into(),
            "\"true\"".into(),
            "\"source\"".into(),
            "amount".into(),
        ]);
        assert!(names["\"select\""].starts_with("__ossie_"), "{names:?}");
        assert!(names["\"true\""].starts_with("__ossie_"), "{names:?}");
        assert!(names["\"source\""].starts_with("__ossie_"), "{names:?}");
        assert_eq!(names["amount"], "amount");

        let flat = serde_json::json!({
            "version": "0.3.0.dev0",
            "name": "shop",
            "datasets": [{
                "name": "orders",
                "source": "orders",
                "fields": [{"name": "id", "expression": {"sql": "id"}}]
            }]
        });
        let status = OssieForwardAdapter.inspect(
            &flat.to_string(),
            OssieSerialization::Json,
            OssieConsumerProfile::OssieCore,
        );
        assert!(status.valid, "{status:?}");
        let profile = status.profile.unwrap();
        assert!(
            profile.identifier.contains('@'),
            "expected @revision in profile.identifier, got {}",
            profile.identifier
        );
    }

    #[test]
    fn agg_function_unwraps_parenthesized_agg_calls() {
        let wrapped = serde_json::json!({
            "paren": {
                "this": {
                    "function": {"name": "AGG", "args": [{"column": {"table": {"name": "orders"}, "name": {"name": "rev"}}}]}
                }
            }
        });
        assert!(agg_function(&wrapped).is_some());
    }
}
