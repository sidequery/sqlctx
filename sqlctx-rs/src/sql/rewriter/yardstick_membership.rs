use super::*;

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
