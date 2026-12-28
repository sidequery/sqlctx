//! Model inheritance support
//!
//! Allows models to extend other models, inheriting dimensions, metrics,
//! relationships, segments, and pre-aggregations. Child values override parent values.

use std::collections::{HashMap, HashSet};

use crate::core::model::{Metric, Model};
use crate::error::{Result, SqlctxError};
use serde_json::Value;

/// Resolve a single metric namespace in declaration order. Work on sparse
/// definitions so an omitted field inherits and an explicit null clears it.
pub(crate) fn resolve_metric_declarations(metrics: &mut [Value]) -> Result<()> {
    let mut indices = HashMap::new();
    for (index, metric) in metrics.iter().enumerate() {
        let name = metric["name"]
            .as_str()
            .ok_or_else(|| SqlctxError::Validation("metric payload item missing 'name'".into()))?;
        if indices.insert(name.to_owned(), index).is_some() {
            return Err(SqlctxError::Validation(format!(
                "Duplicate metric '{name}' in inheritance payload"
            )));
        }
    }
    for index in 0..metrics.len() {
        let mut current = index;
        let mut chain = Vec::new();
        let mut pending = HashSet::new();
        while !metrics[current]["extends"].is_null() {
            let name = metrics[current]["name"].as_str().unwrap();
            if !pending.insert(current) {
                return Err(SqlctxError::Validation(format!(
                    "Circular inheritance detected for metric '{name}'"
                )));
            }
            let parent = metrics[current]["extends"].as_str().ok_or_else(|| {
                SqlctxError::Validation(format!("Metric '{name}' requires a parent metric name"))
            })?;
            chain.push(current);
            current = *indices.get(parent).ok_or_else(|| {
                SqlctxError::Validation(format!(
                    "Native metric '{name}' extends unknown metric '{parent}'"
                ))
            })?;
        }
        for child in chain.into_iter().rev() {
            let mut merged = metrics[current].as_object().unwrap().clone();
            let overrides = metrics[child].as_object_mut().unwrap();
            overrides.remove("extends");
            merged.remove("extends");
            for field in ["filters", "drill_fields"] {
                if let Some(values) = overrides.remove(field).filter(|v| !v.is_null()) {
                    let extra = values.as_array().ok_or_else(|| {
                        SqlctxError::Validation(format!("Metric {field} must be an array"))
                    })?;
                    if let Some(items) = merged.get_mut(field).and_then(Value::as_array_mut) {
                        items.extend_from_slice(extra);
                    } else {
                        merged.insert(field.into(), values);
                    }
                }
            }
            merged.append(overrides);
            metrics[child] = Value::Object(merged);
            current = child;
        }
    }
    Ok(())
}

/// Native SQL/YAML parsers have already normalized aggregate shorthand. Only
/// merge after files and parent models have supplied all sibling definitions.
pub(crate) fn resolve_native_metrics(metrics: &mut [Metric]) -> Result<()> {
    if !metrics.iter().any(|metric| metric.extends.is_some()) {
        return Ok(());
    }
    let mut declarations = Vec::with_capacity(metrics.len());
    for metric in metrics.iter() {
        let mut value =
            serde_json::to_value(metric).map_err(|e| SqlctxError::Validation(e.to_string()))?;
        if metric.extends.is_some() {
            let fields = value.as_object_mut().unwrap();
            fields.retain(|_, value| !value.is_null());
            if metric.public {
                fields.remove("public");
            }
            if metric.agg.is_none()
                && matches!(
                    metric.r#type,
                    super::MetricType::Simple | super::MetricType::Derived
                )
            {
                fields.remove("type");
            }
        }
        declarations.push(value);
    }
    resolve_metric_declarations(&mut declarations)?;
    for (metric, resolved) in metrics.iter_mut().zip(declarations) {
        if metric.extends.is_some() {
            *metric = serde_json::from_value(resolved)
                .map_err(|e| SqlctxError::Validation(e.to_string()))?;
        }
    }
    Ok(())
}

