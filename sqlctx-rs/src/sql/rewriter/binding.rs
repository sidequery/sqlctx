//! Bind semantic fields before evaluating the user's scalar SQL expressions.
//!
//! The structured planner owns aggregate populations, fanout and policies. SQL
//! expressions operate on its result; aggregating the physical join here would
//! give a different answer when a relationship multiplies rows.

use super::*;
use crate::core::{Dimension, Metric};
use crate::sql::SqlGenerator;
use polyglot_sql::expressions::{Column, Literal, Where};
use polyglot_sql::traversal::ExpressionWalk;

/// Visit the serialized Polyglot AST in preorder, including typed functions.
/// Returning a replacement stops descent into that node, preserving SQL scopes
/// and preventing already-bound expressions from being bound a second time.
pub(crate) fn transform_nodes(
    expression: Expression,
    replace: &mut impl FnMut(&Expression) -> Result<Option<Expression>>,
) -> Result<Expression> {
    fn visit(
        value: &mut serde_json::Value,
        replace: &mut impl FnMut(&Expression) -> Result<Option<Expression>>,
    ) -> Result<()> {
        if value.as_object().is_some_and(|fields| fields.len() == 1) {
            if let Ok(expression) = serde_json::from_value::<Expression>(value.clone()) {
                if let Some(replacement) = replace(&expression)? {
                    *value = serde_json::to_value(replacement)
                        .map_err(|error| SqlctxError::SqlGeneration(error.to_string()))?;
                    return Ok(());
                }
            }
        }
        match value {
            serde_json::Value::Object(fields) => {
                for child in fields.values_mut() {
                    visit(child, replace)?;
                }
            }
            serde_json::Value::Array(children) => {
                for child in children {
                    visit(child, replace)?;
                }
            }
            _ => {}
        }
        Ok(())
    }
    let mut value = serde_json::to_value(expression)
        .map_err(|error| SqlctxError::SqlGeneration(error.to_string()))?;
    visit(&mut value, replace)?;
    serde_json::from_value(value).map_err(|error| SqlctxError::SqlGeneration(error.to_string()))
}

fn expression_sql(expression: &Expression) -> Result<String> {
    polyglot_generate(expression, DialectType::DuckDB)
        .map_err(|error| SqlctxError::SqlGeneration(error.to_string()))
}

// Implicit dimensions name a physical column. Quote the whole name in the
// binding dialect before applying a requested or declared time grain.
fn dimension_input_sql(dimension: &Dimension, granularity: Option<&str>) -> String {
    if dimension.sql.is_some() {
        return dimension.sql_with_granularity(granularity);
    }
    dimension
        .clone()
        .with_sql(SqlGenerator::quote_canonical_identifier(&dimension.name))
        .sql_with_granularity(granularity)
}

fn aggregate_name(expression: &Expression) -> Option<String> {
    match expression {
        Expression::AggregateFunction(function) => return Some(function.name.to_ascii_lowercase()),
        // Polyglot represents DuckDB LIST as a scalar function unless it
        // contains DISTINCT, ORDER BY or FILTER. It always aggregates rows.
        Expression::Function(function) if function.name.eq_ignore_ascii_case("list") => {
            return Some("list".into())
        }
        Expression::WithinGroup(within) => return aggregate_name(&within.this),
        Expression::Filter(filter) => return aggregate_name(&filter.this),
        _ => {}
    }
    let value = serde_json::to_value(expression).ok()?;
    let name = value.as_object()?.keys().next()?.as_str();
    matches!(
        name,
        "count"
            | "sum"
            | "avg"
            | "min"
            | "max"
            | "median"
            | "mode"
            | "stddev"
            | "stddev_pop"
            | "stddev_samp"
            | "variance"
            | "var_pop"
            | "var_samp"
            | "aggregate_function"
            | "group_concat"
            | "string_agg"
            | "list_agg"
            | "array_agg"
            | "count_if"
            | "sum_if"
            | "first"
            | "last"
            | "any_value"
            | "approx_distinct"
            | "approx_count_distinct"
            | "approx_percentile"
            | "percentile"
            | "logical_and"
            | "logical_or"
            | "skewness"
            | "array_concat_agg"
            | "array_unique_agg"
            | "bool_xor_agg"
            | "bitwise_and_agg"
            | "bitwise_or_agg"
            | "bitwise_xor_agg"
            | "percentile_cont"
            | "percentile_disc"
            | "quantile"
            | "approx_quantile"
            | "approx_quantiles"
            | "json_array_agg"
            | "json_object_agg"
    )
    .then(|| name.to_string())
}

// Keep the public column names of unaliased aggregates in sync with the
// Python rewriter, including synonyms that share a SQLGlot expression type.
fn aggregate_alias(name: String) -> Identifier {
    Identifier::new(match name.as_str() {
        "list" | "array_agg" => "arrayagg".into(),
        "arg_max" | "max_by" => "argmax".into(),
        "arg_min" | "min_by" => "argmin".into(),
        "approx_count_distinct" | "approx_distinct" => "approxdistinct".into(),
        "bool_and" => "logicaland".into(),
        "bool_or" => "logicalor".into(),
        "var_pop" => "variancepop".into(),
        "var_samp" => "variance".into(),
        "quantile_cont" => "percentilecont".into(),
        "quantile_disc" => "percentiledisc".into(),
        "string_agg" | "list_agg" | "group_concat" => "groupconcat".into(),
        _ => name.replace('_', ""),
    })
}

