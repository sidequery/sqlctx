//! Detached native syntax still participates in lexical CTE name binding.
use super::*;
use std::ops::Range;

#[derive(Clone, Copy)]
enum Field {
    Decoration,
    Window,
    Modifier(usize),
}

struct Fragment {
    field: Field,
    text: String,
    queries: Vec<Range<usize>>,
}

struct Payload {
    fragments: Vec<Fragment>,
    carrier: Value,
}

fn subqueries(sql: &str, dialect: DialectType) -> Result<Vec<Range<usize>>> {
    let stream = tokens(sql, dialect)?;
    let mut ranges = Vec::new();
    let mut i = 0;
    while i + 1 < stream.len() {
        if stream[i].token_type == TokenType::LParen
            && (stream[i + 1].text.eq_ignore_ascii_case("SELECT")
                || stream[i + 1].text.eq_ignore_ascii_case("WITH")
                || stream[i + 1].text.eq_ignore_ascii_case("FROM"))
        {
            let end = matching(&stream, i)?;
            ranges.push(stream[i].span.start..stream[end].span.end);
            i = end + 1;
        } else {
            i += 1;
        }
    }
    Ok(ranges)
}

impl Lowerer<'_, '_> {
    pub(super) fn rename_payload_ctes(&mut self, statement: Expression) -> Result<Expression> {
        let mut payloads = HashMap::new();
        for (marker, call) in &self.calls {
            let mut fields = Vec::new();
            if let Some(text) = &call.decoration {
                fields.push((Field::Decoration, text));
            }
            if let Some(text) = &call.window {
                fields.push((Field::Window, text));
            }
            for (index, text) in call.modifiers.iter().enumerate() {
                fields.push((Field::Modifier(index), text));
            }
            let mut fragments = Vec::new();
            let mut arguments = Vec::new();
            for (field, text) in fields {
                let queries = subqueries(text, self.source_dialect)?;
                if queries.is_empty() {
                    continue;
                }
                for query in &queries {
                    arguments.push(text[query.clone()].to_owned());
                }
                fragments.push(Fragment {
                    field,
                    text: text.clone(),
                    queries,
                });
            }
            if !arguments.is_empty() {
                // The carrier occupies the original call's scope, so the
                // existing scope walker handles shadowing and recursive WITH
                // exactly as it does for ordinary scalar subqueries.
                let carrier =
                    self.authored_expression(&format!("{marker}({})", arguments.join(", ")))?;
                payloads.insert(
                    marker.clone(),
                    Payload {
                        fragments,
                        carrier: encode(carrier)?,
                    },
                );
            }
        }
        if payloads.is_empty() {
            return self.rewriter.rename_user_ctes(statement);
        }
        let mut value = encode(statement)?;
        fn expose(value: &mut Value, payloads: &HashMap<String, Payload>) -> Result<()> {
            if value.as_object().is_some_and(is_reference_node) {
                if let Some((None, name)) = reference(&decode(value.clone())?) {
                    if let Some(payload) = payloads.get(&name) {
                        *value = payload.carrier.clone();
                        return Ok(());
                    }
                }
            }
            match value {
                Value::Object(fields) => {
                    for child in fields.values_mut() {
                        expose(child, payloads)?;
                    }
                }
                Value::Array(children) => {
                    for child in children {
                        expose(child, payloads)?;
                    }
                }
                _ => {}
            }
            Ok(())
        }
        expose(&mut value, &payloads)?;
        let renamed = self.rewriter.rename_user_ctes(decode(value)?)?;
        let mut value = encode(renamed)?;
        self.restore_payloads(&mut value, &payloads)?;
        decode(value)
    }

    fn restore_payloads(
        &mut self,
        value: &mut Value,
        payloads: &HashMap<String, Payload>,
    ) -> Result<()> {
        if value.get("function").is_some() {
            if let Expression::Function(function) = decode(value.clone())? {
                let marker = function.name.to_ascii_lowercase();
                if let Some(payload) = payloads.get(&marker) {
                    let mut arguments = function.args.iter();
                    let mut replacements = Vec::new();
                    for fragment in &payload.fragments {
                        let mut text = String::new();
                        let mut cursor = 0;
                        for query in &fragment.queries {
                            let argument = arguments
                                .next()
                                .ok_or_else(|| invalid("Missing native syntax subquery"))?;
                            text.push_str(&fragment.text[cursor..query.start]);
                            text.push_str(
                                &polyglot_generate(argument, self.source_dialect)
                                    .map_err(|error| invalid(error.to_string()))?,
                            );
                            cursor = query.end;
                        }
                        text.push_str(&fragment.text[cursor..]);
                        replacements.push((fragment.field, text));
                    }
                    let call = self
                        .calls
                        .get_mut(&marker)
                        .expect("registered native syntax call");
                    for (field, text) in replacements {
                        match field {
                            Field::Decoration => call.decoration = Some(text),
                            Field::Window => call.window = Some(text),
                            Field::Modifier(index) => call.modifiers[index] = text,
                        }
                    }
                    *value = encode(self.expression(&marker)?)?;
                    return Ok(());
                }
            }
        }
        match value {
            Value::Object(fields) => {
                for child in fields.values_mut() {
                    self.restore_payloads(child, payloads)?;
                }
            }
            Value::Array(children) => {
                for child in children {
                    self.restore_payloads(child, payloads)?;
                }
            }
            _ => {}
        }
        Ok(())
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn detached_filter_uses_the_consumers_renamed_cte() {
        let graph = crate::core::SemanticGraph::new();
        let rewriter = QueryRewriter::new(&graph);
        let mut lowerer = Lowerer {
            rewriter: &rewriter,
            source_dialect: DialectType::DuckDB,
            calls: HashMap::new(),
            reserved: HashSet::new(),
            changed: false,
        };
        let (sql, _) = lowerer.normalize("WITH chosen AS (SELECT 1 AS id) SELECT AGGREGATE(revenue) FILTER (WHERE EXISTS (SELECT 1 FROM chosen c WHERE c.id=r.id)) OVER () FROM orders r").unwrap();
        let statement = parse_sql_with_dialect(&sql, DialectType::DuckDB)
            .unwrap()
            .remove(0);
        let Expression::Select(select) = lowerer.rename_payload_ctes(statement).unwrap() else {
            panic!("SELECT expected")
        };
        let cte = &select.with.as_ref().unwrap().ctes[0].alias.name;
        let window = lowerer
            .calls
            .values()
            .next()
            .unwrap()
            .window
            .as_ref()
            .unwrap();
        assert!(window.contains(&format!("FROM {cte}")), "{window}");
        assert!(!window.contains("FROM chosen"), "{window}");
    }
}
