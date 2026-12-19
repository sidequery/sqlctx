//! Native window plans retain SQL frames and original-row provenance. SQLCtx
//! resolves the measures and definitions; DuckDB lowers frame membership and
//! aggregate ASTs at bind time, using the caller's catalog and transaction.

use super::*;

fn quote_literal(value: &str) -> String {
    format!("'{}'", value.replace('\'', "''"))
}

impl Lowerer<'_, '_> {
    pub(super) fn window_select(
        &mut self,
        mut select: Select,
        sources: &[(String, String)],
        scope_calls: &HashSet<String>,
    ) -> Result<Select> {
        self.require_native_measure_helpers("Window AGGREGATE")?;
        // Keep projected source rows intact for lineage, while evaluating
        // independent CTEs that explicitly compute a measure. Otherwise their
        // private call markers reach the native schema probe as column names.
        if let Some(with) = &mut select.with {
            for cte in &mut with.ctes {
                let mut body = encode(&cte.this)?;
                let explicit = tokens(&self.sql(&cte.this)?, DialectType::DuckDB)?
                    .iter()
                    .any(|token| self.calls.contains_key(&token.text));
                if explicit {
                    self.scopes(&mut body)?;
                    cte.this = decode(body)?;
                }
            }
        }
        let mut source_payloads = Vec::new();
        let mut call_payloads = Vec::new();
        let mut source_keys = HashSet::new();
        let mut replacements = HashMap::new();
        let mut names = scope_calls.iter().collect::<Vec<_>>();
        names.sort();
        for marker in names {
            let call = &self.calls[marker];
            let Some(window) = &call.window else {
                continue;
            };
            let (model_name, alias, metric_name) = self
                .resolve(&call.argument, sources, false)?
                .ok_or_else(|| invalid("Window AGGREGATE requires a known measure"))?;
            let model = self.rewriter.graph.get_model(&model_name).unwrap();
            let declaration = model
                .metadata
                .as_ref()
                .and_then(|metadata| metadata.get("sqlctx_measure_view"));
            let declaration = declaration.ok_or_else(|| {
                invalid("Measure windows require a stored measure-view definition")
            })?;
            let source_sql = declaration["window_source_sql"].as_str().ok_or_else(|| {
                invalid("Measure view lacks its defining window source; recreate the view")
            })?;
            // SQL strings cannot contain NUL, including payloads. Use a length
            // prefix for an unambiguous relation+alias key instead.
            let source_key = format!("{}:{model_name}{alias}", model_name.len());
            if source_keys.insert(source_key.clone()) {
                let dimensions = declaration["window_dimensions"]
                    .as_array()
                    .ok_or_else(|| invalid("Measure view lacks its window dimensions"))?;
                let mut payload = vec![
                    source_key.clone(),
                    model_name.clone(),
                    alias.clone(),
                    source_sql.to_owned(),
                    dimensions.len().to_string(),
                ];
                for dimension in dimensions {
                    payload.push(
                        dimension["name"]
                            .as_str()
                            .ok_or_else(|| invalid("Invalid window dimension name"))?
                            .to_owned(),
                    );
                    payload.push(
                        dimension["sql"]
                            .as_str()
                            .ok_or_else(|| invalid("Invalid window dimension expression"))?
                            .to_owned(),
                    );
                }
                source_payloads.push(payload);
            }
            let measures = declaration["window_measures"]
                .as_array()
                .ok_or_else(|| invalid("Measure view lacks its original measure expressions"))?;
            let measure = measures
                .iter()
                .find(|measure| {
                    measure["name"]
                        .as_str()
                        .is_some_and(|name| name.eq_ignore_ascii_case(&metric_name))
                })
                .and_then(|measure| measure["sql"].as_str())
                .ok_or_else(|| invalid(format!("Missing original expression for {metric_name}")))?;
            // Replace the function name only. Native parsing retains FILTER,
            // argument order, frames, exclusions and named-window references.
            let stream = tokens(window, self.source_dialect)?;
            let function = stream
                .first()
                .ok_or_else(|| invalid("Missing window call"))?;
            let window_sql = format!("{marker}{}", &window[function.span.end..]);
            replacements.insert(marker.clone(), window_sql);
            let modifiers = self.window_modifiers(&call.modifiers)?;
            let mut payload = vec![
                marker.clone(),
                source_key,
                measure.to_owned(),
                call.decoration
                    .clone()
                    .ok_or_else(|| invalid("Missing window aggregate call"))?,
                modifiers.len().to_string(),
            ];
            for modifier in modifiers {
                payload.extend(modifier);
            }
            call_payloads.push(payload);
        }
        self.label_measure_outputs(&mut select)?;
        let normalized = self.sql(&Expression::Select(Box::new(select)))?;
        let stream = tokens(&normalized, DialectType::DuckDB)?;
        let mut scope_sql = String::new();
        let mut cursor = 0;
        for token in stream {
            if let Some(replacement) = replacements.get(&token.text) {
                scope_sql.push_str(&normalized[cursor..token.span.start]);
                scope_sql.push_str(replacement);
                cursor = token.span.end;
            }
        }
        scope_sql.push_str(&normalized[cursor..]);
        let mut payload = vec![scope_sql, source_payloads.len().to_string()];
        for source in source_payloads {
            payload.extend(source);
        }
        payload.push(call_payloads.len().to_string());
        for call in call_payloads {
            payload.extend(call);
        }
        let sql = format!(
            "SELECT * FROM __sqlctx_measure_windows({})",
            payload
                .iter()
                .map(|text| quote_literal(text))
                .collect::<Vec<_>>()
                .join(", ")
        );
        let mut parsed = parse_sql_with_dialect(&sql, DialectType::DuckDB)?;
        let Expression::Select(select) = parsed.remove(0) else {
            unreachable!()
        };
        Ok(*select)
    }

