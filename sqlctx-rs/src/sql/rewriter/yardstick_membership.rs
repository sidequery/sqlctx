//! Membership probes for imported Yardstick views. Replay the caller's join
//! to select facts, but never aggregate over the repeated joined rows.
use super::*;
use crate::core::Model;
use polyglot_sql::expressions::Join;

pub(super) fn volatile(sql: &str) -> Result<bool> {
    Ok(tokens(sql, DialectType::DuckDB)?.windows(2).any(|pair| {
        matches!(
            pair[0].text.to_ascii_lowercase().as_str(),
            "nextval" | "currval" | "setval" | "rand" | "random" | "uuid" | "gen_random_uuid"
        ) && pair[1].token_type == TokenType::LParen
    }))
}

fn private_name(model: &Model, key: &str, default: &str) -> String {
    let name = model
        .metadata
        .as_ref()
        .and_then(|metadata| metadata["yardstick"][key].as_str())
        .unwrap_or(default);
    if name == default {
        default.to_owned()
    } else {
        format!("\"{}\"", name.replace('"', "\"\""))
    }
}

// Keep the recomputation scope distinct from an authored relation alias.
pub(super) fn protect_input_alias(sql: &str, dialect: DialectType) -> Result<String> {
    if !sql.to_ascii_lowercase().contains("_inner") {
        return Ok(sql.to_owned());
    }
    let stream = tokens(sql, dialect)?;
    // Locate the alias declaration independently of the following clause
    // (including end-of-query). A physical column named _inner is unrelated.
    let mut declarations = HashSet::new();
    let mut implicit = HashSet::new();
    let mut relation_paths = HashSet::new();
    let mut schema_paths = HashSet::new();
    // SELECT items precede their FROM clause, so resolve qualifiers only
    // after collecting each query block's declarations. A scalar subquery
    // can reference its caller, but a sibling CTE or UNION arm cannot.
    let mut parents = vec![None];
    let mut owner = Vec::with_capacity(stream.len());
    let mut scope = 0;
    let mut in_from = false;
    let mut scopes = Vec::new();
    for (index, token) in stream.iter().enumerate() {
        match token.token_type {
            TokenType::LParen => {
                scopes.push((scope, in_from));
                in_from = false;
            }
            TokenType::RParen => (scope, in_from) = scopes.pop().unwrap_or((0, false)),
            TokenType::Select => {
                scope = parents.len();
                parents.push(scopes.last().map(|(parent, _)| *parent));
                in_from = false;
            }
            TokenType::From => {
                // Neither EXTRACT(... FROM col) nor IS DISTINCT FROM col
                // introduces a table name.
                in_from = (index == 0 || stream[index - 1].token_type != TokenType::Distinct)
                    && scopes.last().is_none_or(|(outer, _)| *outer != scope);
            }
            TokenType::Join => in_from = true,
            TokenType::Where
            | TokenType::On
            | TokenType::Group
            | TokenType::GroupBy
            | TokenType::Order
            | TokenType::OrderBy
            | TokenType::Having => in_from = false,
            _ => {}
        }
        owner.push(scope);
        if !in_from || !token.text.eq_ignore_ascii_case("_inner") || index == 0 {
            continue;
        }
        let before = &stream[..index];
        // When the table itself is named _inner, retain its catalog name
        // and introduce a distinct qualifier for the enclosing query.
        let mut source = index;
        while source >= 2 && before[source - 1].token_type == TokenType::Dot {
            source -= 2;
        }
        if source > 0
            && matches!(
                before[source - 1].token_type,
                TokenType::From | TokenType::Join | TokenType::Comma | TokenType::Lateral
            )
        {
            // FROM _inner.orders, db._inner.orders and FROM _inner AS t
            // name catalog objects. None is a reference to a range variable.
            relation_paths.insert(index);
            if stream
                .get(index + 1)
                .is_some_and(|next| next.token_type == TokenType::Dot)
            {
                if let Some(component) = stream.get(index + 2) {
                    schema_paths.insert((scope, component.text.to_ascii_lowercase()));
                }
            }
            if stream.get(index + 1).is_none_or(|next| {
                !matches!(
                    next.token_type,
                    TokenType::As
                        | TokenType::Var
                        | TokenType::Identifier
                        | TokenType::QuotedIdentifier
                        | TokenType::LParen
                        | TokenType::Dot
                )
            }) {
                implicit.insert(index);
            }
            continue;
        }
        let end = index - usize::from(before[index - 1].text.eq_ignore_ascii_case("AS"));
        if end < 2 {
            continue;
        }
        let mut start = end - 1;
        while start >= 2 && before[start - 1].token_type == TokenType::Dot {
            start -= 2;
        }
        if before[end - 1].token_type == TokenType::RParen
            || (start > 0
                && matches!(
                    before[start - 1].token_type,
                    TokenType::From | TokenType::Join | TokenType::Comma | TokenType::Lateral
                ))
        {
            declarations.insert(index);
        }
    }
    if declarations.is_empty() && implicit.is_empty() {
        return Ok(sql.to_owned());
    }
    let declared: HashSet<_> = declarations
        .iter()
        .chain(&implicit)
        .map(|index| owner[*index])
        .collect();
    let reserved: HashSet<_> = stream
        .iter()
        .map(|token| token.text.to_ascii_lowercase())
        .collect();
    let mut names: Vec<Option<String>> = Vec::with_capacity(parents.len());
    let mut next = 0;
    for (scope, parent) in parents.iter().enumerate() {
        if declared.contains(&scope) {
            let name = loop {
                let candidate = if next == 0 {
                    "__ys_outer".to_owned()
                } else {
                    format!("__ys_outer_{next}")
                };
                next += 1;
                if !reserved.contains(&candidate) {
                    break candidate;
                }
            };
            names.push(Some(name));
        } else {
            names.push(parent.and_then(|index| names[index].clone()));
        }
    }
    let mut output = sql.to_owned();
    for (index, token) in stream.iter().enumerate().rev() {
        if !token.text.eq_ignore_ascii_case("_inner") {
            continue;
        }
        let Some(name) = names[owner[index]].as_deref() else {
            continue;
        };
        if implicit.contains(&index) {
            output.insert_str(token.span.end, &format!(" AS {name}"));
            continue;
        }
        let qualifier = index > 0
            && stream[index - 1].token_type != TokenType::Dot
            && stream
                .get(index + 1)
                .is_some_and(|next| next.token_type == TokenType::Dot)
            && !stream.get(index + 3).is_some_and(|next| {
                next.token_type == TokenType::LParen
                    || (next.token_type == TokenType::Dot
                        && schema_paths
                            .contains(&(owner[index], stream[index + 2].text.to_ascii_lowercase())))
            });
        if !relation_paths.contains(&index)
            && matches!(
                token.token_type,
                TokenType::Identifier | TokenType::QuotedIdentifier | TokenType::Var
            )
            && (declarations.contains(&index) || qualifier)
        {
            output.replace_range(token.span.start..token.span.end, name);
        }
    }
    Ok(output)
}

