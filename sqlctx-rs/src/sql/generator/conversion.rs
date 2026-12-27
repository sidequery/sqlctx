//! Qualification boundary for the existing two-event conversion algorithm.
use super::*;

fn unsupported(shape: &str) -> SqlctxError {
    SqlctxError::UnsupportedSemanticFeatures {
        capabilities: vec![format!("metric.conversion_{shape}")],
    }
}

impl SqlGenerator<'_> {
    fn conversion_source_expression(&self, model: &Model, expression: &str) -> Result<String> {
        self.population_source_expression(model, expression, "conversion")
    }

    fn generate_scoped_multistep_conversion(
        &self,
        query: &SemanticQuery,
        reference: &MetricRef,
        dimensions: &[DimensionRef],
        model: &Model,
        metric: &Metric,
    ) -> Result<String> {
        let steps = metric.steps.as_ref().unwrap();
        if steps.len() < 2 || metric.conversion_window.is_some() {
            return Err(SqlctxError::Validation(
                "multi-step conversion requires at least two steps and no conversion_window".into(),
            ));
        }
        if query
            .prepared_policies
            .model_names()
            .any(|name| name != &model.name)
        {
            return Err(unsupported("joined_policy"));
        }
        let entity = metric
            .entity
            .as_deref()
            .ok_or_else(|| unsupported("entity"))?;
        let time = self
            .default_time_dimension(model)
            .ok_or_else(|| unsupported("time_dimension"))?;
        let mut projection = vec![
            format!(
                "{} AS __funnel_entity",
                self.conversion_source_expression(model, entity)?
            ),
            format!(
                "{} AS __funnel_time",
                self.conversion_source_expression(model, &time.name)?
            ),
        ];
        let mut secured = model.clone();
        // The shared sequential generator sees only generated column names;
        // its legacy filter normalization never rewrites caller expressions.
        secured.dimensions = vec![crate::core::Dimension::time("__funnel_time")];
        secured.default_time_dimension = Some("__funnel_time".into());
        let step_names: Vec<_> = (1..=steps.len())
            .map(|index| format!("step_{index}_count"))
            .collect();
        let mut output_names = HashSet::from(["total_entities".to_string()]);
        output_names.extend(step_names.iter().cloned());
        if !output_names.insert(metric.name.to_ascii_lowercase()) {
            return Err(unsupported("output_alias"));
        }
        let mut output = Vec::new();
        let mut inner_dimensions = Vec::new();
        for (index, dimension) in dimensions.iter().enumerate() {
            if dimension.model != model.name || model.get_dimension(&dimension.name).is_none() {
                return Err(unsupported("joined_dimension"));
            }
            if !output_names.insert(dimension.alias.to_ascii_lowercase()) {
                return Err(unsupported("output_alias"));
            }
            let expression = self.conversion_source_expression(model, &dimension.name)?;
            let internal = format!("__funnel_group_{index}");
            projection.push(format!("{expression} AS {internal}"));
            let mut group_dimension = crate::core::Dimension::categorical(&internal);
            if let Some(grain) = &dimension.granularity {
                // Bucket in the first-step grouping, matching the sequential
                // planner's source grain. Pre-bucketing the repeated source can
                // give DuckDB incorrect NULL ordering statistics through joins.
                group_dimension.sql = Some(self.date_trunc_sql(grain, &internal)?);
            }
            secured.dimensions.push(group_dimension);
            inner_dimensions.push(DimensionRef {
                model: model.name.clone(),
                name: internal.clone(),
                alias: internal.clone(),
                granularity: None,
            });
            output.push(format!(
                "{internal} AS {}",
                self.population_identifier(&dimension.alias)
            ));
        }
        // Step predicates refer to physical source columns in the Python contract.
        // Resolve only owner qualifiers, preserving literals and guarding row scope.
        let mut physical = model.clone();
        physical.dimensions.clear();
        let mut inner_metric = metric.clone();
        inner_metric.entity = Some("__funnel_entity".into());
        inner_metric.name = "__funnel_result".into();
        inner_metric.filters.clear();
        let mut inner_steps = Vec::new();
        for (index, step) in steps.iter().enumerate() {
            let expression = self.conversion_source_expression(&physical, step)?;
            let internal = format!("__funnel_step_{index}");
            projection.push(format!("({expression}) AS {internal}"));
            inner_steps.push(internal);
        }
        inner_metric.steps = Some(inner_steps);
        let filters: Vec<_> = query
            .filters
            .iter()
            .cloned()
            .chain(self.resolve_segments(&query.segments, query.parameter_values.as_ref())?)
            .chain(metric.filters.iter().cloned())
            .collect();
        let mut predicates = Vec::new();
        for filter in &filters {
            for column in semantic_column_references(filter)? {
                if model.get_metric(&column.field).is_some()
                    || self.graph.get_metric(&column.field).is_some()
                {
                    return Err(unsupported("aggregate_filter"));
                }
            }
            predicates.push(format!(
                "({})",
                self.conversion_source_expression(model, filter)?
            ));
        }
        predicates.extend(
            query
                .prepared_policies
                .filters_for_model(&model.name)
                .map(|predicate| format!("({predicate})")),
        );
        let restriction = if predicates.is_empty() {
            String::new()
        } else {
            format!(" WHERE {}", predicates.join(" AND "))
        };
        secured.sql = Some(format!(
            "SELECT {} FROM {}{restriction}",
            projection.join(", "),
            self.model_from_clause(model, Some("t"))
        ));
        secured.table = None;
        let inner = self.generate_multistep_conversion_query(
            &secured,
            &inner_metric,
            reference,
            &inner_dimensions,
            &[],
            &[],
            None,
            None,
        )?;
        output.push("total_entities".into());
        output.extend(step_names.iter().cloned());
        output.push(format!(
            "__funnel_result AS {}",
            self.population_identifier(&metric.name)
        ));
        let mut sql = format!(
            "SELECT {} FROM ({inner}) AS funnel_result",
            output.join(", ")
        );
        let names: Vec<_> = dimensions
            .iter()
            .map(|dimension| dimension.alias.as_str())
            .chain(["total_entities", metric.name.as_str()])
            .chain(step_names.iter().map(String::as_str))
            .collect();
        let order = self.population_order(&query.order_by, &names, "conversion")?;
        if !order.is_empty() {
            sql.push_str(&format!(" ORDER BY {order}"));
        }
        if let Some(limit) = query.limit {
            sql.push_str(&format!(" LIMIT {limit}"));
        }
        if let Some(offset) = query.offset {
            sql.push_str(&format!(" OFFSET {offset}"));
        }
        Ok(sql)
    }

    pub(super) fn generate_scoped_conversion(
        &self,
        query: &SemanticQuery,
        reference: &MetricRef,
        dimensions: &[DimensionRef],
    ) -> Result<String> {
        if !query.table_calculations.is_empty() {
            return Err(unsupported("query_shape"));
        }
        let model = self
            .graph
            .get_model(&reference.model)
            .ok_or_else(|| unsupported("owner"))?;
        let metric = self.metric_for_ref(reference)?;
        if let Some(entity) = &metric.entity {
            self.validate_identifier(entity, "entity")?;
        }
        if metric.steps.is_some() {
            return self
                .generate_scoped_multistep_conversion(query, reference, dimensions, model, metric);
        }
        let entity = metric
            .entity
            .as_deref()
            .ok_or_else(|| unsupported("entity"))?;
        // Python's two-event algorithm selects the last declared time field;
        // multi-step conversion separately uses the model's default time field.
        let time = model
            .dimensions
            .iter()
            .rev()
            .find(|dimension| dimension.r#type == crate::core::DimensionType::Time)
            .ok_or_else(|| unsupported("time_dimension"))?;
        let event = model
            .dimensions
            .iter()
            .rev()
            .find(|dimension| {
                let name = dimension.name.to_lowercase();
                name.contains("event") && name.contains("type")
            })
            .ok_or_else(|| unsupported("event_type_dimension"))?;
        let mut projection = vec![
            format!(
                "{} AS __funnel_entity",
                self.conversion_source_expression(model, entity)?
            ),
            format!(
                "{} AS __funnel_time",
                self.conversion_source_expression(model, &time.name)?
            ),
            format!(
                "{} AS __funnel_event_type",
                self.conversion_source_expression(model, &event.name)?
            ),
        ];
        let mut aliases = HashSet::new();
        for dimension in dimensions {
            if dimension.model != model.name || model.get_dimension(&dimension.name).is_none() {
                return Err(unsupported("joined_dimension"));
            }
            if !aliases.insert(dimension.alias.to_ascii_lowercase()) {
                return Err(unsupported("output_alias"));
            }
        }
        if aliases.contains(&metric.name.to_ascii_lowercase()) {
            return Err(unsupported("output_alias"));
        }
        if query
            .prepared_policies
            .model_names()
            .any(|name| name != &model.name)
        {
            return Err(unsupported("joined_policy"));
        }
        let model_alias = self.model_alias(&model.name);
        let segment_filters =
            self.resolve_segments(&query.segments, query.parameter_values.as_ref())?;
        for (filter, is_segment) in query
            .filters
            .iter()
            .map(|f| (f, false))
            .chain(segment_filters.iter().map(|f| (f, true)))
            .chain(metric.filters.iter().map(|f| (f, false)))
        {
            for column in semantic_column_references(filter)? {
                if column.model.as_ref().is_some_and(|owner| {
                    owner != &model.name && !(is_segment && owner == &model_alias)
                }) {
                    return Err(unsupported("joined_filter"));
                }
                if model.get_metric(&column.field).is_some()
                    || self.graph.get_metric(&column.field).is_some()
                {
                    return Err(unsupported("aggregate_filter"));
                }
            }
        }
        let filters: Vec<_> = query
            .filters
            .iter()
            .cloned()
            .chain(segment_filters)
            .collect();
        let names: Vec<_> = dimensions
            .iter()
            .map(|dimension| dimension.alias.as_str())
            .chain(std::iter::once(metric.name.as_str()))
            .collect();
        let ordering = self.population_order(&query.order_by, &names, "conversion")?;
        let window = metric
            .conversion_window
            .as_deref()
            .filter(|window| !window.is_empty())
            .unwrap_or("7 days");
        let parts: Vec<_> = window.split_whitespace().collect();
        if !(1..=2).contains(&parts.len()) {
            return Err(SqlctxError::Validation(
                "conversion_window requires a number and optional unit".into(),
            ));
        }
        self.validate_interval_parts(parts[0], parts.get(1).copied().unwrap_or("days"))?;

        // Resolve caller/metric filters once, preserving SQL literals. The legacy
        // filter helper rewrites text, so it must never see these physical predicates.
        let mut predicates = Vec::new();
        for filter in filters.iter().chain(&metric.filters) {
            predicates.push(format!(
                "({})",
                self.conversion_source_expression(model, filter)?
            ));
        }
        predicates.extend(
            query
                .prepared_policies
                .filters_for_model(&model.name)
                .map(|predicate| format!("({predicate})")),
        );
        let mut secured = model.clone();
        secured.dimensions = vec![
            crate::core::Dimension::time("__funnel_time"),
            crate::core::Dimension::categorical("__funnel_event_type"),
        ];
        secured.default_time_dimension = Some("__funnel_time".into());
        let mut inner_dimensions = Vec::new();
        let mut output = Vec::new();
        for (index, dimension) in dimensions.iter().enumerate() {
            let mut expression = self.conversion_source_expression(model, &dimension.name)?;
            if let Some(grain) = &dimension.granularity {
                expression = self.date_trunc_sql(grain, &expression)?;
            }
            let name = format!("__funnel_group_{index}");
            projection.push(format!("{expression} AS {name}"));
            secured
                .dimensions
                .push(crate::core::Dimension::categorical(&name));
            inner_dimensions.push(DimensionRef {
                model: model.name.clone(),
                name: name.clone(),
                alias: name.clone(),
                granularity: None,
            });
            output.push(format!(
                "{name} AS {}",
                self.population_identifier(&dimension.alias)
            ));
        }
        let restriction = if predicates.is_empty() {
            String::new()
        } else {
            format!(" WHERE {}", predicates.join(" AND "))
        };
        secured.sql = Some(format!(
            "SELECT {} FROM {}{restriction}",
            projection.join(", "),
            self.model_from_clause(model, Some("t"))
        ));
        secured.table = None;
        let mut inner_metric = metric.clone();
        inner_metric.name = "__funnel_result".into();
        inner_metric.entity = Some("__funnel_entity".into());
        inner_metric.filters.clear();
        // The Python handoff keeps an empty base population's rate undefined.
        // Native metrics retain their fill at the ratio expression, including
        // when policies or segments require this scoped projection.
        if self.graph.has_strict_metric_scope() {
            inner_metric.fill_nulls_with = None;
        }
        secured.metrics = vec![inner_metric];
        // This inner projection exposes only the funnel columns. Source
        // rollups reference measures that no longer exist on this model.
        secured.pre_aggregations.clear();
        let mut graph = self.graph.clone();
        graph.replace_model(secured)?;
        let inner_reference = MetricRef {
            model: model.name.clone(),
            name: "__funnel_result".into(),
            alias: "__funnel_result".into(),
            graph_metric: false,
        };
        let inner = SqlGenerator::new(&graph)
            .with_dialect(self.dialect)
            .with_timezone(self.timezone.clone())
            .generate_conversion_query(&inner_reference, &inner_dimensions, &[], &[], None, None)?;
        output.push(format!(
            "__funnel_result AS {}",
            self.population_identifier(&metric.name)
        ));
        let mut sql = format!(
            "SELECT {} FROM ({inner}) AS funnel_result",
            output.join(", ")
        );
        if !ordering.is_empty() {
            sql.push_str(&format!(" ORDER BY {ordering}"));
        }
        self.append_limit_offset(&mut sql, query.limit, query.offset, !ordering.is_empty());
        Ok(sql)
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn both_conversion_algorithms_accept_null_ordering_but_reject_nonoutputs() {
        crate::semantic_input::with_semantic_stack(|| {
            for multistep in [false, true] {
                let mut metric = Metric::new("funnel");
                metric.r#type = MetricType::Conversion;
                metric.entity = Some("user_id".into());
                if multistep {
                    metric.steps = Some(vec![
                        "event_type = 'signup'".into(),
                        "event_type = 'buy'".into(),
                    ]);
                } else {
                    metric.base_event = Some("signup".into());
                    metric.conversion_event = Some("buy".into());
                }
                let mut graph = SemanticGraph::new();
                graph
                    .add_model(
                        Model::new("events", "id")
                            .with_table("events")
                            .with_dimension(crate::core::Dimension::time("timestamp"))
                            .with_dimension(crate::core::Dimension::categorical("event_type"))
                            .with_metric(metric),
                    )
                    .unwrap();
                let generator = SqlGenerator::new(&graph);
                let reference = MetricRef {
                    model: "events".into(),
                    name: "funnel".into(),
                    alias: "funnel".into(),
                    graph_metric: false,
                };
                for suffix in ["ASC NULLS FIRST", "DESC NULLS LAST", "NULLS LAST"] {
                    let query =
                        SemanticQuery::new().with_order_by(vec![format!("events.funnel {suffix}")]);
                    let sql = generator
                        .generate_scoped_conversion(&query, &reference, &[])
                        .unwrap();
                    assert!(
                        sql.contains(&format!("ORDER BY \"funnel\" {suffix}")),
                        "{sql}"
                    );
                    polyglot_sql::parse_one(&sql, DialectType::DuckDB).unwrap();
                }
                for field in [
                    "funnel; SELECT 2",
                    "funnel DESC LIMIT 1",
                    "random()",
                    "missing",
                ] {
                    let query = SemanticQuery::new().with_order_by(vec![field.into()]);
                    assert!(matches!(
                        generator.generate_scoped_conversion(&query, &reference, &[]),
                        Err(SqlctxError::UnsupportedSemanticFeatures { capabilities })
                            if capabilities == vec!["metric.conversion_order_by"]
                    ));
                }
            }
            Ok(())
        })
        .unwrap();
    }

    #[test]
    fn multistep_requires_a_time_dimension() {
        let mut metric = Metric::new("funnel");
        metric.r#type = MetricType::Conversion;
        metric.entity = Some("user_id".into());
        metric.steps = Some(vec![
            "event_type = 'signup'".into(),
            "event_type = 'buy'".into(),
        ]);
        let mut graph = SemanticGraph::new();
        graph
            .add_model(
                Model::new("events", "id")
                    .with_table("events")
                    .with_metric(metric),
            )
            .unwrap();
        let reference = MetricRef {
            model: "events".into(),
            name: "funnel".into(),
            alias: "funnel".into(),
            graph_metric: false,
        };
        assert!(
            matches!(SqlGenerator::new(&graph).generate_scoped_conversion(&SemanticQuery::new(), &reference, &[]), Err(SqlctxError::UnsupportedSemanticFeatures { capabilities }) if capabilities == vec!["metric.conversion_time_dimension"])
        );
    }
}
