//! Resolve measure identity through SQL projections without evaluating them.
//!
//! The native window planner owns row membership (including filters, DISTINCT,
//! ordering and LIMIT). This pass supplies only the originating declaration and
//! the consumer's relation alias, leaving the authored input query intact.

use super::*;

#[derive(Clone, Debug, PartialEq, Eq)]
struct MeasureOrigin {
    model: String,
    metric: String,
}

#[derive(Clone, Default)]
struct RelationLineage {
    // Keep dimensions too: positional CTE/derived column aliases apply to the
    // complete output, and a same-named ordinary column shadows a measure.
    columns: Vec<(String, Option<MeasureOrigin>)>,
    origins: HashSet<String>,
}

impl RelationLineage {
    fn rename(&mut self, aliases: &[Identifier]) {
        for ((name, _), alias) in self.columns.iter_mut().zip(aliases) {
            *name = alias.name.clone();
        }
    }
}

type CteLineage = HashMap<String, RelationLineage>;

/// Parenthesized joins are still relations in the current SELECT scope. They
/// must not be confused with a derived SELECT, which owns a separate scope.
pub(super) fn relation_leaves(select: &Select) -> Vec<&Expression> {
    fn collect<'a>(relation: &'a Expression, output: &mut Vec<&'a Expression>) {
        match relation {
            Expression::JoinedTable(joined) if joined.alias.is_none() => {
                collect(&joined.left, output);
                for join in &joined.joins {
                    collect(&join.this, output);
                }
            }
            Expression::Paren(paren) => collect(&paren.this, output),
            _ => output.push(relation),
        }
    }
    let mut output = Vec::new();
    for relation in select
        .from
        .iter()
        .flat_map(|from| &from.expressions)
        .chain(select.joins.iter().map(|join| &join.this))
    {
        collect(relation, &mut output);
    }
    output
}

fn projected_origin(
    expression: &Expression,
    sources: &[(String, RelationLineage)],
) -> Result<Option<MeasureOrigin>> {
    let Some((qualifier, name)) = reference(expression) else {
        return Ok(None);
    };
    let matches = sources
        .iter()
        .filter(|(alias, _)| {
            qualifier
                .as_ref()
                .is_none_or(|qualifier| qualifier.eq_ignore_ascii_case(alias))
        })
        .flat_map(|(_, relation)| &relation.columns)
        .filter(|(column, _)| column.eq_ignore_ascii_case(&name))
        .collect::<Vec<_>>();
    match matches.as_slice() {
        [(_, origin)] => Ok(origin.clone()),
        [] => Ok(None),
        _ => Err(SqlctxError::YardstickBinding(format!(
            "Ambiguous projected measure '{name}'"
        ))),
    }
}

impl Lowerer<'_, '_> {
    /// A SELECT * wrapper with no row operation is the same semantic relation.
    /// Inline only that identity shape for scalar aggregation. Nontrivial
    /// projections and row selection stay with the native provenance planner.
    fn identity_source(&self, expression: &Expression) -> Option<Expression> {
        let Expression::Select(select) = expression else {
            return None;
        };
        let [Expression::Star(star)] = select.expressions.as_slice() else {
            return None;
        };
        let [source @ Expression::Table(table)] = select.from.as_ref()?.expressions.as_slice()
        else {
            return None;
        };
        if !table.column_aliases.is_empty()
            || table.table_sample.is_some()
            || table.catalog.is_some()
            || table
                .schema
                .as_ref()
                .is_some_and(|schema| !schema.name.eq_ignore_ascii_case("semantic"))
            || !self.rewriter.names_model(table)
            || self.rewriter.graph.get_model(&table.name.name).is_none()
            || star
                .except
                .as_ref()
                .is_some_and(|fields| !fields.is_empty())
            || star
                .replace
                .as_ref()
                .is_some_and(|fields| !fields.is_empty())
            || star
                .rename
                .as_ref()
                .is_some_and(|fields| !fields.is_empty())
            || star.table.as_ref().is_some_and(|qualifier| {
                qualifier.name != table.alias.as_ref().unwrap_or(&table.name).name
            })
        {
            return None;
        }
        let mut remainder = (**select).clone();
        remainder.expressions.clear();
        remainder.from = None;
        remainder.with = None;
        remainder.leading_comments.clear();
        remainder.post_select_comments.clear();
        (remainder == Select::new()).then(|| source.clone())
    }

