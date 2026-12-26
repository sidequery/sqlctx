//! Caller-supplied filters are checked before adding security policies, model
//! invariants, metric predicates or implicit grouping.

use std::collections::{BTreeSet, HashMap, HashSet};

use polyglot_sql::expressions::{Column, Expression, Literal, Select};
use serde_json::{Map, Value};

use super::invalid;
use super::policies::{outer_columns, Population};
use crate::core::{parse_semantic_expression, DimensionType, Model, SemanticGraph};
use crate::error::{Result, SqlctxError};
use crate::sql::SemanticQuery;

pub(crate) fn active(graph: &SemanticGraph) -> bool {
    graph.models().any(|model| {
        !model.required_filters.is_empty() || !model.required_filters_or_groups.is_empty()
    })
}

pub(crate) fn local_name<'a>(name: &str, key: &str, reference: &'a str) -> Result<&'a str> {
    let field = reference
        .strip_prefix(&format!("{name}."))
        .unwrap_or(reference);
    if field.is_empty()
        || field.starts_with(|c: char| c.is_ascii_digit())
        || !field.chars().all(|c| c.is_ascii_alphanumeric() || c == '_')
    {
        return Err(SqlctxError::Validation(format!(
            "{key} must name fields on {name}: '{reference}'"
        )));
    }
    Ok(field)
}

/// Store local names before inheritance so parent obligations apply to the child.
pub(super) fn normalize(raw: &mut Map<String, Value>, name: &str) -> Result<()> {
    for key in ["required_filters", "required_filters_or_groups"] {
        let Some(value) = raw.get_mut(key) else {
            continue;
        };
        let fields = value
            .as_array_mut()
            .ok_or_else(|| invalid(key, "expected an array"))?;
        for value in fields {
            let reference = value
                .as_str()
                .ok_or_else(|| invalid(key, "expected a field name"))?;
            *value = Value::String(local_name(name, key, reference)?.to_owned());
        }
    }
    Ok(())
}

fn field_name<'a>(model: &Model, name: &'a str) -> &'a str {
    if let Some((base, _)) = name.rsplit_once("__") {
        if model.get_dimension(name).is_none()
            && model
                .get_dimension(base)
                .is_some_and(|dim| dim.r#type == DimensionType::Time)
        {
            return base;
        }
    }
    name
}

#[derive(Default)]
struct Scope {
    aliases: HashMap<String, String>,
    filtered: Vec<Column>,
    grouped: Vec<Column>,
}

impl Scope {
    fn owner<'a>(&'a self, graph: &SemanticGraph, column: &'a Column) -> Option<&'a str> {
        let table = &column.table.as_ref()?.name;
        let owner = self.aliases.get(table).unwrap_or(table);
        Some(if graph.get_model(owner).is_none() {
            owner.strip_suffix("_cte").unwrap_or(owner)
        } else {
            owner
        })
    }

    fn references(
        &self,
        graph: &SemanticGraph,
        models: &BTreeSet<String>,
        columns: &[Column],
    ) -> HashSet<String> {
        columns
            .iter()
            .filter_map(|column| {
                let field = &column.name.name;
                let owner = match self.owner(graph, column) {
                    Some(owner) => owner,
                    None => {
                        // An unqualified name only counts if it binds unambiguously.
                        let mut candidates = models.iter().filter(|name| {
                            graph.get_model(name).is_some_and(|model| {
                                model.get_dimension(field_name(model, field)).is_some()
                                    || model.get_metric(field).is_some()
                            })
                        });
                        let owner = candidates.next()?;
                        if candidates.next().is_some() {
                            return None;
                        }
                        owner
                    }
                };
                Some(format!(
                    "{owner}.{}",
                    field_name(graph.get_model(owner)?, field)
                ))
            })
            .collect()
    }

