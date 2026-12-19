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
pub(crate) fn rewrite_cube_qualifier(sql: &str, cube_name: &str, owner: Option<&str>) -> String {
    use polyglot_sql::{dialects::Dialect, DialectType, TokenType};
    if !sql.contains('{') {
        return sql.to_owned();
    }
    let Ok(tokens) = Dialect::get(DialectType::DuckDB).tokenize(sql) else {
        return sql.to_owned();
    };
    let mut chars: Vec<_> = sql.chars().collect();
    for window in tokens.windows(4).rev() {
        if window[0].token_type != TokenType::LBrace
            || !(window[1].text == "CUBE" || window[1].text == cube_name)
            || window[2].token_type != TokenType::RBrace
            || window[3].token_type != TokenType::Dot
            || window[2].span.end - window[0].span.start != window[1].text.chars().count() + 2
        {
            continue;
        }
        let mut start = window[0].span.start;
        if start > 0 && chars[start - 1] == '$' {
            start -= 1;
        }
        let end = if owner.is_some() {
            window[2].span.end
        } else {
            window[3].span.end
        };
        chars.splice(start..end, owner.unwrap_or_default().chars());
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
}