/// Merge a child model with its parent.
///
/// Child inherits all fields from parent, with child values taking precedence.
/// List fields (dimensions, metrics, relationships, segments, pre-aggregations) are merged by name,
/// with child items overriding parent items of the same name.
pub fn merge_model(child: &Model, parent: &Model) -> Model {
    // Source kinds are alternatives. In particular, inherited SQL must not
    // shadow a physical table explicitly selected by the child.
    let source = if child.table.is_some() || child.sql.is_some() || child.source_uri.is_some() {
        child
    } else {
        parent
    };
    let extends = child.extends.clone();
    let child_primary_key_columns = if child.primary_key_columns.is_empty() {
        vec![child.primary_key.clone()]
    } else {
        child.primary_key_columns.clone()
    };
    let parent_primary_key_columns = if parent.primary_key_columns.is_empty() {
        vec![parent.primary_key.clone()]
    } else {
        parent.primary_key_columns.clone()
    };
    let child_overrides_primary_key = child_primary_key_columns.len() > 1
        || child_primary_key_columns
            .first()
            .map(|value| value.as_str())
            != Some("id");
    let primary_key_columns = if child_overrides_primary_key {
        child_primary_key_columns
    } else {
        parent_primary_key_columns
    };
    let primary_key = primary_key_columns
        .first()
        .cloned()
        .unwrap_or_else(|| "id".to_string());
    let unique_keys = child
        .unique_keys
        .clone()
        .or_else(|| parent.unique_keys.clone());
    let description = child
        .description
        .clone()
        .or_else(|| parent.description.clone());
    let label = child.label.clone().or_else(|| parent.label.clone());
    let metadata = child.metadata.clone().or_else(|| parent.metadata.clone());
    let meta = child.meta.clone().or_else(|| parent.meta.clone());
    let default_time_dimension = child
        .default_time_dimension
        .clone()
        .or_else(|| parent.default_time_dimension.clone());
    let default_grain = child
        .default_grain
        .clone()
        .or_else(|| parent.default_grain.clone());

    fn merge_named<T: Clone>(parent: &[T], child: &[T], name_of: impl Fn(&T) -> &str) -> Vec<T> {
        let mut items = Vec::with_capacity(parent.len() + child.len());
        let mut positions = HashMap::new();
        for item in parent.iter().chain(child.iter()) {
            let name = name_of(item);
            if let Some(&pos) = positions.get(name) {
                items[pos] = item.clone();
            } else {
                positions.insert(name.to_owned(), items.len());
                items.push(item.clone());
            }
        }
        items
    }

    let dimensions = merge_named(&parent.dimensions, &child.dimensions, |d| &d.name);
    let metrics = merge_named(&parent.metrics, &child.metrics, |m| &m.name);
    let relationships = merge_named(&parent.relationships, &child.relationships, |r| &r.name);
    let segments = merge_named(&parent.segments, &child.segments, |s| &s.name);
    let pre_aggregations = merge_named(&parent.pre_aggregations, &child.pre_aggregations, |p| {
        &p.name
    });
    let inherited_fields = |parent: &[String], child: &[String]| {
        let mut seen = HashSet::new();
        parent
            .iter()
            .chain(child)
            .filter(|name| seen.insert(*name))
            .cloned()
            .collect()
    };

    let visibility_rank = |value: Option<&str>| match value {
        Some("private") => 2u8,
        Some("internal") => 1u8,
        _ => 0u8,
    };
    let visibility = if visibility_rank(child.visibility.as_deref())
        > visibility_rank(parent.visibility.as_deref())
    {
        child.visibility.clone()
    } else {
        parent
            .visibility
            .clone()
            .or_else(|| child.visibility.clone())
    };
    let security = match (&parent.security, &child.security) {
        (None, None) => None,
        (Some(p), None) => Some(p.clone()),
        (None, Some(c)) => Some(c.clone()),
        (Some(p), Some(c)) => Some(crate::semantic_input::inheritance::merge_security_policies(
            p, c,
        )),
    };

    Model {
        name: child.name.clone(),
        table: source.table.clone(),
        sql: source.sql.clone(),
        source_uri: source.source_uri.clone(),
        extends,
        primary_key,
        primary_key_columns,
        unique_keys,
        dimensions,
        metrics,
        relationships,
        segments,
        required_filters: inherited_fields(&parent.required_filters, &child.required_filters),
        required_filters_or_groups: inherited_fields(
            &parent.required_filters_or_groups,
            &child.required_filters_or_groups,
        ),
        visibility,
        security,
        invariant_filters: inherited_fields(&parent.invariant_filters, &child.invariant_filters),
        pre_aggregations,
        default_time_dimension,
        default_grain,
        label,
        description,
        metadata,
        meta,
    }
}