    pub(super) fn inline_identity_ctes(
        &self,
        value: &mut Value,
        inherited: &HashMap<String, Expression>,
    ) -> Result<()> {
        if value.get("select").is_some() {
            let Expression::Select(mut select) = decode(value.clone())? else {
                unreachable!()
            };
            // Window scopes need their authored input for native row lineage.
            let mut window = false;
            map_columns(&mut encode(&select)?, &mut |node| {
                window |= reference(&node).is_some_and(|(_, name)| {
                    self.calls
                        .get(&name)
                        .is_some_and(|call| call.window.is_some())
                });
                Ok(node)
            })?;
            if window {
                return Ok(());
            }
            let mut ctes = inherited.clone();
            if let Some(with) = &mut select.with {
                for cte in &mut with.ctes {
                    let name = cte.alias.name.to_ascii_lowercase();
                    if with.recursive {
                        ctes.remove(&name);
                    }
                    let mut body = encode(&cte.this)?;
                    self.inline_identity_ctes(&mut body, &ctes)?;
                    cte.this = decode(body)?;
                    let source = (cte.columns.is_empty() && cte.materialized != Some(true))
                        .then(|| self.identity_source(&cte.this))
                        .flatten();
                    if let Some(source) = source {
                        ctes.insert(name, source);
                    } else {
                        ctes.remove(&name);
                    }
                }
            }
            self.validate_scalar_lineage(&select, &ctes)?;
            for source in select
                .from
                .iter_mut()
                .flat_map(|from| &mut from.expressions)
                .chain(select.joins.iter_mut().map(|join| &mut join.this))
            {
                inline_relation(source, &ctes);
            }
            let mut fields = encode(&*select)?;
            // WITH bodies have already been visited with their lexical prefix;
            // sibling/nested query scopes see all the now-visible definitions.
            for (key, child) in fields.as_object_mut().unwrap() {
                if key != "with" {
                    self.inline_identity_ctes(child, &ctes)?;
                }
            }
            *value = encode(Expression::Select(Box::new(decode(fields)?)))?;
            return Ok(());
        }
        match value {
            Value::Object(fields) => {
                for child in fields.values_mut() {
                    self.inline_identity_ctes(child, inherited)?;
                }
            }
            Value::Array(children) => {
                for child in children {
                    self.inline_identity_ctes(child, inherited)?;
                }
            }
            _ => {}
        }
        Ok(())
    }

