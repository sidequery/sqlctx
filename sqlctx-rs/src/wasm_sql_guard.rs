//! Conservative WASM parser work limits; native hosts retain their larger stack.
//! Use the owning dialect's tokenizer so literal/comment contents are never SQL
//! structure. Operator-chain length also bounds recursive unary/operator chains, which
//! need not contain any parentheses.
use crate::error::{Result, SqlctxError};
use polyglot_sql::{dialects::Dialect, DialectType, TokenType};

pub(crate) const MAX_NESTING: usize = 16;
pub(crate) const MAX_OPERATORS: usize = 32;
pub(crate) const MAX_COMBINED_DEPTH: usize = 48;
pub(crate) const MAX_SQL_BYTES: usize = 256 * 1024;
pub(crate) const MAX_TOKENS: usize = 16_384;

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
enum DelimiterKind {
    Paren,
    Bracket,
    Brace,
    Case,
}

pub(crate) fn check(sql: &str, dialect: DialectType) -> Result<()> {
    if sql.len() > MAX_SQL_BYTES {
        return Err(SqlctxError::SqlParse(format!(
            "WASM SQL parser input size limit exceeded ({MAX_SQL_BYTES} bytes)"
        )));
    }
    let tokens = Dialect::get(dialect)
        .tokenize(sql)
        .map_err(|error| SqlctxError::SqlParse(error.to_string()))?;
    if tokens.len() > MAX_TOKENS {
        return Err(SqlctxError::SqlParse(format!(
            "WASM SQL parser token limit exceeded ({MAX_TOKENS})"
        )));
    }
    let mut delimiters: Vec<(DelimiterKind, usize)> = Vec::new();
    let mut parent_operators_sum = 0usize;
    let mut operators = 0usize;
    let mut set_operations = 0usize;
    let mut prev_is_dot = false;
    for token in tokens {
        if matches!(
            token.token_type,
            TokenType::BlockComment | TokenType::LineComment
        ) {
            continue;
        }
        match token.token_type {
            TokenType::Comma
            | TokenType::Select
            | TokenType::From
            | TokenType::Where
            | TokenType::Having
            | TokenType::Join
            | TokenType::On
            | TokenType::Then
            | TokenType::Else
            | TokenType::Semicolon => operators = 0,
            TokenType::Union | TokenType::Intersect | TokenType::Except => {
                set_operations += 1;
                if set_operations > MAX_NESTING {
                    return Err(SqlctxError::SqlParse(format!(
                        "WASM SQL parser set-operation limit exceeded ({MAX_NESTING})"
                    )));
                }
            }
            TokenType::Dash
            | TokenType::Plus
            | TokenType::Star
            | TokenType::Slash
            | TokenType::Backslash
            | TokenType::Div
            | TokenType::Mod
            | TokenType::Percent
            | TokenType::Dot
            | TokenType::Lt
            | TokenType::Lte
            | TokenType::Gt
            | TokenType::Gte
            | TokenType::Not
            | TokenType::Eq
            | TokenType::Neq
            | TokenType::NullsafeEq
            | TokenType::And
            | TokenType::Or
            | TokenType::Amp
            | TokenType::DPipe
            | TokenType::Pipe
            | TokenType::Caret
            | TokenType::CaretAt
            | TokenType::LtLt
            | TokenType::GtGt
            | TokenType::Tilde
            | TokenType::Arrow
            | TokenType::DArrow
            | TokenType::DColon
            | TokenType::DColonDollar
            | TokenType::DColonPercent
            | TokenType::DColonQMark
            | TokenType::DQMark
            | TokenType::Like
            | TokenType::ILike
            | TokenType::Glob
            | TokenType::Match
            | TokenType::SimilarTo
            | TokenType::Collate
            | TokenType::Over
            | TokenType::Overlaps
            | TokenType::Filter
            | TokenType::Escape
            | TokenType::Is
            | TokenType::In
            | TokenType::Between
            | TokenType::Xor
            | TokenType::DStar
            | TokenType::NotLike
            | TokenType::NotILike
            | TokenType::NotRLike
            | TokenType::NotIRLike
            | TokenType::RLike
            | TokenType::IRLike
            | TokenType::Colon
            | TokenType::DotColon
            | TokenType::ColonEq
            | TokenType::ColonGt
            | TokenType::NColonGt
            | TokenType::DAt
            | TokenType::AtAt
            | TokenType::AtQMark
            | TokenType::LtAt
            | TokenType::AtGt
            | TokenType::DAmp
            | TokenType::AmpLt
            | TokenType::AmpGt
            | TokenType::Hash
            | TokenType::HashArrow
            | TokenType::DHashArrow
            | TokenType::FArrow
            | TokenType::PipeGt
            | TokenType::PipeSlash
            | TokenType::DPipeSlash
            | TokenType::Placeholder
            | TokenType::QMarkAmp
            | TokenType::QMarkPipe
            | TokenType::HashDash
            | TokenType::Exclamation
            | TokenType::Adjacent
            | TokenType::LrArrow => {
                operators += 1;
                if operators > MAX_OPERATORS {
                    return Err(SqlctxError::SqlParse(format!(
                        "WASM SQL parser operator-chain limit exceeded ({MAX_OPERATORS})"
                    )));
                }
            }
            _ => {}
        }
        match token.token_type {
            TokenType::LParen => {
                parent_operators_sum += operators;
                delimiters.push((DelimiterKind::Paren, operators));
                operators = 0;
            }
            TokenType::LBracket => {
                parent_operators_sum += operators;
                delimiters.push((DelimiterKind::Bracket, operators));
                operators = 0;
            }
            TokenType::LBrace => {
                parent_operators_sum += operators;
                delimiters.push((DelimiterKind::Brace, operators));
                operators = 0;
            }
            TokenType::Case => {
                parent_operators_sum += operators;
                delimiters.push((DelimiterKind::Case, operators));
                operators = 0;
            }
            TokenType::RParen => {
                if delimiters.last().map(|(kind, _)| *kind) == Some(DelimiterKind::Paren) {
                    if let Some((_, prev_ops)) = delimiters.pop() {
                        parent_operators_sum -= prev_ops;
                        operators = prev_ops;
                    }
                }
            }
            TokenType::RBracket => {
                if delimiters.last().map(|(kind, _)| *kind) == Some(DelimiterKind::Bracket) {
                    if let Some((_, prev_ops)) = delimiters.pop() {
                        parent_operators_sum -= prev_ops;
                        operators = prev_ops;
                    }
                }
            }
            TokenType::RBrace => {
                if delimiters.last().map(|(kind, _)| *kind) == Some(DelimiterKind::Brace) {
                    if let Some((_, prev_ops)) = delimiters.pop() {
                        parent_operators_sum -= prev_ops;
                        operators = prev_ops;
                    }
                }
            }
            TokenType::End if !prev_is_dot => {
                if delimiters.last().map(|(kind, _)| *kind) == Some(DelimiterKind::Case) {
                    if let Some((_, prev_ops)) = delimiters.pop() {
                        parent_operators_sum -= prev_ops;
                        operators = prev_ops;
                    }
                }
            }
            _ => {}
        }
        if delimiters.len() > MAX_NESTING {
            return Err(SqlctxError::SqlParse(format!(
                "WASM SQL parser nesting limit exceeded ({MAX_NESTING})"
            )));
        }
        // Parent expression chains remain live while a nested child parses.
        // Bound their combined ancestry, not just each frame independently.
        if delimiters.len() + operators + parent_operators_sum > MAX_COMBINED_DEPTH {
            return Err(SqlctxError::SqlParse(format!(
                "WASM SQL parser combined-depth limit exceeded ({MAX_COMBINED_DEPTH})"
            )));
        }
        prev_is_dot = token.token_type == TokenType::Dot;
    }
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn dialect_lexer_ignores_literal_and_comment_delimiters() {
        for sql in [
            "SELECT '(((((((((((((((((((((', \"((((((((((((((((((((\"",
            "SELECT $$((((((((((((((((((((((($$",
            "SELECT 1 /* ((((((((((((((((((( */ -- (((((((((((((((((((\n",
        ] {
            check(sql, DialectType::DuckDB).unwrap();
        }
    }

    #[test]
    fn nested_commas_do_not_reset_the_parent_operator_chain() {
        let expression = std::iter::repeat_n("coalesce(1, 2)", MAX_OPERATORS + 2)
            .collect::<Vec<_>>()
            .join(" + ");
        assert!(check(&format!("SELECT {expression}"), DialectType::DuckDB).is_err());
        let projections = (0..100)
            .map(|i| format!("{i} AS c{i}"))
            .collect::<Vec<_>>()
            .join(", ");
        check(&format!("SELECT {projections}"), DialectType::DuckDB).unwrap();
    }

    #[test]
    fn limits_cover_parentheses_and_unary_chains() {
        check(
            &format!(
                "SELECT {}1{}",
                "(".repeat(MAX_NESTING),
                ")".repeat(MAX_NESTING)
            ),
            DialectType::DuckDB,
        )
        .unwrap();
        assert!(check(
            &format!(
                "SELECT {}1{}",
                "(".repeat(MAX_NESTING + 1),
                ")".repeat(MAX_NESTING + 1)
            ),
            DialectType::DuckDB
        )
        .is_err());
        assert!(check(
            &format!("SELECT {}true", "NOT ".repeat(MAX_OPERATORS + 1)),
            DialectType::DuckDB
        )
        .is_err());
    }

    #[test]
    fn mismatched_end_or_bracket_cannot_deflate_paren_nesting() {
        // `t.end` tokenizes `end` as TokenType::End; it must not pop open `(`.
        let mut sql = String::from("SELECT ");
        for _ in 0..=MAX_NESTING {
            sql.push_str("(t.end, ");
        }
        sql.push('1');
        for _ in 0..=MAX_NESTING {
            sql.push(')');
        }
        let err = check(&sql, DialectType::DuckDB).unwrap_err();
        assert!(err.to_string().contains("nesting limit"), "{err}");

        // Mismatched `]` cannot pop `(`.
        let mismatched = format!(
            "SELECT {}1{}",
            "(]".repeat(MAX_NESTING + 1),
            ")".repeat(MAX_NESTING + 1)
        );
        assert!(check(&mismatched, DialectType::DuckDB).is_err());

        // `t.end` inside `CASE` cannot prematurely pop `CASE`.
        let mut nested_case = String::from("SELECT ");
        for _ in 0..=MAX_NESTING {
            nested_case.push_str("CASE WHEN t.end = 1 THEN ");
        }
        nested_case.push('1');
        for _ in 0..=MAX_NESTING {
            nested_case.push_str(" END");
        }
        assert!(check(&nested_case, DialectType::DuckDB).is_err());
    }

    #[test]
    fn dot_chains_and_size_caps_are_enforced() {
        let dot_chain = format!(
            "SELECT a{}",
            ".b".repeat(MAX_OPERATORS + 1)
        );
        assert!(check(&dot_chain, DialectType::DuckDB).is_err());

        let oversized = format!("SELECT '{}'", "a".repeat(MAX_SQL_BYTES));
        let err = check(&oversized, DialectType::DuckDB).unwrap_err();
        assert!(err.to_string().contains("input size limit"), "{err}");

        let too_many_tokens = format!(
            "SELECT {}",
            (0..=MAX_TOKENS).map(|_| "1").collect::<Vec<_>>().join(",")
        );
        let err = check(&too_many_tokens, DialectType::DuckDB).unwrap_err();
        assert!(err.to_string().contains("token limit"), "{err}");
    }
}