    fn enforce(
        &self,
        graph: &SemanticGraph,
        mut models: BTreeSet<String>,
        anchor: Option<&str>,
    ) -> Result<()> {
        let context = models.iter().cloned().collect();
        let paths = match graph.population_paths(&context, anchor) {
            Ok(paths) => paths,
            // A disconnected query still has to meet the obligations of
            // each participating component before the planner checks joins.
            Err(SqlctxError::NoJoinPath { .. }) => {
                let mut paths = Vec::new();
                for from in &models {
                    for to in &models {
                        if let Ok(path) =
                            graph.find_join_path_with_context(from, to, Some(&context))
                        {
                            paths.push(path);
                        }
                    }
                }
                paths
            }
            Err(error) => return Err(error),
        };
        for path in paths {
            for step in path.steps {
                models.insert(step.from_model);
                models.insert(step.to_model);
            }
        }
        let filtered = self.references(graph, &models, &self.filtered);
        let grouped = self.references(graph, &models, &self.grouped);
        for instance in models {
            let Some(model) = graph.get_model(&instance) else {
                continue;
            };
            for field in &model.required_filters {
                let reference = format!("{instance}.{}", field_name(model, field));
                if !filtered.contains(&reference) {
                    return Err(SqlctxError::Validation(format!(
                        "a query on {instance} must filter {reference}"
                    )));
                }
            }
            for field in &model.required_filters_or_groups {
                let reference = format!("{instance}.{}", field_name(model, field));
                if !filtered.contains(&reference) && !grouped.contains(&reference) {
                    return Err(SqlctxError::Validation(format!(
                        "a query on {instance} must filter or group by {reference}"
                    )));
                }
            }
        }
        Ok(())
    }
}

pub(crate) fn validate(
    graph: &SemanticGraph,
    query: &SemanticQuery,
    segment_filters: Vec<String>,
) -> Result<()> {
    let mut population = Population::new(graph);
    let mut scope = Scope::default();
    if let Some(base) = &query.consumption_base_model {
        population.add_model(base);
    }
    for metric in &query.metrics {
        population.metric(metric, None)?;
    }
    for dimension in &query.dimensions {
        population.field(dimension)?;
        if !query.ungrouped {
            scope
                .grouped
                .extend(outer_columns(parse_semantic_expression(dimension)?)?);
        }
    }
    for reference in &query.segments {
        if let Some((owner, _)) = reference.split_once('.') {
            population.add_model(owner);
        }
    }
    for filter in query.filters.iter().chain(&segment_filters) {
        let cols = outer_columns(parse_semantic_expression(filter)?)?;
        for column in &cols {
            population.column(column, None)?;
        }
        scope.filtered.extend(cols);
    }
    for order in &query.order_by {
        for column in super::policies::order_columns(order, query)? {
            population.column(&column, None)?;
        }
    }
    scope.enforce(
        graph,
        population.models,
        query.consumption_base_model.as_deref(),
    )
}

fn contains_aggregate(expression: &Expression) -> bool {
    use polyglot_sql::traversal::ExpressionWalk;
    expression.dfs().any(|node| {
        matches!(
            node,
            Expression::AggregateFunction(_)
                | Expression::Sum(_)
                | Expression::Avg(_)
                | Expression::Count(_)
                | Expression::Min(_)
                | Expression::Max(_)
                | Expression::Stddev(_)
                | Expression::StddevPop(_)
                | Expression::StddevSamp(_)
                | Expression::Variance(_)
                | Expression::Median(_)
                | Expression::Quantile(_)
                | Expression::ApproxDistinct(_)
                | Expression::ApproxQuantile(_)
        )
    })
}