pub(super) fn projected(model: &Model) -> bool {
    model
        .metadata
        .as_ref()
        .is_some_and(|metadata| metadata["yardstick"]["visible_source_sql"].is_string())
}

pub(super) fn hidden_relations(select: &Select) -> HashSet<String> {
    fn visit(join: &Join, hidden: &mut HashSet<String>) {
        if matches!(
            join.kind,
            JoinKind::Semi | JoinKind::Anti | JoinKind::LeftSemi | JoinKind::LeftAnti
        ) {
            if let Some((name, alias)) = table_name_and_alias(&join.this) {
                hidden.insert(alias.unwrap_or(name));
            }
        }
    }
    let mut hidden = HashSet::new();
    for join in &select.joins {
        visit(join, &mut hidden);
    }
    for source in select.from.iter().flat_map(|from| &from.expressions) {
        if let Expression::JoinedTable(group) = source {
            for join in &group.joins {
                visit(join, &mut hidden);
            }
        }
    }
    hidden
}

pub(super) fn relation_alias(relation: &Expression) -> Option<String> {
    match relation {
        Expression::Values(values) => values.alias.as_ref().map(|name| name.name.clone()),
        Expression::Subquery(query) => query.alias.as_ref().map(|name| name.name.clone()),
        _ => table_name_and_alias(relation).map(|(name, alias)| alias.unwrap_or(name)),
    }
}