fn projected_field<'a>(
    name: &str,
    references: impl Iterator<Item = &'a String>,
) -> Result<Option<&'a String>> {
    let mut matches = references.filter(|reference| {
        reference
            .rsplit_once('.')
            .is_some_and(|(_, field)| field == name)
    });
    let first = matches.next();
    if matches.next().is_some() {
        return Err(SqlctxError::Validation(format!(
            "Field '{name}' is ambiguous; use a qualified semantic field"
        )));
    }
    Ok(first)
}

fn projection_source(projection: &Expression) -> &Expression {
    match projection {
        Expression::Alias(alias) => &alias.this,
        node => node,
    }
}

// Simple semantic SELECTs require explicit dimensions. Expression queries
// also allow keys that repeat the original projection by position or alias.
fn resolve_group_expression<'a>(
    expression: &'a Expression,
    projections: Option<&'a [Expression]>,
    base: Option<&crate::core::Model>,
) -> Result<&'a Expression> {
    if let Some(projections) = projections {
        if let Some(Literal::Number(number)) = crate::core::literal(expression) {
            return number
                .parse::<usize>()
                .ok()
                .and_then(|index| index.checked_sub(1))
                .and_then(|index| projections.get(index))
                .map(projection_source)
                .ok_or_else(|| {
                    SqlctxError::Validation("GROUP BY position is outside the SELECT list".into())
                });
        }
        if let Expression::Column(column) = expression {
            // Unlike ORDER BY, a GROUP BY name prefers the source
            // dimension when a SELECT alias has the same name.
            if column.table.is_none()
                && !base.is_some_and(|model| model.get_dimension(&column.name.name).is_some())
            {
                for projection in projections {
                    if let Expression::Alias(alias) = projection {
                        if alias.alias.name == column.name.name {
                            return Ok(&alias.this);
                        }
                    }
                }
            }
        } else {
            let key = expression_sql(expression)?;
            for source in projections.iter().map(projection_source) {
                if expression_sql(source)? == key {
                    return Ok(source);
                }
            }
        }
    }
    if matches!(expression, Expression::Column(_)) {
        return Ok(expression);
    }
    Err(SqlctxError::Validation(
        "GROUP BY is only supported when it repeats selected semantic dimensions exactly".into(),
    ))
}

struct Bindings {
    graph: SemanticGraph,
    query: SemanticQuery,
    sources: Vec<(String, String)>,
    base: Option<String>,
    references: HashMap<String, String>,
    group_keys: HashMap<String, String>,
    aggregate_inputs: Vec<String>,
    next_metric: usize,
    strict_fields: bool,
    secured_subquery: bool,
}

impl Bindings {
    /// Expand before binding so an excluded dimension cannot affect the grain
    /// and REPLACE expressions follow ordinary dependency and policy checks.
    fn expand_stars(&self, select: &mut Select) -> Result<()> {
        if !has_star_projection(&select.expressions) {
            return Ok(());
        }
        let mut expanded = Vec::new();
        for projection in std::mem::take(&mut select.expressions) {
            let Expression::Star(star) = projection else {
                expanded.push(projection);
                continue;
            };
            let owner = match &star.table {
                Some(table) => {
                    resolve_model_ref(&table.name, &self.sources)
                        .ok_or_else(|| {
                            SqlctxError::Validation(format!("Unknown star source '{table}'"))
                        })?
                        .0
                }
                None => self.base.as_deref().ok_or_else(|| {
                    SqlctxError::Validation("SELECT * is not supported with FROM metrics".into())
                })?,
            };
            if star.ilike.is_some() {
                return Err(SqlctxError::Validation(
                    "Semantic stars do not support ILIKE".into(),
                ));
            }
            let model = self.graph.get_model(owner).expect("bound semantic source");
            let names: Vec<_> = model
                .dimensions
                .iter()
                .map(|d| &d.name)
                .chain(model.metrics.iter().map(|m| &m.name))
                .collect();
            let mut fields: HashMap<_, _> = names
                .iter()
                .map(|name| {
                    (
                        name.to_ascii_lowercase(),
                        Expression::qualified_column(owner, name.as_str()),
                    )
                })
                .collect();
            if fields.len() != names.len() {
                return Err(SqlctxError::Validation(format!(
                    "Ambiguous star fields on '{owner}'"
                )));
            }
            let invalid = |name: &str| {
                SqlctxError::Validation(format!(
                    "Unknown, excluded or duplicate star field '{name}' on '{owner}'"
                ))
            };
            for name in star.except.iter().flatten() {
                fields
                    .remove(&name.name.to_ascii_lowercase())
                    .ok_or_else(|| invalid(&name.name))?;
            }
            let mut replaced = HashSet::new();
            for replacement in star.replace.iter().flatten() {
                let key = replacement.alias.name.to_ascii_lowercase();
                let target = fields.get_mut(&key).ok_or_else(|| invalid(&key))?;
                if !replaced.insert(key) {
                    return Err(invalid(&replacement.alias.name));
                }
                *target = Expression::Alias(Box::new(replacement.clone()));
            }
            let mut renamed = HashSet::new();
            for (old, new) in star.rename.iter().flatten() {
                let key = old.name.to_ascii_lowercase();
                let target = fields.get_mut(&key).ok_or_else(|| invalid(&key))?;
                if !renamed.insert(key) {
                    return Err(invalid(&old.name));
                }
                *target = Expression::Alias(Box::new(polyglot_sql::expressions::Alias::new(
                    projection_source(target).clone(),
                    new.clone(),
                )));
            }
            if fields.is_empty() {
                return Err(SqlctxError::Validation(
                    "Star excludes all semantic fields".into(),
                ));
            }
            expanded.extend(
                names
                    .into_iter()
                    .filter_map(|name| fields.remove(&name.to_ascii_lowercase())),
            );
        }
        select.expressions = expanded;
        Ok(())
    }

