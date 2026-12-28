//! Segment: reusable named filter

use serde::{Deserialize, Serialize};

/// A segment is a predefined reusable filter
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct Segment {
    pub name: String,
    /// SQL WHERE clause expression with {model} placeholder
    pub sql: String,
    /// Human-readable description
    pub description: Option<String>,
    /// Whether segment is visible in API/UI
    #[serde(default = "default_public")]
    pub public: bool,
}

fn default_public() -> bool {
    true
}

impl Segment {
    pub fn new(name: impl Into<String>, sql: impl Into<String>) -> Self {
        Self {
            name: name.into(),
            sql: sql.into(),
            description: None,
            public: true,
        }
    }

    pub fn with_description(mut self, description: impl Into<String>) -> Self {
        self.description = Some(description.into());
        self
    }

    /// Get SQL expression with {model} placeholder replaced
    ///
    /// Also handles ${CUBE} placeholder for Cube.js compatibility
    pub fn get_sql(&self, model_alias: &str) -> String {
        let sql = super::replace_model_placeholder(&self.sql, Some(model_alias))
            .unwrap_or_else(|_| self.sql.clone());
        rewrite_cube_qualifier(&sql, "CUBE", Some(model_alias))
    }
}

/// Only rewrite unquoted Cube qualifiers. Tokenizer spans count characters,
/// so a non-ASCII literal before a reference must not shift the replacement.
/// Supports both `${CUBE}.col` / `{CUBE}.col` and in-brace `${CUBE.col}` / `{CUBE.col}`.
pub(crate) fn rewrite_cube_qualifier(sql: &str, cube_name: &str, owner: Option<&str>) -> String {
    use polyglot_sql::{dialects::Dialect, DialectType, TokenType};
    if !sql.contains('{') {
        return sql.to_owned();
    }
    let Ok(tokens) = Dialect::get(DialectType::DuckDB).tokenize(sql) else {
        return sql.to_owned();
    };
    let mut chars: Vec<_> = sql.chars().collect();
    let mut replacements: Vec<(usize, usize, String)> = Vec::new();
    let mut i = 0usize;
    while i < tokens.len() {
        if tokens[i].token_type == TokenType::LBrace {
            // Form 1: ${CUBE}.col or {CUBE}.col (4 tokens: `{`, ident, `}`, `.`)
            if i + 3 < tokens.len()
                && (tokens[i + 1].text == "CUBE" || tokens[i + 1].text == cube_name)
                && tokens[i + 2].token_type == TokenType::RBrace
                && tokens[i + 3].token_type == TokenType::Dot
                && tokens[i + 2].span.end - tokens[i].span.start
                    == tokens[i + 1].text.chars().count() + 2
            {
                let mut start = tokens[i].span.start;
                if start > 0 && chars[start - 1] == '$' {
                    start -= 1;
                }
                let end = if owner.is_some() {
                    tokens[i + 2].span.end
                } else {
                    tokens[i + 3].span.end
                };
                replacements.push((start, end, owner.unwrap_or_default().to_owned()));
                i += 4;
                continue;
            }
            // Form 2: ${CUBE.col} or {CUBE.col} (5 tokens: `{`, ident, `.`, col, `}`)
            if i + 4 < tokens.len()
                && (tokens[i + 1].text == "CUBE" || tokens[i + 1].text == cube_name)
                && tokens[i + 2].token_type == TokenType::Dot
                && matches!(
                    tokens[i + 3].token_type,
                    TokenType::Var | TokenType::Identifier | TokenType::QuotedIdentifier
                )
                && tokens[i + 4].token_type == TokenType::RBrace
            {
                let mut start = tokens[i].span.start;
                if start > 0 && chars[start - 1] == '$' {
                    start -= 1;
                }
                let end = tokens[i + 4].span.end;
                let col_raw: String = chars[tokens[i + 3].span.start..tokens[i + 3].span.end]
                    .iter()
                    .collect();
                let replacement = match owner {
                    Some(alias) => format!("{alias}.{col_raw}"),
                    None => col_raw,
                };
                replacements.push((start, end, replacement));
                i += 5;
                continue;
            }
        }
        i += 1;
    }
    for (start, end, replacement) in replacements.into_iter().rev() {
        chars.splice(start..end, replacement.chars());
    }
    chars.into_iter().collect()
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn test_segment_get_sql() {
        let segment = Segment::new("completed", "{model}.status = 'completed'");
        assert_eq!(segment.get_sql("o"), "o.status = 'completed'");
    }

    #[test]
    fn test_segment_cube_placeholder() {
        let segment = Segment::new("completed", "${CUBE}.status = 'completed'");
        assert_eq!(segment.get_sql("orders"), "orders.status = 'completed'");
    }

    #[test]
    fn segment_qualifiers_leave_literals_and_comments_intact() {
        let segment = Segment::new(
            "test",
            "{model}.x = '${CUBE}.x' AND ${CUBE}.y = '{model}.y' /* ${CUBE}.z */",
        );
        assert_eq!(
            segment.get_sql("o"),
            "o.x = '${CUBE}.x' AND o.y = '{model}.y' /* ${CUBE}.z */"
        );
    }

    #[test]
    fn segment_rewrites_in_brace_cube_column_syntax() {
        let segment = Segment::new(
            "in_brace",
            "${CUBE.status} = 'open' AND {CUBE.tier} = '${CUBE.tier}'",
        );
        assert_eq!(
            segment.get_sql("orders"),
            "orders.status = 'open' AND orders.tier = '${CUBE.tier}'"
        );
    }
}