pub(super) fn natural(kind: JoinKind) -> bool {
    matches!(
        kind,
        JoinKind::Natural | JoinKind::NaturalLeft | JoinKind::NaturalRight | JoinKind::NaturalFull
    )
}

fn join_key(probe: &Select, owner: &Option<String>, name: &str) -> bool {
    probe.joins.iter().any(|join| {
        join.using
            .iter()
            .any(|key| key.name.eq_ignore_ascii_case(name))
            || join.on.as_ref().is_some_and(|on| {
                let Ok(mut encoded) = encode(on) else {
                    return false;
                };
                let mut matched = false;
                let _ = map_columns(&mut encoded, &mut |node| {
                    if reference(&node).is_some_and(|(table, field)| {
                        field.eq_ignore_ascii_case(name)
                            && (table == *owner || table.is_none() || owner.is_none())
                    }) {
                        matched = true;
                    }
                    Ok(node)
                });
                matched
            })
    })
}

pub(super) struct Group {
    pub(super) signature: String,
    pub(super) expression: Expression,
    pub(super) outer: Expression,
    pub(super) local: Expression,
    pub(super) optional: bool,
}

/// A direct equijoin can supply the caller's grouped value for CURRENT
/// even when the two sides use different names. An offset join or a
/// disjunction does not establish that equality.
pub(super) fn equivalent_key<'a>(
    probe: &'a Select,
    alias: &str,
    group: &Expression,
) -> Option<&'a Expression> {
    fn find<'a>(
        term: &'a Expression,
        alias: &str,
        key: &(Option<String>, String),
    ) -> Option<&'a Expression> {
        match term {
            Expression::Paren(paren) => find(&paren.this, alias, key),
            Expression::And(and) => {
                find(&and.left, alias, key).or_else(|| find(&and.right, alias, key))
            }
            Expression::Eq(eq) | Expression::NullSafeEq(eq) => {
                [(&eq.left, &eq.right), (&eq.right, &eq.left)]
                    .into_iter()
                    .find_map(|(foreign, local)| {
                        let same_key = reference(foreign).is_some_and(|(table, field)| {
                            field.eq_ignore_ascii_case(&key.1)
                                && match (&table, &key.0) {
                                    (Some(a), Some(b)) => a.eq_ignore_ascii_case(b),
                                    (None, None) => true,
                                    _ => false,
                                }
                        });
                        (same_key
                            && reference(local)?
                                .0
                                .as_deref()
                                .is_some_and(|table| table.eq_ignore_ascii_case(alias)))
                        .then_some(local)
                    })
            }
            _ => None,
        }
    }
    let key = reference(group)?;
    probe
        .joins
        .iter()
        .find_map(|join| find(join.on.as_ref()?, alias, &key))
}

impl Lowerer<'_, '_> {
    fn probe_name(&self, stem: &str) -> String {
        let mut name = stem.to_owned();
        while self.reserved.contains(&name) {
            name.push('_');
        }
        name
    }

