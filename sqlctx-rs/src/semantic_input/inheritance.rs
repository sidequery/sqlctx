//! Resolve raw declarations before projecting away policy and importer fields.

use std::collections::{HashMap, HashSet};

use serde_json::{Map, Value};

use super::{invalid, object, DESCRIPTIVE_FIELDS};
use crate::error::Result;

pub(super) fn resolve(models: &[Value], query_scoped: bool) -> Result<Vec<Value>> {
    let mut declarations = HashMap::new();
    let mut names = Vec::new();
    for (index, model) in models.iter().enumerate() {
        let path = format!("models[{index}]");
        let mut raw = object(model.clone(), &path)?;
        let name = raw
            .get("name")
            .and_then(Value::as_str)
            .ok_or_else(|| invalid(&path, "model requires a name"))?
            .to_owned();
        super::required_filters::normalize(&mut raw, &name)?;
        if declarations.insert(name.clone(), raw).is_some() {
            return Err(invalid(&path, format!("duplicate model '{name}'")));
        }
        names.push(name);
    }
    if query_scoped {
        // Imported catalogs may include unattached, sourceless templates.
        // They cannot supply rows or be used as a source of inherited fields.
        // Never skip a parent of a concrete model or a cycle.
        let parents: HashSet<_> = declarations
            .values()
            .filter_map(|model| model.get("extends")?.as_str().map(str::to_owned))
            .collect();
        for name in &names {
            let model = &declarations[name];
            let Some(parent) = model.get("extends").and_then(Value::as_str) else {
                continue;
            };
            let has_source = ["table", "sql", "source_uri"].iter().any(|key| {
                model
                    .get(*key)
                    .and_then(Value::as_str)
                    .is_some_and(|s| !s.is_empty())
            });
            if !has_source && !parents.contains(name) && !declarations.contains_key(parent) {
                declarations.get_mut(name).unwrap().remove("extends");
            }
        }
    }
    let mut resolved = HashMap::new();
    let mut visiting = HashSet::new();
    for name in &names {
        resolve_model(name, &declarations, &mut resolved, &mut visiting)?;
    }
    Ok(names
        .into_iter()
        .map(|name| Value::Object(resolved.remove(&name).unwrap()))
        .collect())
}

fn resolve_model(
    name: &str,
    declarations: &HashMap<String, Map<String, Value>>,
    resolved: &mut HashMap<String, Map<String, Value>>,
    visiting: &mut HashSet<String>,
) -> Result<Map<String, Value>> {
    if let Some(model) = resolved.get(name) {
        return Ok(model.clone());
    }
    let path = format!("models.{name}.extends");
    let mut child = declarations
        .get(name)
        .cloned()
        .ok_or_else(|| invalid(&path, format!("unknown parent model '{name}'")))?;
    if !visiting.insert(name.to_owned()) {
        return Err(invalid(&path, "circular model inheritance"));
    }
    let model = match child.remove("extends") {
        None | Some(Value::Null) => child,
        Some(Value::String(parent)) => {
            let parent = resolve_model(&parent, declarations, resolved, visiting)?;
            merge(child, parent, name)?
        }
        Some(_) => return Err(invalid(&path, "expected a parent model name")),
    };
    visiting.remove(name);
    resolved.insert(name.to_owned(), model.clone());
    Ok(model)
}

fn visibility_rank(value: Option<&str>) -> u8 {
    match value {
        Some("private") => 2,
        Some("internal") => 1,
        _ => 0,
    }
}

fn strip_mustache(expr: &str) -> &str {
    let trimmed = expr.trim();
    if trimmed.starts_with("{{") && trimmed.ends_with("}}") {
        trimmed[2..trimmed.len() - 2].trim()
    } else {
        trimmed
    }
}

fn merge_security_json(
    parent: Option<Value>,
    child: Option<Value>,
    name: &str,
) -> Result<Option<Value>> {
    let parent = parent.filter(|v| !v.is_null());
    let child = child.filter(|v| !v.is_null());
    match (parent, child) {
        (None, None) => Ok(None),
        (Some(p), None) => Ok(Some(p)),
        (None, Some(c)) => Ok(Some(c)),
        (Some(p), Some(c)) => {
            let path = format!("models.{name}.security");
            let p_policy: crate::core::SecurityPolicy =
                serde_json::from_value(p).map_err(|error| invalid(&path, error))?;
            let c_policy: crate::core::SecurityPolicy =
                serde_json::from_value(c).map_err(|error| invalid(&path, error))?;
            let merged = merge_security_policies(&p_policy, &c_policy);
            serde_json::to_value(merged)
                .map(Some)
                .map_err(|error| invalid(&path, error))
        }
    }
}