    fn unknown_field(&self, reference: &str) -> SqlctxError {
        if self.secured_subquery {
            SqlctxError::Security(format!(
                "Cannot authorize semantic subquery: field '{reference}' is not declared"
            ))
        } else {
            SqlctxError::Validation(format!("Field '{reference}' not found"))
        }
    }

    fn resolve(&self, column: &Column) -> Result<String> {
        let name = &column.name.name;
        if let Some(table) = &column.table {
            let model = resolve_model_ref(&table.name, &self.sources)
                .map_or(table.name.as_str(), |(model, _)| model);
            return Ok(format!("{model}.{name}"));
        }
        if let Some(base) = &self.base {
            return Ok(format!("{base}.{name}"));
        }
        if self.graph.get_metric(name).is_some() {
            return Ok(name.clone());
        }
        Err(SqlctxError::Validation(format!(
            "Column '{name}' must be fully qualified when using FROM metrics"
        )))
    }

    fn add_reference(&mut self, reference: String) -> Result<Expression> {
        if let Some(alias) = self.references.get(&reference) {
            return Ok(Expression::qualified_column(
                "__semantic_query",
                alias.clone(),
            ));
        }
        let metric = if let Some((owner, field)) = reference.split_once('.') {
            let model = self
                .graph
                .get_model(owner)
                .ok_or_else(|| SqlctxError::Validation(format!("Model '{owner}' not found")))?;
            if model.get_metric(field).is_some() || self.graph.get_metric(&reference).is_some() {
                true
            } else if model.get_dimension(split_granularity(field).0).is_some() {
                false
            } else {
                return Err(self.unknown_field(&reference));
            }
        } else if self.graph.get_metric(&reference).is_some() {
            true
        } else {
            return Err(SqlctxError::Validation(format!(
                "Graph metric '{reference}' not found"
            )));
        };
        let alias = format!("__sd_field_{}", self.references.len());
        if metric {
            let definition = self.graph.get_metric(&reference).or_else(|| {
                let (owner, field) = reference.split_once('.')?;
                self.graph.get_model(owner)?.get_metric(field)
            });
            if definition.is_some_and(|metric| metric.r#type == crate::core::MetricType::Retention)
            {
                return Err(SqlctxError::Validation(format!(
                    "Retention metric '{reference}' returns a table; use structured query compilation instead of a scalar SQL projection"
                )));
            }
            self.query.metrics.push(reference.clone());
        } else {
            self.query.dimensions.push(reference.clone());
        }
        self.query.aliases.insert(reference.clone(), alias.clone());
        self.references.insert(reference, alias.clone());
        Ok(Expression::qualified_column("__semantic_query", alias))
    }

    fn add_aggregate(&mut self, expression: &Expression) -> Result<Expression> {
        let base = self.base.clone().ok_or_else(|| {
            SqlctxError::Validation(
                "Ad hoc aggregate expressions require a single semantic model in FROM".into(),
            )
        })?;
        let base_model = self
            .graph
            .get_model(&base)
            .ok_or_else(|| SqlctxError::Validation(format!("Model '{base}' not found")))?
            .clone();
        let normalized = transform_nodes(expression.clone(), &mut |node| {
            if matches!(node, Expression::Select(_) | Expression::Subquery(_)) {
                self.validate_subquery(node.clone(), &HashSet::new(), None)?;
                return Ok(Some(node.clone()));
            }
            let Expression::Column(column) = node else {
                return Ok(None);
            };
            let reference = self.resolve(column)?;
            let (owner, field) = reference.split_once('.').ok_or_else(|| {
                SqlctxError::Validation("Ad hoc aggregate needs a model column".into())
            })?;
            if owner != base {
                return Err(SqlctxError::Validation(
                    "Ad hoc aggregate expressions can only reference columns from the base semantic model".into(),
                ));
            }
            let (dim_base, granularity) = split_granularity(field);
            let dimension = base_model.get_dimension(dim_base);
            let metric = base_model.get_metric(field);
            if self.strict_fields && dimension.is_none() && metric.is_none() {
                return Err(self.unknown_field(&reference));
            }
            // Validate original public/private fields before installing the
            // synthetic metric. Strict fields bind through declared dimensions.
            self.aggregate_inputs.push(reference.clone());
            // Ordinary ad hoc aggregates read physical columns, even when
            // the model exposes a calculated dimension under the same name.
            if let Some(dimension) = dimension.filter(|_| self.strict_fields) {
                let dim_sql = dimension_input_sql(dimension, granularity);
                let dim_sql = crate::core::replace_model_placeholder(&dim_sql, None)
                    .unwrap_or_else(|_| dim_sql.replace("{model}.", ""));
                let parsed = parse_sql_with_dialect(&dim_sql, DialectType::DuckDB)?;
                if parsed.len() == 1 {
                    let expr = transform_nodes(parsed.into_iter().next().unwrap(), &mut |inner| {
                        if let Expression::Column(col) = inner {
                            if col
                                .table
                                .as_ref()
                                .is_some_and(|t| t.name.eq_ignore_ascii_case(&base))
                            {
                                let mut stripped = col.clone();
                                stripped.table = None;
                                return Ok(Some(Expression::Column(stripped)));
                            }
                        }
                        Ok(None)
                    })?;
                    return Ok(Some(if matches!(expr, Expression::Column(_)) {
                        expr
                    } else {
                        Expression::Paren(Box::new(polyglot_sql::expressions::Paren {
                            this: expr,
                            trailing_comments: Vec::new(),
                        }))
                    }));
                }
            }
            let mut column = column.clone();
            column.table = None;
            column.name.name = field.to_owned();
            Ok(Some(Expression::Column(column)))
        })?;
        let mut model = base_model;
        let name = loop {
            // Double underscores delimit time granularities in field references.
            let name = format!("sd_adhoc_metric_{}", self.next_metric);
            self.next_metric += 1;
            if model.get_metric(&name).is_none() && model.get_dimension(&name).is_none() {
                break name;
            }
        };
        // A complete aggregate belongs in the grouped SELECT, never in the
        // raw-row CTE beside primary keys and other nonaggregated columns.
        let mut metric = Metric::derived(&name, expression_sql(&normalized)?);
        metric.sql_is_complete = true;
        model.metrics.push(metric);
        self.graph.replace_model(model)?;
        self.add_reference(format!("{base}.{name}"))
    }

    /// A GROUP BY on a scalar expression must aggregate at the expression's
    /// grain. Grouping its raw dependencies first would split e.g. 'x' and
    /// 'X' into separate rows even when grouping by UPPER(category).
    fn bind_group_key(&mut self, expression: &Expression, all: bool) -> Result<()> {
        if matches!(expression, Expression::Column(_)) {
            return Ok(());
        }
        let key = expression_sql(expression)?;
        if self.group_keys.contains_key(&key) {
            return Ok(());
        }
        let mut owner = None;
        let mut inputs = Vec::new();
        let mut replacements = HashMap::new();
        for node in expression.dfs() {
            if aggregate_name(node).is_some()
                || matches!(node, Expression::Select(_) | Expression::Subquery(_))
            {
                if all {
                    return Ok(());
                }
                return Err(SqlctxError::Validation(
                    "GROUP BY requires a scalar dimension expression".into(),
                ));
            }
            let Expression::Column(column) = node else {
                continue;
            };
            let reference = self.resolve(column)?;
            let dimension = reference.split_once('.').and_then(|(table, field)| {
                let (base_field, granularity) = split_granularity(field);
                self.graph
                    .get_model(table)?
                    .get_dimension(base_field)
                    .map(|dim| (table, dim, granularity))
            });
            let Some((table, dimension, granularity)) = dimension else {
                if all {
                    return Ok(());
                }
                return Err(SqlctxError::Validation(format!(
                    "GROUP BY requires a dimension, got '{reference}'"
                )));
            };
            if owner.as_deref().is_some_and(|name| name != table) || dimension.window.is_some() {
                return Err(SqlctxError::Validation(
                    "GROUP BY expressions require row-level dimensions from one model".into(),
                ));
            }
            owner = Some(table.to_owned());
            let sql = dimension_input_sql(dimension, granularity).replace("{model}.", "");
            replacements.insert(
                (
                    column.table.as_ref().map(|t| t.name.clone()),
                    column.name.name.clone(),
                ),
                format!("({sql})"),
            );
            inputs.push(reference);
        }
        let Some(owner) = owner else { return Ok(()) };
        let source = crate::core::replace_semantic_columns(expression.clone(), &replacements)?;
        let mut model = self
            .graph
            .get_model(&owner)
            .expect("resolved dimension")
            .clone();
        let mut index = self.group_keys.len();
        let name = loop {
            let name = format!("sd_group_key_{index}");
            if model.get_dimension(&name).is_none() && model.get_metric(&name).is_none() {
                break name;
            }
            index += 1;
        };
        model
            .dimensions
            .push(Dimension::new(&name).with_sql(expression_sql(&source)?));
        self.graph.replace_model(model)?;
        // Check the underlying fields alongside ad hoc aggregate inputs.
        self.aggregate_inputs.extend(inputs);
        self.group_keys.insert(key, format!("{owner}.{name}"));
        Ok(())
    }

    fn expression(
        &mut self,
        expression: Expression,
        order_aliases: Option<&HashSet<String>>,
        having_outputs: Option<&[Expression]>,
    ) -> Result<Expression> {
        transform_nodes(expression, &mut |node| {
            if matches!(node, Expression::Select(_) | Expression::Subquery(_)) {
                self.validate_subquery(node.clone(), &HashSet::new(), None)?;
                return Ok(Some(node.clone()));
            }
            if aggregate_name(node).is_some() {
                return self.add_aggregate(node).map(Some);
            }
            if !self.group_keys.is_empty() {
                if let Some(reference) = self.group_keys.get(&expression_sql(node)?) {
                    return self.add_reference(reference.clone()).map(Some);
                }
            }
            if let Expression::Column(column) = node {
                // The outer WHERE is evaluated before projection aliases are
                // available. Substitute the already-bound output expression.
                if let Some(outputs) = having_outputs.filter(|_| column.table.is_none()) {
                    for output in outputs {
                        if let Expression::Alias(alias) = output {
                            if alias.alias.name == column.name.name {
                                return Ok(Some(alias.this.clone()));
                            }
                        }
                    }
                }
                // ORDER BY can refer to a projection alias inside a scalar
                // expression. Do not rebind it as a new model dependency.
                if column.table.is_none()
                    && order_aliases.is_some_and(|aliases| aliases.contains(&column.name.name))
                {
                    return Ok(Some(node.clone()));
                }
                return self.add_reference(self.resolve(column)?).map(Some);
            }
            Ok(None)
        })
    }

    fn filter(&self, expression: Expression, ctes: &HashMap<String, Identifier>) -> Result<String> {
        let expression = transform_nodes(expression, &mut |node| {
            if matches!(node, Expression::Select(_) | Expression::Subquery(_)) {
                self.validate_subquery(node.clone(), &HashSet::new(), Some(ctes))?;
                return Ok(Some(node.clone()));
            }
            let Expression::Column(column) = node else {
                return Ok(None);
            };
            if column.table.is_none() && self.base.is_none() {
                if self.graph.get_metric(&column.name.name).is_some() {
                    return Ok(None);
                }
                if let Some(reference) =
                    projected_field(&column.name.name, self.query.dimensions.iter())?
                {
                    let (owner, field) = reference.split_once('.').expect("projected dimension");
                    return Ok(Some(Expression::qualified_column(owner, field)));
                }
                return Err(SqlctxError::Validation(format!(
                    "Column '{}' must be fully qualified when using FROM metrics",
                    column.name.name
                )));
            }
            let reference = self.resolve(column)?;
            let (owner, field) = reference.split_once('.').expect("qualified filter");
            if self.graph.get_model(owner).is_none() {
                return Err(SqlctxError::Validation(format!(
                    "Model '{owner}' not found"
                )));
            }
            if self.strict_fields {
                let model = self.graph.get_model(owner).expect("validated filter model");
                if model.get_metric(field).is_none()
                    && model.get_dimension(split_granularity(field).0).is_none()
                {
                    return Err(self.unknown_field(&reference));
                }
            }
            Ok(Some(Expression::qualified_column(owner, field)))
        })?;
        expression_sql(&expression)
    }

    fn validate_subquery(
        &self,
        expression: Expression,
        inherited_sources: &HashSet<String>,
        filter_ctes: Option<&HashMap<String, Identifier>>,
    ) -> Result<()> {
        // The wrapper removes semantic source aliases. Reject references that
        // would be left dangling, while allowing local aliases to shadow them.
        let mut root = true;
        let mut local_sources = inherited_sources.clone();
        let mut physical_source = false;
        // rewrite_ctes already assigned unique, capture-free names to the
        // references that were in scope, including those local to this SELECT.
        let mut nested_ctes;
        let mut filter_ctes = filter_ctes;
        if let Expression::Select(select) = &expression {
            if let (Some(visible), Some(with)) = (filter_ctes, &select.with) {
                nested_ctes = visible.clone();
                for cte in &with.ctes {
                    nested_ctes.insert(cte.alias.name.clone(), cte.alias.clone());
                }
                filter_ctes = Some(&nested_ctes);
            }
            for source in select
                .from
                .iter()
                .flat_map(|from| &from.expressions)
                .chain(select.joins.iter().map(|join| &join.this))
            {
                // The scalar scope walker has already resolved visible CTEs to
                // unique names. Physical tables never acquire those bindings.
                if let Some(ctes) = filter_ctes {
                    physical_source |= match source {
                        Expression::Table(table) => {
                            table.schema.is_some()
                                || table.catalog.is_some()
                                || !ctes.values().any(|binding| binding.name == table.name.name)
                        }
                        Expression::Subquery(_) => false,
                        _ => true,
                    };
                }
                let name = match source {
                    Expression::Table(table) => {
                        Some(table.alias.as_ref().unwrap_or(&table.name).name.clone())
                    }
                    Expression::Alias(alias) => Some(alias.alias.name.clone()),
                    Expression::Subquery(query) => {
                        query.alias.as_ref().map(|name| name.name.clone())
                    }
                    _ => None,
                };
                if let Some(name) = name {
                    local_sources.insert(name);
                }
            }
        }
        transform_nodes(expression, &mut |node| {
            if root {
                root = false;
                return Ok(None);
            }
            if matches!(node, Expression::Select(_) | Expression::Subquery(_)) {
                self.validate_subquery(node.clone(), &local_sources, filter_ctes)?;
                return Ok(Some(node.clone()));
            }
            if let Expression::Column(column) = node {
                if let Some(table) = &column.table {
                    if !local_sources.contains(&table.name)
                        && resolve_model_ref(&table.name, &self.sources).is_some()
                    {
                        return Err(SqlctxError::Validation(format!(
                            "Correlated subquery references semantic source '{}'; correlated semantic subqueries are not supported",
                            table.name
                        )));
                    }
                }
            }
            Ok(None)
        })?;
        // Preserve the more specific correlation diagnostic above.
        if physical_source {
            return Err(SqlctxError::Validation(
                "Query expressions cannot introduce physical data sources".into(),
            ));
        }
        Ok(())
    }

    fn validate_group_by(
        &self,
        group: &polyglot_sql::expressions::GroupBy,
        projected_references: &HashMap<String, Identifier>,
        expression_projection: Option<&[Expression]>,
    ) -> Result<()> {
        let dimensions: HashSet<_> = self.query.dimensions.iter().cloned().collect();
        let mut names: HashMap<String, HashSet<String>> = HashMap::new();
        for reference in &dimensions {
            let (_, field) = reference.split_once('.').expect("dimension reference");
            names
                .entry(field.into())
                .or_default()
                .insert(reference.clone());
            if let Some(alias) = projected_references.get(reference) {
                names
                    .entry(alias.name.clone())
                    .or_default()
                    .insert(reference.clone());
            }
        }
        let mut grouped = HashSet::new();
        if expression_projection.is_some()
            && group.all == Some(true)
            && group.expressions.is_empty()
            && !group.totals
        {
            // The structured generator groups the expression dependencies.
            return Ok(());
        }
        if group.all.is_some() || group.totals {
            return Err(SqlctxError::Validation(
                "GROUP BY modifiers are not supported for semantic queries".into(),
            ));
        }
        for expression in &group.expressions {
            let expression = resolve_group_expression(
                expression,
                expression_projection,
                self.base
                    .as_ref()
                    .and_then(|base| self.graph.get_model(base)),
            )?;
            let Expression::Column(column) = expression else {
                if let Some(reference) = self.group_keys.get(&expression_sql(expression)?) {
                    grouped.insert(reference.clone());
                }
                continue;
            };
            let reference = if column.table.is_some() {
                self.resolve(column)?
            } else {
                let matches = names.get(&column.name.name);
                if matches.is_some_and(|matches| matches.len() > 1) {
                    return Err(SqlctxError::Validation(format!(
                        "GROUP BY field '{}' is ambiguous; use a qualified semantic field",
                        column.name.name
                    )));
                }
                matches
                    .and_then(|matches| matches.iter().next())
                    .cloned()
                    .unwrap_or_default()
            };
            if !dimensions.contains(&reference) {
                return Err(SqlctxError::Validation("GROUP BY is only supported when it repeats selected semantic dimensions exactly".into()));
            }
            grouped.insert(reference);
        }
        if grouped != dimensions {
            return Err(SqlctxError::Validation(
                "GROUP BY must include exactly the selected semantic dimensions".into(),
            ));
        }
        Ok(())
    }
}

impl QueryRewriter<'_> {
    pub(super) fn compile_semantic_select(
        &self,
        mut select: Select,
        nested: bool,
        ctes: &HashMap<String, Identifier>,
    ) -> Result<Select> {
        let mut remainder = select.clone();
        remainder.expressions.clear();
        remainder.from = None;
        remainder.joins.clear();
        remainder.where_clause = None;
        remainder.having = None;
        remainder.group_by = None;
        remainder.order_by = None;
        remainder.limit = None;
        remainder.offset = None;
        if select.fetch.as_ref().is_some_and(|fetch| {
            !fetch.percent
                && !fetch.with_ties
                && select.limit.is_none()
                && matches!(
                    fetch.count.as_ref().and_then(crate::core::literal),
                    Some(Literal::Number(_))
                )
        }) {
            remainder.fetch = None;
        }
        remainder.distinct = false;
        remainder.leading_comments.clear();
        remainder.post_select_comments.clear();
        if remainder != Select::new() {
            return Err(SqlctxError::UnsupportedSemanticFeatures {
                capabilities: vec!["rewrite.scoped_select_shape".into()],
            });
        }
        let from = select.from.as_ref().ok_or_else(|| {
            SqlctxError::Validation("Semantic query requires a FROM clause".into())
        })?;
        if from.expressions.len() != 1 {
            return Err(SqlctxError::Validation(
                "Semantic query requires one base model".into(),
            ));
        }
        let (source, alias) = table_name_and_alias(&from.expressions[0]).ok_or_else(|| {
            SqlctxError::Validation("Semantic query requires a model table".into())
        })?;
        let base = (!source.eq_ignore_ascii_case("metrics")).then_some(source.clone());
        let mut sources = base.as_ref().map_or_else(Vec::new, |base| {
            vec![(base.clone(), alias.unwrap_or_else(|| base.clone()))]
        });
        let join_filters = self.bind_explicit_joins(&select.joins, &mut sources, ctes)?;
        // The SELECT list is the whole projection; a model's default time
        // dimension must not become a grouping key the result never shows.
        let query = SemanticQuery {
            explicit_projection: true,
            ..SemanticQuery::new()
        };
        let mut bindings = Bindings {
            graph: self.graph.clone(),
            query,
            sources,
            base,
            references: HashMap::new(),
            group_keys: HashMap::new(),
            aggregate_inputs: Vec::new(),
            next_metric: 0,
            strict_fields: self.security_controls,
            secured_subquery: self.security_controls && nested,
        };
        let had_star = has_star_projection(&select.expressions);
        bindings.expand_stars(&mut select)?;
        if had_star && self.required_filters {
            crate::semantic_input::required_filters::validate_select(self.graph, &select)?;
        }
        let mut projections = Vec::new();
        let mut aliases = HashSet::new();
        let mut projected_references = HashMap::new();
        let expression_query = select.expressions.iter().any(|projection| {
            let node = projection_source(projection);
            !matches!(node, Expression::Column(_) | Expression::Star(_))
        });
        if let Some(group) = select.group_by.as_ref().filter(|_| expression_query) {
            if group.all == Some(true) {
                for expression in select.expressions.iter().map(projection_source) {
                    bindings.bind_group_key(expression, true)?;
                }
            } else {
                for key in &group.expressions {
                    let expression = resolve_group_expression(
                        key,
                        Some(&select.expressions),
                        bindings
                            .base
                            .as_ref()
                            .and_then(|base| self.graph.get_model(base)),
                    )?;
                    bindings.bind_group_key(expression, false)?;
                }
            }
        }
        for projection in select.expressions.iter().cloned() {
            let (expression, alias) = match projection {
                Expression::Alias(alias) => (alias.this, Some(alias.alias)),
                Expression::Column(ref column) => (projection.clone(), Some(column.name.clone())),
                expression => {
                    let alias = aggregate_name(&expression).map(aggregate_alias);
                    (expression, alias)
                }
            };
            if let (Expression::Column(column), Some(alias)) = (&expression, &alias) {
                projected_references.insert(bindings.resolve(column)?, alias.clone());
            }
            let mut expression = bindings.expression(expression, None, None)?;
            if let Some(alias) = alias {
                aliases.insert(alias.name.clone());
                expression = expression.alias(alias.name.clone());
                if let Expression::Alias(node) = &mut expression {
                    node.alias = alias;
                }
            }
            projections.push(expression);
        }
        if let Some(group) = &select.group_by {
            bindings.validate_group_by(
                group,
                &projected_references,
                expression_query.then_some(select.expressions.as_slice()),
            )?;
        }
        let selected_dimensions = bindings.query.dimensions.len();
        if let Some(order) = &mut select.order_by {
            for item in &mut order.expressions {
                if matches!(&item.this, Expression::Column(column)
                    if column.table.is_none() && aliases.contains(&column.name.name))
                {
                    continue;
                }
                if let Expression::Column(column) = &item.this {
                    let alias = if column.table.is_none() && bindings.base.is_none() {
                        projected_field(&column.name.name, projected_references.keys())?
                            .and_then(|reference| projected_references.get(reference))
                    } else {
                        projected_references.get(&bindings.resolve(column)?)
                    };
                    if let Some(alias) = alias {
                        let mut output = column.clone();
                        output.table = None;
                        output.name = alias.clone();
                        item.this = Expression::Column(output);
                        continue;
                    }
                }
                item.this = bindings.expression(item.this.clone(), Some(&aliases), None)?;
            }
        }
        if select.group_by.is_some() && bindings.query.dimensions.len() != selected_dimensions {
            return Err(SqlctxError::Validation(
                "ORDER BY cannot introduce dimensions outside GROUP BY".into(),
            ));
        }
        if let Some(filter) = select.where_clause {
            let filter = bindings.filter(filter.this, ctes)?;
            bindings.query.filters.push(filter);
        }
        let mut outer_filter = None;
        if let Some(filter) = select.having {
            // Aggregate calls and SELECT aliases refer to the grouped result.
            // Keep ordinary model predicates eligible for the planner's
            // metric filter and rollup routing.
            let postprocess = filter.this.dfs().any(|node| {
                aggregate_name(node).is_some()
                    || matches!(node, Expression::Column(col)
                        if col.table.is_none() && aliases.contains(&col.name.name))
            }) || !bindings.group_keys.is_empty();
            if postprocess {
                // Keep the same scope restrictions as ordinary filters.
                if filter
                    .this
                    .dfs()
                    .any(|node| matches!(node, Expression::Select(_)))
                {
                    bindings.filter(filter.this.clone(), ctes)?;
                }
                let before = bindings.query.dimensions.len();
                let predicate = bindings.expression(filter.this, None, Some(&projections))?;
                if bindings.query.dimensions.len() != before {
                    return Err(SqlctxError::Validation(
                        "HAVING cannot introduce dimensions outside GROUP BY".into(),
                    ));
                }
                outer_filter = Some(Where { this: predicate });
            } else {
                let filter = bindings.filter(filter.this, ctes)?;
                bindings.query.filters.push(filter);
            }
        }
        bindings.query.filters.extend(join_filters);
        if bindings.query.metrics.is_empty() && bindings.query.dimensions.is_empty() {
            return Err(SqlctxError::Validation(
                "Query must select at least one metric or dimension".into(),
            ));
        }
        if let Some(validate) = self.query_validator {
            validate(&bindings.query)?;
        }
        if let Some(prepare) = self.query_preparer {
            // Policy preparation also checks ad hoc aggregate input visibility;
            // these references must not change grouping or output columns.
            bindings.query.order_by = bindings.aggregate_inputs;
            prepare(&bindings.graph, &mut bindings.query)?;
            bindings.query.order_by.clear();
        } else if crate::semantic_input::policies::active(&bindings.graph) {
            use crate::semantic_input::policies;
            bindings.query.order_by = bindings.aggregate_inputs;
            let prepared = policies::prepare_for_rewrite(
                &bindings.graph,
                &policies::native(&bindings.graph),
                &bindings.query,
                None,
                false,
                self.emitted_dialect.get().unwrap_or(DialectType::DuckDB),
            );
            bindings.query.order_by.clear();
            bindings.query.prepared_policies = prepared?;
        }
        let mut generator = SqlGenerator::new(&bindings.graph);
        if let Some(dialect) = self.emitted_dialect.get() {
            generator = generator.with_emitted_dialect(dialect);
        }
        let sql = generator.generate_prechecked(&bindings.query)?;
        // Preserve routing metadata outside the parsed subquery: trailing SQL
        // comments are discarded by the parser and can consume its closing ')'.
        let sql = if let Some(inner) = sql.strip_suffix("\n-- used_preagg=true") {
            self.used_preaggregation.set(true);
            inner
        } else {
            &sql
        };
        let mut wrapper = parse_sql_with_dialect(
            &format!("SELECT * FROM ({sql}\n) AS __semantic_query"),
            DialectType::DuckDB,
        )?;
        let Expression::Select(mut outer) = wrapper.remove(0) else {
            return Err(SqlctxError::SqlGeneration(
                "Expected semantic query wrapper".into(),
            ));
        };
        outer.expressions = projections;
        outer.where_clause = outer_filter;
        outer.order_by = select.order_by;
        outer.limit = select.limit;
        outer.offset = select.offset;
        outer.fetch = select.fetch;
        outer.distinct = select.distinct;
        Ok(*outer)
    }