/// Resolve inheritance for all models.
///
/// Models with `extends` field are merged with their parent models.
/// Handles transitive inheritance (A extends B extends C).
/// Detects circular inheritance.
pub fn resolve_model_inheritance(
    models: HashMap<String, Model>,
    extends_map: &HashMap<String, String>,
) -> Result<HashMap<String, Model>> {
    let mut resolved: HashMap<String, Model> = HashMap::new();
    let mut in_progress: HashSet<String> = HashSet::new();

    fn resolve(
        name: &str,
        models: &HashMap<String, Model>,
        extends_map: &HashMap<String, String>,
        resolved: &mut HashMap<String, Model>,
        in_progress: &mut HashSet<String>,
    ) -> Result<Model> {
        // Already resolved
        if let Some(model) = resolved.get(name) {
            return Ok(model.clone());
        }

        // Check for circular inheritance
        if in_progress.contains(name) {
            return Err(SqlctxError::Validation(format!(
                "Circular inheritance detected for model '{name}'"
            )));
        }

        // Get the model
        let model = models
            .get(name)
            .ok_or_else(|| SqlctxError::Validation(format!("Model '{name}' not found")))?;

        // If no inheritance, just return as-is
        let parent_name = match extends_map.get(name) {
            Some(parent) => parent,
            None => {
                resolved.insert(name.to_string(), model.clone());
                return Ok(model.clone());
            }
        };

        // Resolve parent first
        in_progress.insert(name.to_string());
        let parent = resolve(parent_name, models, extends_map, resolved, in_progress)?;
        in_progress.remove(name);

        // Merge child with parent
        let merged = merge_model(model, &parent);
        resolved.insert(name.to_string(), merged.clone());
        Ok(merged)
    }

    // Resolve all models
    let names: Vec<_> = models.keys().cloned().collect();
    for name in names {
        resolve(&name, &models, extends_map, &mut resolved, &mut in_progress)?;
    }

    for model in resolved.values_mut() {
        resolve_native_metrics(&mut model.metrics)?;
    }
    Ok(resolved)
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::core::{Dimension, Metric};

    #[test]
    fn test_merge_model_basic() {
        let parent = Model::new("base", "id")
            .with_table("base_table")
            .with_dimension(Dimension::categorical("status"))
            .with_metric(Metric::sum("revenue", "amount"));

        let child = Model::new("child", "id")
            .with_dimension(Dimension::categorical("category"))
            .with_metric(Metric::count("order_count"));

        let merged = merge_model(&child, &parent);

        assert_eq!(merged.name, "child");
        assert_eq!(merged.table, Some("base_table".to_string()));
        assert_eq!(merged.dimensions.len(), 2); // status + category
        assert_eq!(merged.metrics.len(), 2); // revenue + order_count
    }

    #[test]
    fn child_table_supersedes_parent_query() {
        let mut parent = Model::new("base", "id");
        parent.sql = Some("SELECT * FROM base_table".into());
        let child = Model::new("child", "id").with_table("child_table");
        let merged = merge_model(&child, &parent);
        assert_eq!(merged.table.as_deref(), Some("child_table"));
        assert_eq!(merged.sql, None);
    }

    #[test]
    fn test_merge_model_override() {
        let parent = Model::new("base", "id")
            .with_table("base_table")
            .with_metric(Metric::sum("revenue", "amount"));

        let child = Model::new("child", "id")
            .with_table("child_table")
            .with_metric(Metric::sum("revenue", "total_amount")); // Override

        let merged = merge_model(&child, &parent);

        assert_eq!(merged.table, Some("child_table".to_string()));
        // Child's metric should override parent's
        let revenue = merged.metrics.iter().find(|m| m.name == "revenue").unwrap();
        assert_eq!(revenue.sql, Some("total_amount".to_string()));
    }

    #[test]
    fn test_resolve_inheritance() {
        let mut models = HashMap::new();
        models.insert(
            "base".to_string(),
            Model::new("base", "id")
                .with_table("base_table")
                .with_dimension(Dimension::categorical("status")),
        );
        models.insert(
            "child".to_string(),
            Model::new("child", "id").with_metric(Metric::count("order_count")),
        );

        let mut extends_map = HashMap::new();
        extends_map.insert("child".to_string(), "base".to_string());

        let resolved = resolve_model_inheritance(models, &extends_map).unwrap();

        let child = resolved.get("child").unwrap();
        assert_eq!(child.table, Some("base_table".to_string()));
        assert_eq!(child.dimensions.len(), 1);
        assert_eq!(child.metrics.len(), 1);
    }

    #[test]
    fn test_circular_inheritance_detected() {
        let mut models = HashMap::new();
        models.insert("a".to_string(), Model::new("a", "id"));
        models.insert("b".to_string(), Model::new("b", "id"));

        let mut extends_map = HashMap::new();
        extends_map.insert("a".to_string(), "b".to_string());
        extends_map.insert("b".to_string(), "a".to_string());

        let result = resolve_model_inheritance(models, &extends_map);
        assert!(result.is_err());
        assert!(result.unwrap_err().to_string().contains("Circular"));
    }

    #[test]
    fn test_merge_preserves_child_security_visibility_and_deterministic_order() {
        use crate::core::policy::{AccessRule, SecurityPolicy};

        let mut base = Model::new("base", "id")
            .with_table("orders")
            .with_dimension(Dimension::categorical("alpha"))
            .with_dimension(Dimension::categorical("beta"));
        base.visibility = Some("internal".to_string());
        base.security = Some(SecurityPolicy {
            access: AccessRule::Expression("user.org == 'acme'".into()),
            row_filters: vec!["org_id = 1".into()],
        });

        let mut child = Model::new("child", "id")
            .with_dimension(Dimension::categorical("beta").with_sql("beta_v2"))
            .with_dimension(Dimension::categorical("gamma"));
        child.visibility = Some("public".to_string());
        child.security = Some(SecurityPolicy {
            access: AccessRule::Expression("user.tier == 'pro'".into()),
            row_filters: vec!["tier = 'pro'".into()],
        });

        let merged = merge_model(&child, &base);
        assert_eq!(merged.visibility.as_deref(), Some("internal"));
        let sec = merged.security.as_ref().expect("merged security");
        assert_eq!(
            sec.access,
            AccessRule::Expression("(user.org == 'acme') and (user.tier == 'pro')".into())
        );
        assert_eq!(sec.row_filters, vec!["org_id = 1", "tier = 'pro'"]);
        let dim_names: Vec<&str> = merged.dimensions.iter().map(|d| d.name.as_str()).collect();
        assert_eq!(dim_names, vec!["alpha", "beta", "gamma"]);
        assert_eq!(merged.dimensions[1].sql.as_deref(), Some("beta_v2"));
    }
}