pub(crate) fn merge_security_policies(
    parent: &crate::core::SecurityPolicy,
    child: &crate::core::SecurityPolicy,
) -> crate::core::SecurityPolicy {
    use crate::core::AccessRule;
    let access = match (&parent.access, &child.access) {
        (AccessRule::Bool(false), _) | (_, AccessRule::Bool(false)) => AccessRule::Bool(false),
        (AccessRule::Bool(true), other) | (other, AccessRule::Bool(true)) => other.clone(),
        (AccessRule::Expression(p), AccessRule::Expression(c)) => {
            let p_expr = strip_mustache(p);
            let c_expr = strip_mustache(c);
            if p_expr == c_expr {
                AccessRule::Expression(p.clone())
            } else {
                AccessRule::Expression(format!("({p_expr}) and ({c_expr})"))
            }
        }
    };
    let mut seen = HashSet::new();
    let row_filters = parent
        .row_filters
        .iter()
        .chain(&child.row_filters)
        .filter(|filter| seen.insert((*filter).clone()))
        .cloned()
        .collect();
    crate::core::SecurityPolicy {
        access,
        row_filters,
    }
}

fn merge(
    mut child: Map<String, Value>,
    mut parent: Map<String, Value>,
    name: &str,
) -> Result<Map<String, Value>> {
    // Named collections override by name; invariant and required filters accumulate.
    for field in [
        "dimensions",
        "metrics",
        "relationships",
        "segments",
        "pre_aggregations",
        "invariant_filters",
        "required_filters",
        "required_filters_or_groups",
    ] {
        let path = format!("models.{name}.{field}");
        let mut items = Vec::<Value>::new();
        let mut positions = HashMap::<String, usize>::new();
        for value in [parent.remove(field), child.remove(field)]
            .into_iter()
            .flatten()
            .filter(|value| !value.is_null())
        {
            let entries = value
                .as_array()
                .ok_or_else(|| invalid(&path, "expected an array"))?;
            for entry in entries {
                if matches!(
                    field,
                    "invariant_filters" | "required_filters" | "required_filters_or_groups"
                ) {
                    items.push(entry.clone());
                    continue;
                }
                let item_name = entry
                    .get("name")
                    .and_then(Value::as_str)
                    .ok_or_else(|| invalid(&path, "collection item requires a name"))?;
                if let Some(position) = positions.get(item_name) {
                    items[*position] = entry.clone();
                } else {
                    positions.insert(item_name.to_owned(), items.len());
                    items.push(entry.clone());
                }
            }
        }
        parent.insert(field.to_owned(), Value::Array(items));
    }
    // Combine parent and child security conjunctively so child cannot weaken
    // parent policies and extending an unrestricted parent preserves child RLS.
    let parent_security = parent.remove("security");
    let child_security = child.remove("security");
    if let Some(merged_security) = merge_security_json(parent_security, child_security, name)? {
        parent.insert("security".into(), merged_security);
    }
    // Propagate the stricter of parent and child visibility.
    let parent_vis = parent.remove("visibility");
    let child_vis = child.remove("visibility");
    let merged_vis = match (
        parent_vis.as_ref().and_then(Value::as_str),
        child_vis.as_ref().and_then(Value::as_str),
    ) {
        (p, c) if visibility_rank(c) > visibility_rank(p) => child_vis,
        (Some(_), _) => parent_vis,
        (None, Some(_)) => child_vis,
        _ => parent_vis.or(child_vis),
    };
    if let Some(vis) = merged_vis.filter(|v| !v.is_null()) {
        parent.insert("visibility".into(), vis);
    }
    // A replacement source supersedes all parent source kinds. A lone
    // explicit null still clears only its corresponding inherited field.
    let sources = ["table", "sql", "source_uri"];
    if sources
        .iter()
        .any(|key| child.get(*key).is_some_and(|value| !value.is_null()))
    {
        for key in sources {
            parent.remove(key);
        }
    }
    for field in [
        "name",
        "table",
        "sql",
        "source_uri",
        "description",
        "primary_key",
        "unique_keys",
        "default_time_dimension",
        "default_grain",
        "freshness",
        "metadata",
        "auto_dimensions",
        "schema_exposure",
        "meta",
        "dax",
        "expression_language",
    ] {
        if let Some(value) = child.remove(field) {
            if !value.is_null() || matches!(field, "table" | "sql" | "source_uri" | "primary_key") {
                parent.insert(field.to_owned(), value);
            }
        }
    }
    // Preserve governance/descriptive fields from child when non-null, and
    // preserve unexpected child fields so the normal decoder still rejects them.
    for (field, value) in child {
        if DESCRIPTIVE_FIELDS.contains(&field.as_str()) {
            if !value.is_null() {
                parent.insert(field, value);
            }
        } else {
            parent.insert(field, value);
        }
    }
    Ok(parent)
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    #[test]
    fn inheritance_is_transitive_and_keeps_parent_policy_and_named_order() {
        let models = vec![
            json!({"name":"leaf", "extends":"child", "invariant_filters":["amount < 100"]}),
            json!({"name":"base", "table":"sales", "primary_key":"id",
                "security":{"row_filters":["tenant = 1"]},
                "invariant_filters":["not deleted"],
                "dimensions":[{"name":"id"},{"name":"amount","sql":"raw_amount"}]}),
            json!({"name":"child", "extends":"base", "primary_key":null,
                "security":null, "invariant_filters":["amount > 10"],
                "dimensions":[{"name":"amount","sql":"net_amount"},{"name":"region"}]}),
        ];
        let output = resolve(&models, false).unwrap();
        let leaf = &output[0];
        assert_eq!(leaf["name"], "leaf");
        assert_eq!(leaf["table"], "sales");
        assert!(leaf["primary_key"].is_null());
        assert_eq!(leaf["security"], models[1]["security"]);
        assert_eq!(
            leaf["invariant_filters"],
            json!(["not deleted", "amount > 10", "amount < 100"])
        );
        assert_eq!(
            leaf["dimensions"],
            json!([{"name":"id"},{"name":"amount","sql":"net_amount"},{"name":"region"}])
        );
        assert!(leaf.get("extends").is_none());
    }

    #[test]
    fn invalid_inheritance_fails_with_validation_errors() {
        for models in [
            vec![json!({"name":"a", "extends":"missing"})],
            vec![
                json!({"name":"a", "extends":"b"}),
                json!({"name":"b", "extends":"a"}),
            ],
            vec![json!({"name":"a", "extends":5})],
            vec![json!({"name":"a"}), json!({"name":"a"})],
        ] {
            assert!(matches!(
                resolve(&models, false),
                Err(crate::error::SqlctxError::ValidationIssue { .. })
            ));
        }
    }

    #[test]
    fn scoped_imports_never_guess_missing_parent_fields() {
        let models = vec![json!({"name":"a", "extends":"missing"})];
        let scoped = resolve(&models, true).unwrap();
        assert!(scoped[0].get("table").is_none());
        assert!(resolve(
            &[json!({"name":"b", "extends":"b", "table":"orders"})],
            true
        )
        .is_err());
        let child = json!({"name":"child","extends":"a","table":"child_table"});
        assert!(resolve(&[models[0].clone(), child], true).is_err());
    }

    #[test]
    fn child_security_visibility_and_governance_are_preserved_and_combined() {
        let models = vec![
            json!({
                "name": "base",
                "table": "sales",
                "visibility": "public",
                "dimensions": [{"name": "id"}]
            }),
            json!({
                "name": "restricted_child",
                "extends": "base",
                "visibility": "private",
                "security": {
                    "access": "user.role == 'analyst'",
                    "row_filters": ["tenant_id = {{ user.tenant }}"]
                },
                "expression_language": "dax",
                "owner": "data-eng",
                "dimensions": null
            }),
            json!({
                "name": "grandchild",
                "extends": "restricted_child",
                "visibility": "public",
                "security": {
                    "access": "user.region == 'US'",
                    "row_filters": ["region = 'US'"]
                }
            }),
        ];
        let output = resolve(&models, false).unwrap();
        let child = &output[1];
        assert_eq!(child["visibility"], "private");
        assert_eq!(child["security"]["access"], "user.role == 'analyst'");
        assert_eq!(
            child["security"]["row_filters"],
            json!(["tenant_id = {{ user.tenant }}"])
        );
        assert_eq!(child["expression_language"], "dax");
        assert_eq!(child["owner"], "data-eng");
        assert_eq!(child["dimensions"], json!([{"name": "id"}]));

        let grandchild = &output[2];
        // Child cannot weaken parent visibility or policy.
        assert_eq!(grandchild["visibility"], "private");
        assert_eq!(
            grandchild["security"]["access"],
            "(user.role == 'analyst') and (user.region == 'US')"
        );
        assert_eq!(
            grandchild["security"]["row_filters"],
            json!(["tenant_id = {{ user.tenant }}", "region = 'US'"])
        );
    }
}