    /// Resolve shared public names before expanding views to raw fact rows.
    /// Hidden aggregate inputs and private membership columns must never
    /// silently become NATURAL join predicates.
    pub(super) fn bind_natural_joins(
        &self,
        select: &mut Select,
        sources: &[(String, String)],
    ) -> Result<()> {
        if !select.joins.iter().any(|join| natural(join.kind))
            || !sources.iter().any(|(name, _)| {
                self.rewriter.graph.get_model(name).is_some_and(|model| {
                    model.metadata.as_ref().is_some_and(|meta| {
                        meta.get("yardstick").is_some() && meta.get("sqlctx_measure_view").is_none()
                    })
                })
            })
        {
            return Ok(());
        }
        let unknown = || {
            SqlctxError::YardstickBinding(
                "Cannot determine NATURAL join keys. Use explicit USING or ON.".into(),
            )
        };
        let Some((left, _)) = sources.first() else {
            return Err(unknown());
        };
        let model = self.rewriter.graph.get_model(left).ok_or_else(unknown)?;
        let right = self
            .joined_outputs(select, &sources[..1])?
            .ok_or_else(unknown)?;
        let wildcard = self.has_wildcard_source(left)?;
        let mut keys = right
            .into_iter()
            .filter(|name| {
                model.get_dimension(name).is_some()
                    || (wildcard
                        && self
                            .rewriter
                            .wildcard_column
                            .is_some_and(|lookup| lookup(left, name)))
            })
            .collect::<Vec<_>>();
        if keys.is_empty() {
            return Err(unknown());
        }
        keys.sort();
        let join = &mut select.joins[0];
        join.using = keys.into_iter().map(Identifier::quoted).collect();
        join.kind = match join.kind {
            JoinKind::NaturalLeft => JoinKind::Left,
            JoinKind::NaturalRight => JoinKind::Right,
            JoinKind::NaturalFull => JoinKind::Full,
            _ => JoinKind::Inner,
        };
        Ok(())
    }

    /// Keep the three scopes distinct: the joined probe, the caller's
    /// group, and the measure source alone after VISIBLE is dropped.
    pub(super) fn membership_group(
        &self,
        probe: &Select,
        model: &Model,
        alias: &str,
        expression: Expression,
        optional: bool,
    ) -> Result<Option<Group>> {
        let mut relevant = true;
        let mut local = encode(&expression)?;
        map_columns(&mut local, &mut |node| {
            let Some((owner, name)) = reference(&node) else {
                return Ok(node);
            };
            let owned = match &owner {
                Some(table) => {
                    table.eq_ignore_ascii_case(alias) || table.eq_ignore_ascii_case(&model.name)
                }
                None => {
                    model.get_dimension(&name).is_some()
                        || (self.has_wildcard_source(&model.name)?
                            && self
                                .rewriter
                                .wildcard_column
                                .is_none_or(|lookup| lookup(&model.name, &name)))
                }
            };
            if !owned && !join_key(probe, &owner, &name) {
                relevant = false;
            }
            let key = equivalent_key(probe, alias, &node).cloned().unwrap_or(node);
            let owner = reference(&key)
                .and_then(|(owner, _)| owner)
                .unwrap_or_default();
            self.remap(key, &[&owner], alias, true)
        })?;
        if !relevant {
            return Ok(None);
        }
        let local: Expression = decode(local)?;
        let mut outer = encode(&expression)?;
        map_columns(&mut outer, &mut |node| {
            let Some((None, name)) = reference(&node) else {
                return Ok(node);
            };
            // USING keys preserve the left input except on RIGHT and FULL
            // joins. Qualify every occurrence, including inside expressions,
            // so it cannot bind to the aggregate's own input column.
            let mut key = None;
            for join in &probe.joins {
                if !join
                    .using
                    .iter()
                    .any(|field| field.name.eq_ignore_ascii_case(&name))
                {
                    continue;
                }
                let left = match key {
                    Some(key) => key,
                    None => {
                        let left = probe
                            .from
                            .as_ref()
                            .and_then(|from| from.expressions.first())
                            .and_then(relation_alias)
                            .ok_or_else(|| invalid("Expected a named USING source"))?;
                        self.remap(node.clone(), &[], &left, true)?
                    }
                };
                key = Some(if matches!(join.kind, JoinKind::Right | JoinKind::Full) {
                    let right = relation_alias(&join.this)
                        .ok_or_else(|| invalid("Expected a named USING source"))?;
                    let right = self.remap(node.clone(), &[], &right, true)?;
                    if join.kind == JoinKind::Full {
                        self.expression(&format!(
                            "COALESCE({}, {})",
                            self.sql(&left)?,
                            self.sql(&right)?
                        ))?
                    } else {
                        right
                    }
                } else {
                    left
                });
            }
            if let Some(key) = key {
                Ok(key)
            } else if let Some(table) = probe.joins.iter().find_map(|join| {
                let on = join.on.as_ref()?;
                let mut encoded = encode(on).ok()?;
                let mut found = None;
                let _ = map_columns(&mut encoded, &mut |term| {
                    if found.is_none() {
                        if let Some((Some(owner), field)) = reference(&term) {
                            if field.eq_ignore_ascii_case(&name) {
                                found = Some(owner);
                            }
                        }
                    }
                    Ok(term)
                });
                found
            }) {
                self.remap(node, &[], &table, true)
            } else {
                self.remap(node, &[], alias, true)
            }
        })?;
        Ok(Some(Group {
            signature: self.signature(local.clone())?,
            expression,
            outer: decode(outer)?,
            local,
            optional,
        }))
    }

