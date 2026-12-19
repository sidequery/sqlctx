use super::*;

// Keep the recomputation scope distinct from an authored relation alias.
pub(super) fn protect_input_alias(sql: &str, dialect: DialectType) -> Result<String> {
    if !sql.to_ascii_lowercase().contains("_inner") {
        return Ok(sql.to_owned());
    }
    let stream = tokens(sql, dialect)?;
    let mut name = "__ys_outer".to_owned();
    while stream
        .iter()
        .any(|token| token.text.eq_ignore_ascii_case(&name))
    {
        name.push('_');
    }
    // Locate the alias declaration independently of the following clause
    // (including end-of-query). A physical column named _inner is unrelated.
    let mut declarations = HashSet::new();
    let mut implicit = HashSet::new();
    let mut in_from = false;
    let mut scopes = Vec::new();
    for (index, token) in stream.iter().enumerate() {
        match token.token_type {
            TokenType::LParen => scopes.push(in_from),
            TokenType::RParen => in_from = scopes.pop().unwrap_or(false),
            TokenType::From | TokenType::Join => in_from = true,
            TokenType::Select
            | TokenType::Where
            | TokenType::On
            | TokenType::Group
            | TokenType::GroupBy
            | TokenType::Order
            | TokenType::OrderBy
            | TokenType::Having => in_from = false,
            _ => {}
        }
        if !in_from || !token.text.eq_ignore_ascii_case("_inner") || index < 2 {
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
                TokenType::From | TokenType::Join
            )
            && stream.get(index + 1).is_none_or(|next| {
                !matches!(
                    next.token_type,
                    TokenType::As
                        | TokenType::Var
                        | TokenType::Identifier
                        | TokenType::QuotedIdentifier
                        | TokenType::LParen
                        | TokenType::Dot
                )
            })
        {
            implicit.insert(index);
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
                    TokenType::From | TokenType::Join | TokenType::Comma
                ))
        {
            declarations.insert(index);
        }
    }
    if declarations.is_empty() && implicit.is_empty() {
        return Ok(sql.to_owned());
    }
    let mut output = sql.to_owned();
    for (index, token) in stream.iter().enumerate().rev() {
        if implicit.contains(&index) {
            output.insert_str(token.span.end, &format!(" AS {name}"));
            continue;
        }
        if token.text.eq_ignore_ascii_case("_inner")
            && matches!(
                token.token_type,
                TokenType::Identifier | TokenType::QuotedIdentifier | TokenType::Var
            )
            && (declarations.contains(&index)
                || stream
                    .get(index + 1)
                    .is_some_and(|next| next.token_type == TokenType::Dot))
        {
            output.replace_range(token.span.start..token.span.end, &name);
        }
    }
    Ok(output)
}
