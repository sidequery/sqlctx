//! Collect physical inputs without allowing nested SQL aliases to capture them.
use super::*;

type Bindings = HashMap<String, Option<String>>;

fn bind_source(
    source: &Expression,
    bindings: &mut Bindings,
    ctes: &HashSet<String>,
    sources: &HashSet<String>,
) {
    match source {
        Expression::Table(table) => {
            let source = (table.schema.is_none()
                && table.catalog.is_none()
                && sources.contains(&table.name.name)
                && !ctes.contains(&table.name.name))
            .then(|| table.name.name.clone());
            bindings.insert(
                table.alias.as_ref().unwrap_or(&table.name).name.clone(),
                source,
            );
        }
        Expression::Alias(alias) => {
            let mut local = Bindings::new();
            bind_source(&alias.this, &mut local, ctes, sources);
            let source = local.into_values().next().flatten();
            bindings.insert(alias.alias.name.clone(), source);
        }
        Expression::Subquery(query) => {
            if let Some(alias) = &query.alias {
                bindings.insert(alias.name.clone(), None);
            }
        }
        Expression::JoinedTable(joined) => {
            if let Some(alias) = &joined.alias {
                bindings.insert(alias.name.clone(), None);
            } else {
                bind_source(&joined.left, bindings, ctes, sources);
                for join in &joined.joins {
                    bind_source(&join.this, bindings, ctes, sources);
                }
            }
        }
        _ => {}
    }
}

fn collect(
    expression: &Expression,
    bindings: &Bindings,
    ctes: &HashSet<String>,
    sources: &HashSet<String>,
    columns: &mut HashMap<String, HashSet<String>>,
) {
    use polyglot_sql::traversal::ExpressionWalk;

    match expression {
        Expression::Select(select) => {
            let mut ctes = ctes.clone();
            if let Some(with) = &select.with {
                if with.recursive {
                    ctes.extend(with.ctes.iter().map(|cte| cte.alias.name.clone()));
                }
                for cte in &with.ctes {
                    collect(&cte.this, bindings, &ctes, sources, columns);
                    ctes.insert(cte.alias.name.clone());
                }
            }
            let mut local = bindings.clone();
            for source in select
                .from
                .iter()
                .flat_map(|from| &from.expressions)
                .chain(select.joins.iter().map(|join| &join.this))
            {
                bind_source(source, &mut local, &ctes, sources);
            }
            for child in expression.children() {
                // WITH bodies were visited in declaration order, before the
                // SELECT's local aliases became visible. Skip only those nodes.
                if select
                    .with
                    .as_ref()
                    .is_some_and(|with| with.ctes.iter().any(|cte| std::ptr::eq(child, &cte.this)))
                {
                    continue;
                }
                collect(child, &local, &ctes, sources, columns);
            }
        }
        Expression::Lambda(lambda) => {
            let mut local = bindings.clone();
            for parameter in &lambda.parameters {
                local.insert(parameter.name.clone(), None);
            }
            collect(&lambda.body, &local, ctes, sources, columns);
        }
        Expression::Column(column) => {
            if let Some(Some(source)) = column
                .table
                .as_ref()
                .and_then(|table| bindings.get(&table.name))
            {
                columns
                    .entry(source.clone())
                    .or_default()
                    .insert(column.name.name.clone());
            }
        }
        _ => {
            for child in expression.children() {
                collect(child, bindings, ctes, sources, columns);
            }
        }
    }
}

impl SqlGenerator<'_> {
    // Outer WHERE runs against the projected sources. Resolve semantic
    // dimensions to those inputs without adding them to the SELECT grain.
    // In particular a bare time filter reads the original timestamp even
    // when its selected dimension has a default day/month grain.
    pub(super) fn expand_join_filters(
        &self,
        filters: &[String],
        base: &str,
        paths: &HashMap<String, JoinPath>,
    ) -> Result<Vec<String>> {
        let mut expanded = Vec::with_capacity(filters.len());
        for filter in filters {
            let sql = self.expand_relative_dates(filter);
            let mut replacements = HashMap::new();
            for column in crate::core::outer_semantic_column_references(&sql)? {
                let Some(owner) = column.model.as_deref() else {
                    continue;
                };
                let name = owner.strip_suffix("_cte").unwrap_or(owner);
                let Some(model) = self.graph.get_model(name) else {
                    continue;
                };
                if owner != name && physical_segments(model) {
                    continue;
                }
                let (field, grain) = column
                    .field
                    .rsplit_once("__")
                    .filter(|_| model.get_dimension(&column.field).is_none())
                    .map_or((column.field.as_str(), None), |(field, grain)| {
                        (field, Some(grain))
                    });
                let Some(dimension) = model.get_dimension(field) else {
                    continue;
                };
                let alias = self.model_alias(name);
                let mut source = if dimension.window.is_some() {
                    format!(
                        "{}.{}",
                        self.quote_identifier(&alias),
                        self.quote_identifier(&Self::window_dimension_alias(dimension))
                    )
                } else if crate::core::semantic_key_names(self.graph, model).contains(field) {
                    self.key_sql(model, field, Some(&alias))?
                } else {
                    self.dimension_select_expression(dimension, &alias)?
                };
                if let Some(grain) = grain {
                    self.validate_time_granularity(name, field, grain)?;
                    source = self.date_trunc_sql(grain, &source)?;
                }
                let reference = DimensionRef {
                    model: name.to_owned(),
                    name: field.to_owned(),
                    alias: column.field.clone(),
                    granularity: grain.map(str::to_owned),
                };
                let source = self.matched_dimension_sql(source, &reference, base, paths)?;
                replacements.insert((column.model, column.field), format!("({source})"));
            }
            if replacements.is_empty() {
                expanded.extend(self.expand_filters(std::slice::from_ref(filter))?);
            } else {
                let rendered =
                    self.emit_expression(&crate::core::replace_outer_semantic_columns(
                        parse_semantic_expression(&sql)?,
                        &replacements,
                    )?)?;
                expanded.push(format!("({rendered})"));
            }
        }
        Ok(expanded)
    }

    /// Polyglot's generated child walker includes typed aggregate payloads.
    pub(super) fn query_source_columns(
        &self,
        sql: &str,
    ) -> Result<HashMap<String, HashSet<String>>> {
        let expression = crate::semantic_input::dialects::parse(sql, self.dialect)?;
        let sources = self
            .graph
            .model_instances()
            .map(|name| self.model_alias(name))
            .collect();
        let mut columns = HashMap::new();
        collect(
            &expression,
            &Bindings::new(),
            &HashSet::new(),
            &sources,
            &mut columns,
        );
        Ok(columns)
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn projection_respects_ctes_correlated_sources_and_lambda_parameters() {
        let sql = "WITH sales AS (SELECT s.amount FROM sales AS s)
                   SELECT SUM(o.price) FILTER (WHERE o.active),
                          (SELECT MAX(s.amount) FROM sales AS s WHERE s.amount > o.minimum),
                          list_transform(o.items, lambda o : o.value)
                   FROM orders AS o";
        let expression = crate::semantic_input::dialects::parse(sql, DialectType::DuckDB).unwrap();
        let sources = HashSet::from(["sales".into(), "orders".into()]);
        let mut columns = HashMap::new();
        collect(
            &expression,
            &Bindings::new(),
            &HashSet::new(),
            &sources,
            &mut columns,
        );
        assert_eq!(columns["sales"], HashSet::from(["amount".into()]));
        assert_eq!(
            columns["orders"],
            HashSet::from([
                "price".into(),
                "active".into(),
                "minimum".into(),
                "items".into()
            ])
        );
    }
}