    // ROW_NUMBER() OVER () is stable only within a single scan. Share that
    // scan among the outer view, its membership probes, and the aggregate.
    pub(super) fn materialize_facts(
        &self,
        select: Select,
        sources: &[(String, String)],
    ) -> Result<Select> {
        let mut seen = HashSet::new();
        let mut statement = Expression::Select(Box::new(select));
        for (index, (model, _)) in sources.iter().enumerate() {
            let Some(facts) = self
                .rewriter
                .graph
                .get_model(model)
                .and_then(|model| model.metadata.as_ref()?["yardstick"]["fact_source_sql"].as_str())
                .filter(|sql| seen.insert(*sql))
            else {
                continue;
            };
            let mut name = format!("__ys_facts_{index}");
            while self.reserved.contains(&name) || facts.to_lowercase().contains(&name) {
                name.push('_');
            }
            let mut parsed = parse_sql_with_dialect(facts, DialectType::DuckDB)?;
            let target = parsed.remove(0);
            if statement
                .dfs()
                .filter(|node| **node == target)
                .take(2)
                .count()
                == 2
            {
                statement = Self::hoist(statement, &name, target)?;
            }
        }
        // DuckDB cannot flatten a correlated FULL JOIN against a materialized
        // fact CTE. Hoist just the generated, uncorrelated join and keep the
        // comparison to the caller's group in the original scope.
        if !seen.is_empty() {
            let marker = self.probe_name("__ys_full_member");
            let mut probes = Vec::new();
            for node in statement.dfs() {
                let Expression::Select(probe) = node else {
                    continue;
                };
                if matches!(probe.expressions.first(), Some(Expression::Alias(field)) if field.alias.name == marker)
                    && probe.joins.iter().any(|join| join.kind == JoinKind::Full)
                    && !probes.contains(node)
                {
                    probes.push(node.clone());
                }
            }
            for (index, target) in probes.into_iter().enumerate() {
                let name = self.probe_name(&format!("__ys_full_join_{index}"));
                statement = Self::hoist(statement, &name, target)?;
            }
        }
        let Expression::Select(select) = statement else {
            unreachable!()
        };
        Ok(*select)
    }