    fn validate_scalar_lineage(
        &self,
        select: &Select,
        identities: &HashMap<String, Expression>,
    ) -> Result<()> {
        let mut markers = HashSet::new();
        map_columns(&mut encode(select)?, &mut |node| {
            if let Some((None, name)) = reference(&node) {
                if self
                    .calls
                    .get(&name)
                    .is_some_and(|call| call.window.is_none())
                {
                    markers.insert(name);
                }
            }
            Ok(node)
        })?;
        if markers.is_empty() {
            return Ok(());
        }
        let ctes = self.lineage_ctes(select, &HashMap::new())?;
        let relations = relation_leaves(select);
        let hidden = membership::hidden_relations(select);
        let direct = relations
            .iter()
            .filter_map(|relation| table_name_and_alias(relation))
            .filter(|(name, alias)| !hidden.contains(alias.as_ref().unwrap_or(name)))
            .map(|(name, alias)| (name.clone(), alias.unwrap_or(name)))
            .collect::<Vec<_>>();
        for marker in markers {
            let argument = &self.calls[&marker].argument;
            if self.resolve(argument, &direct, false)?.is_some() {
                continue;
            }
            let Some((qualifier, name)) = reference(argument) else {
                continue;
            };
            for relation in &relations {
                let (alias, lineage) = self.relation_lineage(relation, &ctes)?;
                if qualifier
                    .as_ref()
                    .is_some_and(|qualifier| !qualifier.eq_ignore_ascii_case(&alias))
                    || !lineage.columns.iter().any(|(column, origin)| {
                        column.eq_ignore_ascii_case(&name) && origin.is_some()
                    })
                {
                    continue;
                }
                let cte = match relation {
                    Expression::Table(table)
                        if table.schema.is_none() && table.catalog.is_none() =>
                    {
                        Some(table.name.name.to_ascii_lowercase())
                    }
                    _ => None,
                };
                if cte
                    .as_ref()
                    .is_some_and(|name| identities.contains_key(name))
                {
                    continue;
                }
                let source = if alias.is_empty() {
                    "a derived table"
                } else {
                    &alias
                };
                let reason = if cte.as_ref().is_some_and(|name| ctes.contains_key(name)) {
                    "which filters, groups, or limits its rows"
                } else {
                    "which does not define it"
                };
                return Err(SqlctxError::YardstickBinding(format!(
                    "Measure {name} is read through {source}, {reason}"
                )));
            }
        }
        Ok(())
    }

    fn lineage_ctes(&self, select: &Select, inherited: &CteLineage) -> Result<CteLineage> {
        let mut ctes = inherited.clone();
        if let Some(with) = &select.with {
            for cte in &with.ctes {
                let key = cte.alias.name.to_ascii_lowercase();
                // Recursive self references cannot inherit an outer CTE with
                // the same name. Their empty lineage is intentionally opaque.
                if with.recursive {
                    ctes.insert(key.clone(), RelationLineage::default());
                }
                let mut relation = self.query_lineage(&cte.this, &ctes)?;
                relation.rename(&cte.columns);
                ctes.insert(key, relation);
            }
        }
        Ok(ctes)
    }

    fn relation_lineage(
        &self,
        relation: &Expression,
        ctes: &CteLineage,
    ) -> Result<(String, RelationLineage)> {
        match relation {
            Expression::Alias(alias) => {
                let (_, mut relation) = self.relation_lineage(&alias.this, ctes)?;
                relation.rename(&alias.column_aliases);
                Ok((alias.alias.name.clone(), relation))
            }
            Expression::Subquery(subquery) => {
                let mut relation = self.query_lineage(&subquery.this, ctes)?;
                relation.rename(&subquery.column_aliases);
                Ok((
                    subquery
                        .alias
                        .as_ref()
                        .map(|alias| alias.name.clone())
                        .unwrap_or_default(),
                    relation,
                ))
            }
            Expression::Table(table) => {
                let name = &table.name.name;
                let alias = table
                    .alias
                    .as_ref()
                    .map(|alias| &alias.name)
                    .unwrap_or(name);
                let mut relation = if table.schema.is_none() && table.catalog.is_none() {
                    ctes.get(&name.to_ascii_lowercase()).cloned()
                } else {
                    None
                };
                if relation.is_none() {
                    if let Some(model) = self.rewriter.graph.get_model(name) {
                        let order = model.metadata.as_ref().and_then(|metadata| {
                            metadata["sqlctx_measure_view"]["projection_order"].as_array()
                        });
                        let names = order
                            .map(|order| {
                                order
                                    .iter()
                                    .filter_map(Value::as_str)
                                    .map(str::to_owned)
                                    .collect()
                            })
                            .unwrap_or_else(|| {
                                model
                                    .dimensions
                                    .iter()
                                    .map(|dimension| dimension.name.clone())
                                    .chain(model.metrics.iter().map(|metric| metric.name.clone()))
                                    .collect::<Vec<_>>()
                            });
                        relation = Some(RelationLineage {
                            columns: names
                                .into_iter()
                                .map(|name| {
                                    let origin = model.get_metric(&name).map(|_| MeasureOrigin {
                                        model: model.name.clone(),
                                        metric: name.clone(),
                                    });
                                    (name, origin)
                                })
                                .collect(),
                            origins: HashSet::from([model.name.clone()]),
                        });
                    }
                }
                let mut relation = relation.unwrap_or_default();
                relation.rename(&table.column_aliases);
                Ok((alias.clone(), relation))
            }
            _ => Ok((String::new(), RelationLineage::default())),
        }
    }

