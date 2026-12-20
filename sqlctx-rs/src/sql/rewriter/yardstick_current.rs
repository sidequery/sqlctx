//! Resolve typed CURRENT evidence before replacing a filter dimension.
use super::*;
use crate::core::Model;
use std::collections::BTreeMap;

fn finite_choices(term: &Expression) -> Option<Vec<&Expression>> {
    match term {
        Expression::Paren(paren) => finite_choices(&paren.this),
        Expression::Boolean(boolean) if !boolean.value => Some(Vec::new()),
        Expression::Null(_) => Some(Vec::new()),
        Expression::Or(or) => {
            let mut values = finite_choices(&or.left)?;
            values.extend(finite_choices(&or.right)?);
            Some(values)
        }
        Expression::Eq(eq) | Expression::NullSafeEq(eq) => {
            let value = if reference(&eq.left).is_some() {
                &eq.right
            } else if reference(&eq.right).is_some() {
                &eq.left
            } else {
                return None;
            };
            (!value.dfs().any(|node| reference(node).is_some())).then(|| vec![value])
        }
        Expression::In(set)
            if !set.not
                && !set.expressions.is_empty()
                && reference(&set.this).is_some()
                && set
                    .expressions
                    .iter()
                    .all(|item| !item.dfs().any(|node| reference(node).is_some())) =>
        {
            Some(set.expressions.iter().collect())
        }
        Expression::Between(range)
            if !range.not
                && range.low == range.high
                && reference(&range.this).is_some()
                && !range.low.dfs().any(|node| reference(node).is_some()) =>
        {
            Some(vec![&range.low])
        }
        _ => None,
    }
}