    fn window_modifiers(&self, modifiers: &[String]) -> Result<Vec<Vec<String>>> {
        let mut result = Vec::new();
        for modifier in modifiers {
            let stream = tokens(modifier, self.source_dialect)?;
            let Some(first) = stream.first() else {
                continue;
            };
            let remainder = modifier[first.span.end..].trim();
            match first.text.to_ascii_uppercase().as_str() {
                "VISIBLE" => result.push(vec!["VISIBLE".into(), String::new(), String::new()]),
                "ALL" if remainder.is_empty() => {
                    result.push(vec!["ALL_GLOBAL".into(), String::new(), String::new()])
                }
                "ALL" => {
                    for target in self.all_targets(remainder)? {
                        result.push(vec!["ALL".into(), self.sql(&target)?, String::new()]);
                    }
                }
                "WHERE" => result.push(vec![
                    "WHERE".into(),
                    String::new(),
                    self.window_current(remainder)?,
                ]),
                "SET" => {
                    let normalized = self.window_current(remainder)?;
                    let expression = self.expression(&normalized)?;
                    match expression {
                        Expression::Eq(eq) => result.push(vec![
                            "SET".into(),
                            self.sql(&eq.left)?,
                            self.sql(&eq.right)?,
                        ]),
                        Expression::In(set) if !set.not && !set.expressions.is_empty() => {
                            let values = set
                                .expressions
                                .iter()
                                .map(|value| self.sql(value))
                                .collect::<Result<Vec<_>>>()?;
                            result.push(vec![
                                "SET_IN".into(),
                                self.sql(&set.this)?,
                                format!("({})", values.join(", ")),
                            ]);
                        }
                        _ => {
                            return Err(invalid("Window AT SET requires an equality or an IN list"))
                        }
                    }
                }
                _ => return Err(invalid(format!("Unsupported window modifier: {modifier}"))),
            }
        }
        Ok(result)
    }

    fn window_current(&self, sql: &str) -> Result<String> {
        let stream = tokens(sql, self.source_dialect)?;
        let mut output = String::new();
        let mut cursor = 0;
        let mut index = 0;
        while index + 1 < stream.len() {
            if !matches!(
                stream[index].token_type,
                TokenType::Current | TokenType::Var
            ) || !stream[index].text.eq_ignore_ascii_case("CURRENT")
            {
                index += 1;
                continue;
            }
            let start = index + 1;
            let mut end = start;
            if stream[start].token_type == TokenType::LParen {
                end = matching(&stream, start)?;
            } else if stream
                .get(start + 1)
                .is_some_and(|token| token.token_type == TokenType::LParen)
            {
                end = matching(&stream, start + 1)?;
            } else {
                while stream
                    .get(end + 1)
                    .is_some_and(|token| token.token_type == TokenType::Dot)
                    && end + 2 < stream.len()
                {
                    end += 2;
                }
            }
            output.push_str(&sql[cursor..stream[index].span.start]);
            output.push_str("current(");
            output.push_str(&sql[stream[start].span.start..stream[end].span.end]);
            output.push(')');
            cursor = stream[end].span.end;
            index = end + 1;
        }
        output.push_str(&sql[cursor..]);
        Ok(output)
    }
}