    fn lineage_sources(
        &self,
        select: &Select,
        ctes: &CteLineage,
    ) -> Result<Vec<(String, RelationLineage)>> {
        relation_leaves(select)
            .into_iter()
            .map(|relation| self.relation_lineage(relation, ctes))
            .collect()
    }

    fn query_lineage(&self, query: &Expression, inherited: &CteLineage) -> Result<RelationLineage> {
        let select = match query {
            Expression::Select(select) => select,
            Expression::Subquery(subquery) => return self.query_lineage(&subquery.this, inherited),
            _ => return Ok(RelationLineage::default()),
        };
        let ctes = self.lineage_ctes(select, inherited)?;
        let sources = self.lineage_sources(select, &ctes)?;
        let mut output = RelationLineage {
            origins: sources
                .iter()
                .flat_map(|(_, relation)| relation.origins.iter().cloned())
                .collect(),
            ..RelationLineage::default()
        };
        for projection in &select.expressions {
            if let Expression::Star(star) = projection {
                for (alias, relation) in &sources {
                    if star
                        .table
                        .as_ref()
                        .is_some_and(|table| !table.name.eq_ignore_ascii_case(alias))
                    {
                        continue;
                    }
                    for (name, origin) in &relation.columns {
                        if star.except.as_ref().is_some_and(|excluded| {
                            excluded
                                .iter()
                                .any(|field| field.name.eq_ignore_ascii_case(name))
                        }) {
                            continue;
                        }
                        let origin = if let Some(replacement) =
                            star.replace.as_ref().and_then(|replacements| {
                                replacements
                                    .iter()
                                    .find(|field| field.alias.name.eq_ignore_ascii_case(name))
                            }) {
                            projected_origin(&replacement.this, &sources)?
                        } else {
                            origin.clone()
                        };
                        let name = star
                            .rename
                            .as_ref()
                            .and_then(|renames| {
                                renames
                                    .iter()
                                    .find(|(field, _)| field.name.eq_ignore_ascii_case(name))
                            })
                            .map(|(_, alias)| alias.name.clone())
                            .unwrap_or_else(|| name.clone());
                        output.columns.push((name, origin));
                    }
                }
                continue;
            }
            let (name, expression) = if let Expression::Alias(alias) = projection {
                (alias.alias.name.clone(), &alias.this)
            } else {
                (
                    reference(projection)
                        .map(|(_, name)| name)
                        .unwrap_or(self.sql(projection)?),
                    projection,
                )
            };
            output
                .columns
                .push((name, projected_origin(expression, &sources)?));
        }
        Ok(output)
    }

