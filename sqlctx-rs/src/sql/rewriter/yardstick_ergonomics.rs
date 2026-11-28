//! Public names and diagnostics for native measure views.
use super::*;

impl Lowerer<'_, '_> {
    pub(super) fn label_measure_outputs(&self, select: &mut Select) -> Result<()> {
        let mut reserved = select
            .expressions
            .iter()
            .filter_map(|projection| match projection {
                Expression::Alias(alias) => Some(alias.alias.name.to_ascii_lowercase()),
                other => output_identifier(other)
                    .filter(|name| !self.calls.contains_key(&name.name))
                    .map(|name| name.name.to_ascii_lowercase()),
            })
            .collect::<HashSet<_>>();
        for projection in &mut select.expressions {
            let Some((None, marker)) = reference(projection) else {
                continue;
            };
            let Some(call) = self.calls.get(&marker) else {
                continue;
            };
            let Some(measure) = &call.output_name else {
                continue;
            };
            let mut name = measure.clone();
            let mut suffix = 2;
            while !reserved.insert(name.to_ascii_lowercase()) {
                name = format!("{measure}_{suffix}");
                suffix += 1;
            }
            *projection = Expression::Alias(Box::new(Alias::new(
                projection.clone(),
                Identifier::quoted(name),
            )));
        }
        Ok(())
    }

    pub(super) fn validate_all_dimension(
        &self,
        model_name: &str,
        alias: &str,
        target: Expression,
        groups: &[Expression],
        context_aliases: &HashMap<String, String>,
    ) -> Result<Expression> {
        let model = self.rewriter.graph.get_model(model_name).unwrap();
        // Imported wildcard models intentionally have an open physical schema.
        // Native declarations have the complete exposed dimension list.
        if model
            .metadata
            .as_ref()
            .and_then(|metadata| metadata.get("sqlctx_measure_view"))
            .is_none()
        {
            return Ok(target);
        }
        let mut group_columns = HashSet::new();
        for group in groups {
            map_columns(&mut encode(group)?, &mut |node| {
                if let Some((table, name)) = reference(&node) {
                    group_columns.insert((
                        table.map(|name| name.to_ascii_lowercase()),
                        name.to_ascii_lowercase(),
                    ));
                }
                Ok(node)
            })?;
        }
        let mut value = encode(target)?;
        map_columns(&mut value, &mut |node| {
            let Some((qualifier, name)) = reference(&node) else {
                return Ok(node);
            };
            // Foreign joined relations own their own namespaces. This model's
            // closed field list cannot validate their columns.
            if qualifier.as_ref().is_some_and(|table| {
                !table.eq_ignore_ascii_case(alias) && !table.eq_ignore_ascii_case(model_name)
            }) {
                return Ok(node);
            }
            if model
                .dimensions
                .iter()
                .any(|dimension| dimension.name.eq_ignore_ascii_case(&name))
            {
                return Ok(node);
            }
            if qualifier.is_none() {
                if let Some((expression, _)) = context_aliases
                    .iter()
                    .find(|(_, output)| output.eq_ignore_ascii_case(&name))
                {
                    return self.expression(expression);
                }
            }
            if group_columns.iter().any(|(table, column)| {
                column.eq_ignore_ascii_case(&name)
                    && qualifier.as_ref().is_none_or(|qualifier| {
                        table
                            .as_ref()
                            .is_some_and(|table| table.eq_ignore_ascii_case(qualifier))
                    })
            }) {
                return Ok(node);
            }
            let dimensions = model
                .dimensions
                .iter()
                .map(|dimension| dimension.name.as_str())
                .collect::<Vec<_>>()
                .join(", ");
            Err(SqlctxError::YardstickBinding(format!(
                "Unknown dimension '{}' in AT ALL. Available dimensions: {}",
                name,
                if dimensions.is_empty() {
                    "(none)"
                } else {
                    &dimensions
                },
            )))
        })?;
        decode(value)
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::core::{Dimension, Metric, Model, SemanticGraph};

    fn graph() -> SemanticGraph {
        let mut model = Model::new("sales_v", "id")
            .with_table("raw_sales")
            .with_dimension(Dimension::categorical("region"))
            .with_metric(Metric::sum("revenue", "amount"));
        model.metadata = Some(serde_json::json!({
            "yardstick": {},
            "sqlctx_measure_view": {"projection_order": ["region", "revenue"]}
        }));
        let mut graph = SemanticGraph::new();
        graph.add_model(model).unwrap();
        graph
    }

    #[test]
    fn unknown_all_dimension_reports_the_public_field_list() {
        let graph = graph();
        let rewriter = QueryRewriter::new(&graph);
        for target in ["nope", "s.nope", "upper(nope)"] {
            let error = rewriter
                .rewrite(&format!(
                "SELECT region, AGGREGATE(revenue) AT (ALL {target}) FROM sales_v s GROUP BY region"
            ))
                .unwrap_err()
                .to_string();
            assert!(error.contains("Unknown dimension 'nope'"), "{error}");
            assert!(error.contains("Available dimensions: region"), "{error}");
        }
    }

    #[test]
    fn all_dimensions_accept_formulas_case_and_group_output_aliases() {
        let graph = graph();
        let rewriter = QueryRewriter::new(&graph);
        for sql in [
            "SELECT region, AGGREGATE(revenue) AT (ALL REGION) FROM sales_v",
            "SELECT upper(region), AGGREGATE(revenue) AT (ALL upper(region)) FROM sales_v",
            "SELECT region AS area, AGGREGATE(revenue) AT (ALL area) FROM sales_v",
            "SELECT s.region, AGGREGATE(s.revenue) AT (ALL s.region) FROM sales_v s JOIN (SELECT 'west' AS region) j ON s.region=j.region GROUP BY s.region",
            "WITH scoped AS (SELECT * FROM sales_v) SELECT region, AGGREGATE(revenue) AT (ALL region) FROM scoped",
        ] {
            rewriter.rewrite(sql).unwrap_or_else(|error| panic!("{sql}: {error}"));
        }
        let output = rewriter
            .rewrite("SELECT region AS area, AGGREGATE(revenue) AT (ALL area) FROM sales_v")
            .unwrap();
        assert!(!output.contains("IS NOT DISTINCT FROM"), "{output}");
    }

    #[test]
    fn direct_measure_output_names_preserve_explicit_aliases_and_avoid_collisions() {
        let graph = graph();
        let output = QueryRewriter::new(&graph).rewrite(
            "SELECT AGGREGATE(revenue), AGGREGATE(revenue) AT (ALL), AGGREGATE(revenue) AS revenue FROM sales_v"
        ).unwrap();
        let Expression::Select(select) = parse_sql_with_dialect(&output, DialectType::DuckDB)
            .unwrap()
            .remove(0)
        else {
            panic!("SELECT expected")
        };
        let names = select
            .expressions
            .iter()
            .map(|expression| {
                let Expression::Alias(alias) = expression else {
                    panic!("Missing public alias: {output}")
                };
                alias.alias.name.as_str()
            })
            .collect::<Vec<_>>();
        assert_eq!(names, ["revenue_2", "revenue_3", "revenue"]);
    }
}