/// Called once per semantic SELECT by the rewriter's scope walker. CTEs,
/// derived tables and scalar subqueries each have independent obligations.
pub(crate) fn validate_select(graph: &SemanticGraph, select: &Select) -> Result<()> {
    let mut scope = Scope::default();
    let mut population = Population::new(graph);
    for source in select
        .from
        .iter()
        .flat_map(|from| &from.expressions)
        .chain(select.joins.iter().map(|join| &join.this))
    {
        if let Expression::Table(table) = source {
            let name = &table.name.name;
            if graph.get_model(name).is_some() {
                population.add_model(name);
                let alias = table.alias.as_ref().unwrap_or(&table.name);
                scope.aliases.insert(alias.name.clone(), name.clone());
            }
        }
    }
    for column in outer_columns(Expression::Select(Box::new(select.clone())))? {
        let field = &column.name.name;
        let owner = scope.owner(graph, &column);
        let reference = owner.map_or_else(|| field.clone(), |name| format!("{name}.{field}"));
        if graph.get_metric(&reference).is_some() {
            population.metric(&reference, None)?;
        } else if let Some(owner) = owner {
            population.add_model(owner);
            population.metric(&reference, None)?;
            population.field(&reference)?;
        } else {
            for model in scope.aliases.values() {
                if let Some(definition) = graph.get_model(model) {
                    if definition.get_metric(field).is_some() {
                        population.metric(field, Some(model))?;
                    }
                    if definition
                        .get_dimension(field_name(definition, field))
                        .is_some()
                    {
                        population.field(&format!("{model}.{field}"))?;
                    }
                }
            }
        }
    }
    if let Some(predicate) = &select.where_clause {
        scope.filtered = outer_columns(predicate.this.clone())?;
    }
    for group in select.group_by.iter().flat_map(|group| &group.expressions) {
        let expression = match group {
            Expression::Literal(value) => match value.as_ref() {
                Literal::Number(number) => number
                    .parse::<usize>()
                    .ok()
                    .and_then(|ordinal| ordinal.checked_sub(1))
                    .and_then(|index| select.expressions.get(index))
                    .map(|item| match item {
                        Expression::Alias(alias) => &alias.this,
                        other => other,
                    }),
                _ => None,
            },
            Expression::Column(column) if column.table.is_none() => {
                // Match binding.rs precedence: a source dimension takes precedence
                // over a SELECT alias of the same name.
                let is_source_dimension = scope.aliases.values().any(|model| {
                    graph.get_model(model).is_some_and(|definition| {
                        definition
                            .get_dimension(field_name(definition, &column.name.name))
                            .is_some()
                    })
                });
                if is_source_dimension {
                    None
                } else {
                    select.expressions.iter().find_map(|item| match item {
                        Expression::Alias(alias) if alias.alias.name == column.name.name => {
                            Some(&alias.this)
                        }
                        _ => None,
                    })
                }
            }
            _ => None,
        };
        let resolved = expression.unwrap_or(group);
        if !contains_aggregate(resolved) {
            scope.grouped.extend(outer_columns(resolved.clone())?);
        }
    }
    scope.enforce(graph, population.models, None)
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::core::{Dimension, Metric, Model, Relationship, RelationshipType};
    use crate::SemanticQuery;

    fn graph_with_required_filter() -> SemanticGraph {
        let mut graph = SemanticGraph::new();
        let mut accounts = Model::new("accounts", "id")
            .with_table("accounts")
            .with_dimension(Dimension::categorical("tier"))
            .with_metric(Metric::sum("balance", "amount"));
        accounts.required_filters = vec!["tier".into()];

        let mut orders = Model::new("orders", "id")
            .with_table("orders")
            .with_dimension(Dimension::categorical("status"))
            .with_dimension(Dimension::categorical("account_tier").with_sql("accounts.tier"))
            .with_metric(Metric::sum("revenue", "amount"))
            .with_relationship(Relationship::new("accounts").with_keys("account_id", "id"));
        orders.required_filters_or_groups = vec!["status".into()];
        orders.relationships[0].r#type = RelationshipType::ManyToOne;

        graph.add_model(accounts).unwrap();
        graph.add_model(orders).unwrap();
        graph
    }

    #[test]
    fn order_by_and_filter_metric_dependencies_trigger_required_filters() {
        let graph = graph_with_required_filter();
        // order_by references accounts.balance without filtering accounts.tier
        let query = SemanticQuery::new()
            .with_metrics(vec!["orders.revenue".into()])
            .with_filters(vec!["orders.status = 'paid'".into()])
            .with_order_by(vec!["accounts.balance DESC".into()]);
        assert!(validate(&graph, &query, Vec::new()).is_err());

        // filter references accounts.balance without filtering accounts.tier
        let filter_query = SemanticQuery::new()
            .with_metrics(vec!["orders.revenue".into()])
            .with_filters(vec![
                "orders.status = 'paid'".into(),
                "accounts.balance > 10".into(),
            ]);
        assert!(validate(&graph, &filter_query, Vec::new()).is_err());
    }

    #[test]
    fn validate_select_checks_cross_model_dim_and_group_by_alias_precedence() {
        let graph = graph_with_required_filter();
        // Cross-model dimension SQL pulls in accounts (requiring accounts.tier)
        let select_cross = crate::semantic_input::dialects::parse(
            "SELECT orders.account_tier FROM orders WHERE orders.status = 'paid' GROUP BY orders.account_tier",
            polyglot_sql::DialectType::DuckDB,
        )
        .unwrap();
        let polyglot_sql::Expression::Select(select_cross) = select_cross else {
            panic!("expected select");
        };
        assert!(validate_select(&graph, &select_cross).is_err());

        // Aggregate aliased as `status` must NOT satisfy required_filters_or_groups via GROUP BY 1
        let select_agg = crate::semantic_input::dialects::parse(
            "SELECT COUNT(id) AS status FROM orders GROUP BY 1",
            polyglot_sql::DialectType::DuckDB,
        )
        .unwrap();
        let polyglot_sql::Expression::Select(select_agg) = select_agg else {
            panic!("expected select");
        };
        assert!(validate_select(&graph, &select_agg).is_err());
    }
}