    pub(super) fn window_lineage_scope(&mut self, mut select: Select) -> Result<Option<Select>> {
        let mut markers = HashSet::new();
        map_columns(&mut encode(&select)?, &mut |node| {
            if let Some((None, name)) = reference(&node) {
                if self
                    .calls
                    .get(&name)
                    .is_some_and(|call| call.window.is_some())
                {
                    markers.insert(name);
                }
            }
            Ok(node)
        })?;
        if markers.is_empty() {
            return Ok(None);
        }
        if self.rewriter.security_controls {
            return Err(SqlctxError::Security(
                "Yardstick SQL is not supported while semantic security controls are active".into(),
            ));
        }
        // Native source replacement needs an addressable outer relation.
        for (index, relation) in select
            .from
            .iter_mut()
            .flat_map(|from| &mut from.expressions)
            .chain(select.joins.iter_mut().map(|join| &mut join.this))
            .enumerate()
        {
            if let Expression::Subquery(subquery) = relation {
                if subquery.alias.is_none() {
                    let mut suffix = index;
                    let alias = loop {
                        let candidate = format!("__sqlctx_measure_input_{suffix}");
                        suffix += 1;
                        if self.reserved.insert(candidate.clone()) {
                            break candidate;
                        }
                    };
                    subquery.alias = Some(Identifier::quoted(alias));
                }
            }
        }
        let ctes = self.lineage_ctes(&select, &HashMap::new())?;
        let lineage = self.lineage_sources(&select, &ctes)?;
        let mut sources = Vec::new();
        for marker in &markers {
            let argument = self.calls[marker].argument.clone();
            let Some((qualifier, name)) = reference(&argument) else {
                return Err(invalid("Window AGGREGATE requires a measure reference"));
            };
            let mut candidates = Vec::new();
            for (alias, relation) in &lineage {
                if qualifier
                    .as_ref()
                    .is_none_or(|qualifier| qualifier.eq_ignore_ascii_case(alias))
                {
                    for (column, origin) in &relation.columns {
                        if column.eq_ignore_ascii_case(&name) {
                            if let Some(origin) = origin {
                                candidates.push((alias.clone(), origin.clone()));
                            }
                        }
                    }
                }
                // Native PIVOT may carry its already resolved declaration
                // qualifier. Accept it only if this input actually derives
                // from that declaration, never as a global catalog lookup.
                if let Some(qualifier) = &qualifier {
                    if !qualifier.eq_ignore_ascii_case(alias) {
                        for model in &relation.origins {
                            if qualifier.eq_ignore_ascii_case(model)
                                && self
                                    .rewriter
                                    .graph
                                    .get_model(model)
                                    .is_some_and(|model| model.get_metric(&name).is_some())
                            {
                                candidates.push((
                                    alias.clone(),
                                    MeasureOrigin {
                                        model: model.clone(),
                                        metric: name.clone(),
                                    },
                                ));
                            }
                        }
                    }
                }
            }
            let [(alias, origin)] = candidates.as_slice() else {
                return Err(SqlctxError::YardstickBinding(if candidates.is_empty() {
                    format!("Unknown window measure {}", self.sql(&argument)?)
                } else {
                    format!("Ambiguous window measure {}", self.sql(&argument)?)
                }));
            };
            let source = (origin.model.clone(), alias.clone());
            if !sources.contains(&source) {
                sources.push(source);
            }
            self.calls.get_mut(marker).unwrap().argument =
                Expression::qualified_column(alias, &origin.metric);
        }
        self.changed = true;
        self.window_select(select, &sources, &markers).map(Some)
    }
}