impl Lowerer<'_, '_> {
    pub(super) fn current_choices(
        &self,
        model: &Model,
        alias: &str,
        predicates: &[(Expression, HashSet<String>)],
        sets: &BTreeMap<String, String>,
        effective: &mut HashMap<String, Expression>,
    ) -> Result<()> {
        fn terms<'a>(value: &'a Expression, out: &mut Vec<&'a Expression>) {
            match value {
                Expression::And(binary) => {
                    terms(&binary.left, out);
                    terms(&binary.right, out);
                }
                Expression::Paren(paren) => terms(&paren.this, out),
                other => out.push(other),
            }
        }
        let source = model
            .metadata
            .as_ref()
            .and_then(|metadata| metadata["yardstick"]["visible_source_sql"].as_str())
            .or(model.sql.as_deref())
            .map(|sql| format!("({sql})"))
            .unwrap_or_else(|| model.table_name().to_owned());
        let mut evidence: HashMap<String, (Expression, Vec<Expression>)> = HashMap::new();
        let mut constants = Vec::new();
        for (predicate, removed) in predicates {
            let mut clauses = Vec::new();
            terms(predicate, &mut clauses);
            for clause in clauses {
                // Evidence must not evaluate the caller's volatile predicate
                // a second time, even if its result happens to be a singleton.
                if membership::volatile(&self.sql(clause)?)? {
                    continue;
                }
                let mut columns = Vec::new();
                map_columns(&mut encode(clause)?, &mut |node| {
                    if !columns.contains(&node) {
                        columns.push(node.clone());
                    }
                    Ok(node)
                })?;
                if columns.is_empty() && Self::repeatable_at_filter(clause) {
                    if !matches!(clause, Expression::Boolean(boolean) if boolean.value) {
                        constants.push((self.sql(clause)?, removed));
                    }
                    continue;
                }
                let [column] = columns.as_slice() else {
                    continue;
                };
                if let Some((Some(table), _)) = reference(column) {
                    if !table.eq_ignore_ascii_case(&model.name)
                        && !table.eq_ignore_ascii_case(alias)
                        && !table.eq_ignore_ascii_case("_inner")
                    {
                        continue;
                    }
                }
                let key = self.signature(column.clone())?;
                if removed.contains(&key) {
                    continue;
                }
                let clause = self.remap(clause.clone(), &[&model.name, alias], "_inner", true)?;
                evidence
                    .entry(key)
                    .or_insert_with(|| (column.clone(), Vec::new()))
                    .1
                    .push(clause);
            }
        }
        for (key, sql) in sets {
            let condition = self.expression(sql)?;
            let target = match &condition {
                Expression::In(set) => &set.this,
                Expression::NullSafeEq(eq) => &eq.left,
                _ => continue,
            };
            evidence
                .entry(key.clone())
                .or_insert_with(|| (target.clone(), Vec::new()))
                .1
                .insert(0, condition);
        }
        for (key, (column, terms)) in evidence {
            // A range alone cannot prove CURRENT. The matching rows in the
            // fact table may happen to have only one value, or none at all.
            let bounded = terms.iter().enumerate().find_map(|(index, term)| {
                // SET operands are already bound to the outer group,
                // including CURRENT captured in a preceding modifier.
                let values = if index == 0 && sets.contains_key(&key) {
                    match term {
                        Expression::In(set) => Some(set.expressions.iter().collect()),
                        Expression::NullSafeEq(eq) => Some(vec![&eq.right]),
                        _ => None,
                    }
                } else {
                    finite_choices(term)
                };
                values.map(|values| (index, values))
            });
            // Distinct bound expressions may still evaluate to the same
            // value. Prefer a proven finite domain from a different term
            // so a wider BETWEEN only restricts that domain. When only
            // BETWEEN terms exist, collect all of them so a narrower or
            // kissing range (e.g. BETWEEN 2020 AND 2024 AND BETWEEN 2024 AND 2025)
            // still proves CURRENT.
            let (skip_index, values, between_highs) = if let Some((index, values)) = bounded {
                (Some(index), values, Vec::new())
            } else {
                let ranges = terms
                    .iter()
                    .filter_map(|term| {
                        let Expression::Between(range) = term else {
                            return None;
                        };
                        if range.not
                            || reference(&range.this).is_none()
                            || range
                                .low
                                .dfs()
                                .chain(range.high.dfs())
                                .any(|node| reference(node).is_some())
                        {
                            return None;
                        }
                        Some((&range.low, &range.high))
                    })
                    .collect::<Vec<_>>();
                if ranges.is_empty() {
                    continue;
                }
                let lows = ranges.iter().map(|(low, _)| *low).collect::<Vec<_>>();
                let highs = ranges.iter().map(|(_, high)| *high).collect::<Vec<_>>();
                (None, lows, highs)
            };
            let values = values
                .into_iter()
                .map(|value| self.sql(value))
                .collect::<Result<Vec<_>>>()?
                .join(", ");
            let target = self.sql(&self.remap(column, &[&model.name, alias], "_inner", true)?)?;
            // CAST_TO_TYPE retains the physical type but loses a projected
            // COLLATE clause. Restore it before comparing or deduplicating.
            let mut typed = "TRY(CAST_TO_TYPE(choice, witness))".to_owned();
            if let Some(dimension) = model
                .get_dimension(&key)
                .filter(|_| membership::projected(model))
            {
                if let Expression::Collation(mut collation) =
                    self.expression(dimension.sql_expr())?
                {
                    collation.this = self.expression(&typed)?;
                    typed = self.sql(&Expression::Collation(collation))?;
                }
            }
            let mut checks = vec![
                if skip_index.is_some_and(|index| {
                    matches!(terms[index], Expression::Or(_) | Expression::NullSafeEq(_))
                }) {
                    "choice IS NOT DISTINCT FROM typed"
                } else {
                    "choice = typed"
                }
                .to_owned(),
                // A numeric comparison on text can match both '1' and '01'.
                "typeof(typed) <> 'VARCHAR' OR typeof(choice) = 'VARCHAR' OR choice IS NULL"
                    .to_owned(),
                // Promotion to FLOAT or DOUBLE may map an adjacent integer
                // onto the same choice even when the cast back is exact.
                "CASE WHEN typeof(typed) IN ('INTEGER','UINTEGER','BIGINT','UBIGINT','HUGEINT','UHUGEINT') \
                 AND typeof(choice) IN ('FLOAT','DOUBLE') AND choice IS NOT NULL THEN \
                 TRY(CAST(typed AS HUGEINT) - 1) IS DISTINCT FROM choice \
                 AND TRY(CAST(typed AS HUGEINT) + 1) IS DISTINCT FROM choice ELSE TRUE END"
                    .to_owned(),
            ];
            if !between_highs.is_empty() {
                let high_checks = between_highs
                    .into_iter()
                    .map(|high| Ok(format!("converted.typed = ({})", self.sql(high)?)))
                    .collect::<Result<Vec<_>>>()?;
                checks.push(format!("({})", high_checks.join(" OR ")));
            }
            checks.extend(
                constants
                    .iter()
                    .filter_map(|(sql, removed)| (!removed.contains(&key)).then_some(sql.clone())),
            );
            for (position, term) in terms.iter().enumerate() {
                if skip_index == Some(position) && !matches!(term, Expression::Or(_)) {
                    continue;
                }
                let mut probe = encode(term)?;
                map_columns(&mut probe, &mut |node| {
                    if self.signature(node.clone())? == key {
                        return Ok(Expression::qualified_column("converted", "typed"));
                    }
                    Ok(node)
                })?;
                checks.push(self.sql(&decode(probe)?)?);
            }
            // Cast first to deduplicate equivalent literals (2, 2.0, '2').
            // The equality check rejects lossy conversions such as 1.5 to 2.
            let sql = format!(
                "(SELECT CASE WHEN COUNT(*) = 1 THEN ANY_VALUE(typed) END \
                 FROM (SELECT DISTINCT typed FROM (SELECT choice, {typed} AS typed \
                       FROM (SELECT UNNEST([{values}]) AS choice, \
                                    (SELECT {target} FROM {source} AS _inner LIMIT 1) AS witness) choices) converted{}) matches)",
                predicate_clause(&checks)
            );
            effective.insert(key, self.expression(&sql)?);
        }
        Ok(())
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn current_uses_predicate_choices_even_when_fact_values_are_missing() {
        for (predicate, count) in [
            ("y > 1", None),
            ("y IN (2, 3)", Some(2)),
            ("y IN (3)", Some(1)),
            ("abs(y) IN (3)", None),
            ("y IN (y,3)", None),
            ("y = 2 OR FALSE", Some(1)),
            ("y = 2 OR y > 3", None),
            ("y BETWEEN 2 AND 2", Some(1)),
            ("y BETWEEN 2 AND 3", None),
        ] {
            let statements =
                parse_sql_with_dialect(&format!("SELECT {predicate}"), DialectType::DuckDB)
                    .unwrap();
            let Expression::Select(select) = &statements[0] else {
                unreachable!()
            };
            let choices = finite_choices(&select.expressions[0]);
            assert_eq!(choices.map(|values| values.len()), count, "{predicate}");
        }
    }
}