    fn hoist(statement: Expression, name: &str, target: Expression) -> Result<Expression> {
        let sql = format!("WITH {name} AS MATERIALIZED (SELECT 1) SELECT * FROM {name}");
        let mut parsed = parse_sql_with_dialect(&sql, DialectType::DuckDB)?;
        let Expression::Select(mut replacement) = parsed.remove(0) else {
            unreachable!()
        };
        let mut with = replacement.with.take().unwrap();
        let replacement = Expression::Select(replacement);
        let mut statement = polyglot_sql::traversal::transform_all(statement, &|node| {
            Ok(if node == target {
                replacement.clone()
            } else {
                node
            })
        })
        .map_err(|error| invalid(error.to_string()))?;
        let Expression::Select(outer) = &mut statement else {
            unreachable!()
        };
        with.ctes[0].this = target;
        if let Some(existing) = &mut outer.with {
            existing.ctes.extend(with.ctes);
        } else {
            outer.with = Some(with);
        }
        Ok(statement)
    }

    fn membership_source(
        &self,
        relation: &mut Expression,
        alias: &str,
        marker: Option<&str>,
    ) -> Result<()> {
        if let Expression::JoinedTable(group) = relation {
            self.membership_source(&mut group.left, alias, marker)?;
            for join in &mut group.joins {
                self.membership_source(&mut join.this, alias, marker)?;
            }
            return Ok(());
        }
        let owner = table_name_and_alias(relation)
            .is_some_and(|(name, renamed)| renamed.unwrap_or(name).eq_ignore_ascii_case(alias));
        self.source(relation)?;
        if let Some(marker) = marker.filter(|_| owner) {
            // The struct is constructed *before* null extension, so unmatched
            // outer join rows cannot impersonate an all-NULL fact.
            let quoted = self.sql(&Expression::Identifier(Identifier::quoted(alias)))?;
            // Put the marker first so a colliding column hidden behind a
            // wildcard is the one DuckDB disambiguates.
            let sql = format!("SELECT * FROM (SELECT ROW(TRUE, *COLUMNS({quoted}.*)) AS {marker}, * FROM {}) AS {quoted}", self.sql(relation)?);
            let statements = parse_sql_with_dialect(&sql, DialectType::DuckDB)?;
            let Expression::Select(select) = &statements[0] else {
                unreachable!()
            };
            *relation = select.from.as_ref().unwrap().expressions[0].clone();
        }
        Ok(())
    }

    pub(super) fn projected_membership(
        &self,
        model: &Model,
        alias: &str,
        groups: &[Group],
        predicate: Option<Expression>,
    ) -> Result<String> {
        let mut probe = Select::new();
        let sql = format!(
            "SELECT * FROM \"{}\" AS \"{}\"",
            model.name.replace('"', "\"\""),
            alias.replace('"', "\"\"")
        );
        let statements = parse_sql_with_dialect(&sql, DialectType::DuckDB)?;
        let Expression::Select(select) = &statements[0] else {
            unreachable!()
        };
        probe.from = select.from.clone();
        self.membership(&probe, model, alias, predicate, &HashSet::new(), groups)
    }