fn inline_relation(relation: &mut Expression, ctes: &HashMap<String, Expression>) {
    match relation {
        Expression::Table(table)
            if table.schema.is_none()
                && table.catalog.is_none()
                && table.column_aliases.is_empty() =>
        {
            if let Some(Expression::Table(source)) = ctes.get(&table.name.name.to_ascii_lowercase())
            {
                let mut replacement = source.clone();
                replacement.alias = Some(table.alias.clone().unwrap_or_else(|| table.name.clone()));
                replacement.table_sample = table.table_sample.clone();
                *relation = Expression::Table(replacement);
            }
        }
        Expression::JoinedTable(joined) => {
            inline_relation(&mut joined.left, ctes);
            for join in &mut joined.joins {
                inline_relation(&mut join.this, ctes);
            }
        }
        Expression::Paren(paren) => inline_relation(&mut paren.this, ctes),
        Expression::Alias(alias) => {
            inline_relation(&mut alias.this, ctes);
            if let Expression::Table(table) = &mut alias.this {
                table.alias = None;
            }
        }
        _ => {}
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::core::{Dimension, Metric, Model, SemanticGraph};

    fn graph() -> SemanticGraph {
        let mut model = Model::new("orders_v", "id")
            .with_table("raw_orders")
            .with_dimension(Dimension::categorical("year"))
            .with_dimension(Dimension::categorical("region"))
            .with_metric(Metric::sum("revenue", "amount"))
            .with_metric(Metric::count("orders"));
        model.metadata = Some(serde_json::json!({
            "yardstick": {},
            "sqlctx_measure_view": {
                "projection_order": ["year", "region", "revenue", "orders"],
                "window_source_sql": "select year, region, sum(amount) as revenue, count(*) as orders from raw_orders",
                "window_dimensions": [{"name": "year", "sql": "year"}, {"name": "region", "sql": "region"}],
                "window_measures": [{"name": "revenue", "sql": "sum(amount)"}, {"name": "orders", "sql": "count(*)"}]
            }
        }));
        let mut graph = SemanticGraph::new();
        graph.add_model(model).unwrap();
        graph
    }

    fn payload(sql: &str) -> Vec<String> {
        let graph = graph();
        let rewritten = QueryRewriter::new(&graph)
            .with_native_measure_helpers()
            .rewrite(sql)
            .unwrap();
        let parsed = parse_sql_with_dialect(&rewritten, DialectType::DuckDB).unwrap();
        let Expression::Select(select) = &parsed[0] else {
            panic!("{rewritten}")
        };
        let Expression::Function(function) = &select.from.as_ref().unwrap().expressions[0] else {
            panic!("{rewritten}")
        };
        assert!(function
            .name
            .eq_ignore_ascii_case("__sqlctx_measure_windows"));
        function
            .args
            .iter()
            .map(|argument| {
                let Some(polyglot_sql::expressions::Literal::String(value)) =
                    crate::core::literal(argument)
                else {
                    panic!("{rewritten}")
                };
                value.clone()
            })
            .collect()
    }

    #[test]
    fn window_measure_lineage_preserves_renamed_cte_input() {
        for query in [
            "WITH input AS (SELECT year AS yr, region, revenue AS total, orders FROM orders_v) SELECT yr, AGGREGATE(total) OVER (PARTITION BY yr, region) FROM input",
            "WITH input(yr, region, total, orders) AS (SELECT * FROM orders_v) SELECT yr, AGGREGATE(total) OVER (PARTITION BY yr, region) FROM input",
            "WITH first AS (SELECT year, region, revenue AS r FROM orders_v), input AS (SELECT year AS yr, region, r AS total FROM first) SELECT yr, AGGREGATE(total) OVER (PARTITION BY yr, region) FROM input",
        ] {
            let arguments = payload(query);
            assert_eq!(&arguments[1..5], ["1", "8:orders_vinput", "orders_v", "input"]);
            assert!(arguments[0].contains("FROM orders_v"), "{}", arguments[0]);
            assert!(!arguments[0].contains("_inner"), "{}", arguments[0]);
            assert!(arguments.iter().any(|argument| argument == "sum(amount)"));
        }
    }

    #[test]
    fn window_measure_lineage_retains_derived_selection_and_star_modifiers() {
        for source in [
            "(SELECT * RENAME (revenue AS total) FROM orders_v WHERE year=2024 ORDER BY region LIMIT 1) AS input",
            "(SELECT year AS yr, region, revenue AS total FROM orders_v WHERE year=2024 ORDER BY region LIMIT 1)",
            "(SELECT * FROM orders_v WHERE year=2024 ORDER BY region LIMIT 1) AS input(yr, region, total, orders)",
        ] {
            let arguments = payload(&format!("SELECT AGGREGATE(total) OVER () FROM {source}"));
            assert_eq!(arguments[3], "orders_v");
            assert!(!arguments[4].is_empty());
            assert!(arguments[0].contains("WHERE year = 2024"), "{}", arguments[0]);
            assert!(arguments[0].contains("ORDER BY region"), "{}", arguments[0]);
            assert!(arguments[0].contains("LIMIT 1"), "{}", arguments[0]);
        }
    }

    #[test]
    fn window_origin_qualifier_requires_actual_relation_lineage() {
        let arguments = payload("WITH input AS (SELECT revenue AS total FROM orders_v) SELECT AGGREGATE(orders_v.revenue) OVER () FROM input");
        assert_eq!(arguments[3], "orders_v");
        let graph = graph();
        for query in [
            "WITH input AS (SELECT 1 AS revenue) SELECT AGGREGATE(orders_v.revenue) OVER () FROM input",
            "WITH orders_v AS (SELECT 1 AS revenue) SELECT AGGREGATE(revenue) OVER () FROM orders_v",
            "WITH input AS (SELECT * REPLACE (1 AS revenue) FROM orders_v) SELECT AGGREGATE(revenue) OVER () FROM input",
        ] {
            let error = QueryRewriter::new(&graph).rewrite(query).unwrap_err();
            assert!(error.to_string().contains("Unknown window measure"), "{error}");
        }
    }

    #[test]
    fn parenthesized_join_retains_semantic_sources_and_derived_scopes() {
        let graph = graph();
        let rewriter = QueryRewriter::new(&graph).with_native_measure_helpers();
        for source in [
            "orders_v s INNER JOIN (SELECT DISTINCT year FROM raw_orders) y ON s.year=y.year",
            "(orders_v s INNER JOIN (SELECT DISTINCT year FROM raw_orders) y ON s.year=y.year)",
            "((orders_v s INNER JOIN (SELECT DISTINCT year FROM raw_orders) y ON s.year=y.year))",
        ] {
            let sql = rewriter.rewrite(&format!(
                "SELECT s.year,y.year,AGGREGATE(s.orders),GROUPING(s.year),GROUPING(y.year) FROM {source} GROUP BY GROUPING SETS ((s.year),(y.year),())"
            )).unwrap();
            assert!(sql.contains("raw_orders AS \"s\""), "{sql}");
            assert!(
                sql.contains("SELECT DISTINCT year FROM raw_orders"),
                "{sql}"
            );
            assert!(sql.contains("GROUPING(s.year) = 1"), "{sql}");
            assert!(sql.contains("COUNT(*)"), "{sql}");
        }
    }

    #[test]
    fn scalar_aggregate_through_identity_cte_keeps_original_measure() {
        let graph = graph();
        for query in [
            "WITH c AS (SELECT * FROM orders_v) SELECT year, AGGREGATE(revenue) AS r FROM c GROUP BY year",
            "WITH c AS (SELECT * FROM orders_v), d AS (SELECT * FROM c) SELECT year, AGGREGATE(revenue) AS r FROM d GROUP BY year",
            "WITH c AS (SELECT * FROM orders_v) SELECT * FROM (SELECT year, AGGREGATE(revenue) AS r FROM c GROUP BY year) q",
        ] {
            let rewritten = QueryRewriter::new(&graph).rewrite(query).unwrap();
            assert!(rewritten.contains("SUM(_inner.amount)"), "{rewritten}");
            assert!(!rewritten.contains("AGGREGATE("), "{rewritten}");
        }
    }

    #[test]
    fn scalar_measure_rejects_hidden_row_selection_with_source_diagnostic() {
        let graph = graph();
        for (source, consumer, reason) in [
            (
                "WITH c AS (SELECT * FROM orders_v WHERE year=2024) ",
                "c",
                "which filters, groups, or limits its rows",
            ),
            (
                "WITH c AS (SELECT * FROM orders_v LIMIT 1) ",
                "c",
                "which filters, groups, or limits its rows",
            ),
            (
                "",
                "(SELECT * FROM orders_v WHERE year=2024)",
                "is read through a derived table, which does not define it",
            ),
            (
                "",
                "(SELECT * FROM orders_v) AS t",
                "is read through t, which does not define it",
            ),
        ] {
            let error = QueryRewriter::new(&graph)
                .rewrite(&format!(
                    "{source}SELECT year, AGGREGATE(revenue) FROM {consumer} GROUP BY year"
                ))
                .unwrap_err();
            assert!(error.to_string().contains(reason), "{error}");
        }
    }
}