    fn bind_explicit_joins(
        &self,
        joins: &[Join],
        sources: &mut Vec<(String, String)>,
        ctes: &HashMap<String, Identifier>,
    ) -> Result<Vec<String>> {
        fn unqualified_table_name(source: &Expression) -> Option<&str> {
            match source {
                Expression::Table(table) if table.schema.is_none() && table.catalog.is_none() => {
                    Some(&table.name.name)
                }
                Expression::Alias(alias) => unqualified_table_name(&alias.this),
                Expression::Paren(paren) => unqualified_table_name(&paren.this),
                _ => None,
            }
        }
        let mut filters = Vec::new();
        for join in joins {
            if !matches!(join.kind, JoinKind::Inner | JoinKind::Left) {
                return Err(SqlctxError::Validation(
                    "Explicit semantic JOINs support INNER and LEFT joins only".into(),
                ));
            }
            if unqualified_table_name(&join.this)
                .is_some_and(|name| ctes.contains_key(&name.to_ascii_lowercase()))
            {
                return Err(SqlctxError::Validation(
                    "Explicit JOINs from semantic models only support modeled semantic tables"
                        .into(),
                ));
            }
            let (target, alias) = table_name_and_alias(&join.this).ok_or_else(|| {
                SqlctxError::Validation(
                    "Explicit JOINs from semantic models only support direct model tables".into(),
                )
            })?;
            let model = self.graph.get_model(&target).ok_or_else(|| {
                SqlctxError::Validation(
                    "Explicit JOINs from semantic models only support modeled semantic tables"
                        .into(),
                )
            })?;
            let join_json = serde_json::to_value(join)
                .map_err(|error| SqlctxError::SqlGeneration(error.to_string()))?;
            let is_natural = join_json
                .get("natural")
                .and_then(serde_json::Value::as_bool)
                == Some(true);
            let has_extra = join_json
                .get("match_condition")
                .is_some_and(|v| !v.is_null())
                || join_json
                    .get("pivots")
                    .and_then(serde_json::Value::as_array)
                    .is_some_and(|arr| !arr.is_empty());
            if is_natural || has_extra {
                return Err(relationship_error(&target));
            }
            let alias = alias.unwrap_or_else(|| target.clone());
            let mut all_sources = sources.clone();
            all_sources.push((target.clone(), alias.clone()));
            if join.on.is_some() && !join.using.is_empty() {
                return Err(relationship_error(&target));
            }
            if let Some(on) = &join.on {
                let pairs = equality_pairs(on).ok_or_else(|| relationship_error(&target))?;
                let mut actual = HashSet::new();
                let mut other_model = None;
                for (left, right) in pairs {
                    let (left_model, _) = left
                        .table
                        .as_ref()
                        .and_then(|table| resolve_model_ref(&table.name, &all_sources))
                        .ok_or_else(|| relationship_error(&target))?;
                    let (right_model, _) = right
                        .table
                        .as_ref()
                        .and_then(|table| resolve_model_ref(&table.name, &all_sources))
                        .ok_or_else(|| relationship_error(&target))?;
                    let (other, from, to) = if right_model == target && left_model != target {
                        (left_model, &left.name.name, &right.name.name)
                    } else if left_model == target && right_model != target {
                        (right_model, &right.name.name, &left.name.name)
                    } else {
                        return Err(relationship_error(&target));
                    };
                    if !sources.iter().any(|(model, _)| model == other)
                        || other_model.is_some_and(|previous| previous != other)
                    {
                        return Err(relationship_error(&target));
                    }
                    other_model = Some(other);
                    actual.insert((from.clone(), to.clone()));
                }
                let path = self
                    .graph
                    .find_join_path(
                        other_model.ok_or_else(|| relationship_error(&target))?,
                        &target,
                    )
                    .map_err(|_| relationship_error(&target))?;
                if path.steps.len() != 1 {
                    return Err(relationship_error(&target));
                }
                let step = &path.steps[0];
                let expected: HashSet<_> = step
                    .from_keys
                    .iter()
                    .cloned()
                    .zip(step.to_keys.iter().cloned())
                    .collect();
                if actual != expected {
                    return Err(relationship_error(&target));
                }
            } else if !join.using.is_empty() {
                let actual: HashSet<_> = join
                    .using
                    .iter()
                    .map(|col| (col.name.clone(), col.name.clone()))
                    .collect();
                let matched = sources.iter().any(|(other, _)| {
                    if other == &target {
                        return false;
                    }
                    let Ok(path) = self.graph.find_join_path(other, &target) else {
                        return false;
                    };
                    if path.steps.len() != 1 {
                        return false;
                    }
                    let step = &path.steps[0];
                    let expected: HashSet<_> = step
                        .from_keys
                        .iter()
                        .cloned()
                        .zip(step.to_keys.iter().cloned())
                        .collect();
                    actual == expected
                });
                if !matched {
                    return Err(relationship_error(&target));
                }
            } else {
                let base = sources.first().ok_or_else(|| relationship_error(&target))?;
                self.graph
                    .find_join_path(&base.0, &target)
                    .map_err(|_| relationship_error(&target))?;
            }
            if join.kind == JoinKind::Inner {
                for key in model.primary_keys() {
                    let column = expression_sql(&Expression::qualified_column(&target, key))?;
                    filters.push(format!("{column} IS NOT NULL"));
                }
            }
            sources.push((target, alias));
        }
        Ok(filters)
    }
}

fn relationship_error(target: &str) -> SqlctxError {
    SqlctxError::Validation(format!(
        "Explicit JOIN to '{target}' does not match a declared relationship"
    ))
}

fn equality_pairs(expression: &Expression) -> Option<Vec<(&Column, &Column)>> {
    match expression {
        Expression::Paren(paren) => equality_pairs(&paren.this),
        Expression::And(binary) => {
            let mut pairs = equality_pairs(&binary.left)?;
            pairs.extend(equality_pairs(&binary.right)?);
            Some(pairs)
        }
        Expression::Eq(binary) => match (&binary.left, &binary.right) {
            (Expression::Column(left), Expression::Column(right)) => Some(vec![(left, right)]),
            _ => None,
        },
        _ => None,
    }
}