    pub(super) fn membership(
        &self,
        original: &Select,
        model: &Model,
        alias: &str,
        predicate: Option<Expression>,
        removed: &HashSet<String>,
        groups: &[Group],
    ) -> Result<String> {
        let mut probe = original.clone();
        let projected = projected(model);
        let quoted = self.sql(&Expression::Identifier(Identifier::quoted(alias)))?;
        probe.where_clause = predicate
            .map(|value| {
                self.remap(value, &["_inner"], alias, false)
                    .map(|this| Where { this })
            })
            .transpose()?;
        if lineage::relation_leaves(&probe).len() > 1 {
            let sql = self.sql(&Expression::Select(Box::new(probe.clone())))?;
            if volatile(&sql)? {
                return Err(invalid("volatile or unproven join predicate"));
            }
        }
        for join in &mut probe.joins {
            if join.kind == JoinKind::Positional {
                return Err(invalid("Cannot replay a POSITIONAL join at measure grain"));
            }
            if matches!(join.kind, JoinKind::AsOf | JoinKind::AsOfLeft)
                && table_name_and_alias(&join.this).is_some_and(|(name, renamed)| {
                    renamed.unwrap_or(name).eq_ignore_ascii_case(alias)
                })
            {
                return Err(invalid(
                    "Cannot replay a measure on the right of an ASOF join",
                ));
            }
            if !removed.is_empty() {
                join.using
                    .retain(|key| !removed.contains(&key.name.to_lowercase()));
                if let Some(on) = join.on.take() {
                    let mut terms = vec![];
                    fn conjuncts(value: Expression, terms: &mut Vec<Expression>) {
                        match value {
                            Expression::And(and) => {
                                conjuncts(and.left, terms);
                                conjuncts(and.right, terms);
                            }
                            Expression::Paren(paren) => conjuncts(paren.this, terms),
                            other => terms.push(other),
                        }
                    }
                    conjuncts(on, &mut terms);
                    let mut retained = vec![];
                    for term in terms {
                        if !term.dfs().any(|node| {
                            reference(node).is_some_and(|(owner, field)| {
                                owner
                                    .as_deref()
                                    .is_none_or(|table| table.eq_ignore_ascii_case(alias))
                                    && removed.contains(&field.to_lowercase())
                            })
                        }) {
                            retained.push(format!("({})", self.sql(&term)?));
                        }
                    }
                    if !retained.is_empty() {
                        join.on = Some(self.expression(&retained.join(" AND "))?);
                    }
                }
                if join.on.is_none() && join.using.is_empty() && join.kind != JoinKind::Cross {
                    join.on = Some(self.expression("TRUE")?);
                }
            }
        }
        // DuckDB expands ROW(x) on the left of IN into a scalar, which
        // cannot match a one-column fact struct. Add a marker on both sides.
        let mut marker = private_name(model, "fact_marker", "__ys_fact");
        if !projected && marker == "__ys_fact" {
            while self.reserved.contains(&marker) {
                marker.push('_');
            }
        }
        let input = if projected {
            format!("_inner.{}", private_name(model, "fact_id", "__ys_fact_id"))
        } else {
            "ROW(TRUE, *COLUMNS(_inner.*))".to_owned()
        };
        let output = if projected {
            format!(
                "UNNEST({quoted}.{})",
                private_name(model, "visible_facts", "__ys_visible_facts")
            )
        } else {
            format!("{quoted}.{marker}")
        };
        let mut conditions = Vec::new();
        let mut member = self.expression(&output)?;
        let member_name = if projected && probe.joins.iter().any(|join| join.kind == JoinKind::Full)
        {
            self.probe_name("__ys_full_member")
        } else {
            self.probe_name("__ys_member")
        };
        if !groups.is_empty() {
            member = member.alias(&member_name);
        }
        probe.expressions.push(member);
        for (index, group) in groups.iter().enumerate() {
            if removed.contains(&group.signature) {
                continue;
            }
            let outer_key = self.sql(&group.outer)?;
            let label = format!("__ys_key_{index}");
            probe.expressions.push(
                if probe.joins.is_empty() {
                    &group.local
                } else {
                    &group.expression
                }
                .clone()
                .alias(&label),
            );
            // Apply the correlation outside the joined scope. Otherwise
            // GROUPING binds the probe alias instead of the caller's key.
            let comparison = format!("{label} IS NOT DISTINCT FROM ANY_VALUE({outer_key})");
            conditions.push(if group.optional {
                format!("GROUPING({outer_key}) = 1 OR ({comparison})")
            } else {
                comparison
            });
        }
        for relation in probe
            .from
            .iter_mut()
            .flat_map(|from| &mut from.expressions)
            .chain(probe.joins.iter_mut().map(|join| &mut join.this))
        {
            self.membership_source(relation, alias, (!projected).then_some(marker.as_str()))?;
        }
        let mut sql = self.sql(&Expression::Select(Box::new(probe)))?;
        if !groups.is_empty() {
            let name = self.probe_name("__ys_visible");
            sql = format!(
                "SELECT {member_name} FROM ({sql}) AS {name}{}",
                predicate_clause(&conditions)
            );
        }
        Ok(format!("{input} IN ({sql})"))
    }
}
