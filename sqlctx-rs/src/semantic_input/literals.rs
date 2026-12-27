//! Normalize PostgreSQL escape strings and validate Snowflake numeric escapes.
//! Polyglot accepts malformed numeric escapes as text and decodes each
//! four-digit Unicode escape independently. Its generator handles escaping.

use std::borrow::Cow;

use polyglot_sql::tokens::TokenType;
use polyglot_sql::{DialectType, Expression};

use crate::error::{Result, SqlctxError};

/// Normalize authored strings using the source dialect's token boundaries.
/// Call once on the original SQL immediately before each library parse
/// or transpile call; never feed the returned text through this helper again.
/// Dollar strings, identifiers, comments, and all other SQL remain untouched.
pub(super) fn source_sql(sql: &str, source: DialectType) -> Result<Cow<'_, str>> {
    let string_kind = match source {
        DialectType::Snowflake if sql.contains('\\') => TokenType::String,
        DialectType::PostgreSQL if sql.contains("E'") || sql.contains("e'") => {
            TokenType::EscapeString
        }
        _ => return Ok(Cow::Borrowed(sql)),
    };
    let dialect = super::dialects::configured(source);
    let tokens = dialect
        .tokenize(sql)
        .map_err(|error| SqlctxError::SqlParse(error.to_string()))?;
    // Convert the tokenizer's Unicode scalar positions to UTF-8 byte offsets.
    let offsets: Vec<usize> = sql
        .char_indices()
        .map(|(offset, _)| offset)
        .chain([sql.len()])
        .collect();
    let mut output = String::with_capacity(sql.len());
    let mut previous = 0;
    for token in tokens {
        if token.token_type != string_kind {
            continue;
        }
        let start = *offsets.get(token.span.start).ok_or_else(invalid_escape)?;
        let end = *offsets.get(token.span.end).ok_or_else(invalid_escape)?;
        let raw = sql.get(start..end).ok_or_else(invalid_escape)?;
        let value = if source == DialectType::PostgreSQL {
            decode_postgres(raw)?
        } else if raw.starts_with('\'') && raw.contains('\\') {
            decode_single_quoted(raw)?
        } else {
            continue;
        };
        output.push_str(&sql[previous..start]);
        output.push_str(
            &dialect
                .generate(&Expression::string(value))
                .map_err(|error| SqlctxError::SqlGeneration(error.to_string()))?,
        );
        previous = end;
    }
    if previous == 0 {
        return Ok(Cow::Borrowed(sql));
    }
    output.push_str(&sql[previous..]);
    Ok(Cow::Owned(output))
}

// Polyglot retains the backslash in E'...' tokens. Decode before emitting
// ordinary strings so both the intermediate parser and PostgreSQL see the
// same value. Octal/hex escapes are bytes, Unicode escapes are code points.
pub(crate) fn decode_postgres(raw: &str) -> Result<String> {
    let invalid = || SqlctxError::SqlParse("Invalid PostgreSQL string escape".into());
    let content = raw.get(2..raw.len() - 1).ok_or_else(invalid)?;
    let mut chars = content.chars().peekable();
    let mut bytes = Vec::with_capacity(content.len());
    while let Some(ch) = chars.next() {
        let decoded = match ch {
            '\'' if chars.next_if_eq(&'\'').is_some() => '\'',
            '\\' => match chars.next().ok_or_else(invalid)? {
                'b' => '\x08',
                'f' => '\x0c',
                'n' => '\n',
                'r' => '\r',
                't' => '\t',
                first @ ('0'..='7' | 'x') => {
                    let radix = if first == 'x' { 16 } else { 8 };
                    let mut byte = first.to_digit(radix);
                    for _ in 0..2 {
                        let Some(digit) = chars.next_if(|c| c.is_digit(radix)) else {
                            break;
                        };
                        byte =
                            Some(byte.unwrap_or_default() * radix + digit.to_digit(radix).unwrap());
                    }
                    if let Some(byte) = byte {
                        bytes.push(byte as u8);
                        continue;
                    }
                    'x'
                }
                prefix @ ('u' | 'U') => {
                    let mut code = read_hex_escape(&mut chars, if prefix == 'u' { 4 } else { 8 })
                        .map_err(|_| invalid())?;
                    if (0xd800..=0xdbff).contains(&code) {
                        if chars.next() != Some('\\') {
                            return Err(invalid());
                        }
                        let low_digits = match chars.next() {
                            Some('u') => 4,
                            Some('U') => 8,
                            _ => return Err(invalid()),
                        };
                        let low = read_hex_escape(&mut chars, low_digits).map_err(|_| invalid())?;
                        if !(0xdc00..=0xdfff).contains(&low) {
                            return Err(invalid());
                        }
                        code = 0x10000 + ((code - 0xd800) << 10) + low - 0xdc00;
                    }
                    char::from_u32(code).ok_or_else(invalid)?
                }
                other => other,
            },
            other => other,
        };
        bytes.extend_from_slice(decoded.encode_utf8(&mut [0; 4]).as_bytes());
    }
    if bytes.contains(&0) {
        return Err(invalid());
    }
    String::from_utf8(bytes).map_err(|_| invalid())
}

fn invalid_escape() -> SqlctxError {
    SqlctxError::SqlParse("Invalid Snowflake string escape".into())
}

fn read_hex_escape(characters: &mut impl Iterator<Item = char>, digits: usize) -> Result<u32> {
    let mut code = 0;
    for _ in 0..digits {
        let digit = characters
            .next()
            .and_then(|c| c.to_digit(16))
            .ok_or_else(invalid_escape)?;
        code = code * 16 + digit;
    }
    Ok(code)
}

/// Snowflake's documented escape table, including unknown-escape behavior:
/// https://docs.snowflake.com/en/sql-reference/data-types-text#escape-sequences-in-single-quoted-string-constants
fn decode_single_quoted(raw: &str) -> Result<String> {
    let mut characters = raw[1..raw.len() - 1].chars().peekable();
    let mut value = String::new();
    while let Some(character) = characters.next() {
        if character == '\'' && characters.peek() == Some(&'\'') {
            characters.next();
            value.push('\'');
            continue;
        }
        if character != '\\' {
            value.push(character);
            continue;
        }
        let escaped = characters.next().ok_or_else(invalid_escape)?;
        let decoded = match escaped {
            '\'' | '"' | '\\' => escaped,
            'b' => '\u{0008}',
            'f' => '\u{000c}',
            'n' => '\n',
            'r' => '\r',
            't' => '\t',
            '0'..='7' => {
                // A lone \\0 is NUL; a three-digit octal escape is ASCII (000..=177).
                if escaped == '0' && !characters.peek().is_some_and(|c| matches!(c, '0'..='7')) {
                    '\0'
                } else {
                    let mut code = escaped.to_digit(8).unwrap();
                    for _ in 0..2 {
                        let digit = characters
                            .next()
                            .and_then(|c| c.to_digit(8))
                            .ok_or_else(invalid_escape)?;
                        code = code * 8 + digit;
                    }
                    if code > 0x7f {
                        return Err(invalid_escape());
                    }
                    char::from_u32(code).ok_or_else(invalid_escape)?
                }
            }
            'x' | 'u' => {
                let digits = if escaped == 'x' { 2 } else { 4 };
                let mut code = read_hex_escape(&mut characters, digits)?;
                if escaped == 'x' && code > 0x7f {
                    return Err(invalid_escape());
                }
                if escaped == 'u' && (0xd800..=0xdbff).contains(&code) {
                    // Snowflake represents supplementary characters with two
                    // adjacent four-digit UTF-16 escapes (SSC-EWI-BQ0008).
                    if characters.next() != Some('\\') || characters.next() != Some('u') {
                        return Err(invalid_escape());
                    }
                    let low = read_hex_escape(&mut characters, 4)?;
                    if !(0xdc00..=0xdfff).contains(&low) {
                        return Err(invalid_escape());
                    }
                    code = 0x10000 + ((code - 0xd800) << 10) + (low - 0xdc00);
                }
                char::from_u32(code).ok_or_else(invalid_escape)?
            }
            // Snowflake ignores the slash in unrecognized sequences.
            other => other,
        };
        value.push(decoded);
    }
    Ok(value)
}

#[cfg(test)]
mod tests {
    use super::*;
    use polyglot_sql::expressions::Literal;

    fn first_literal(sql: &str, dialect: DialectType) -> String {
        let Expression::Select(select) = polyglot_sql::parse_one(sql, dialect).unwrap() else {
            panic!("expected SELECT");
        };
        let Some(Literal::String(value)) = crate::core::literal(&select.expressions[0]) else {
            panic!("expected string literal");
        };
        value.clone()
    }

    #[test]
    fn authored_escape_sequences_have_documented_values() {
        for (source, expected) in [
            (r"'C:\\user'", r"C:\user"),
            (r"'can\'t'", "can't"),
            (r"'can''t\n'", "can't\n"),
            (r"'\b\f\n\r\t\0'", "\u{0008}\u{000c}\n\r\t\0"),
            (r"'-\041-\x21-\u26c4-'", "-!-!-⛄-"),
            (r"'\z\a\v\Z'", "zavZ"),
        ] {
            let sql = format!("SELECT {source}");
            let prepared = source_sql(&sql, DialectType::Snowflake).unwrap();
            let generated = polyglot_sql::Dialect::get(DialectType::Snowflake)
                .transpile(&prepared, DialectType::DuckDB)
                .unwrap();
            assert_eq!(first_literal(&generated[0], DialectType::DuckDB), expected);
        }
    }

    #[test]
    fn unicode_escapes_follow_snowflake_four_digit_contract() {
        // Snowflake explicitly does not support BigQuery's eight-digit escape:
        // https://docs.snowflake.com/en/migrations/aim-for-datawarehouses/code-conversion/issues-and-troubleshooting/conversion-issues/bigqueryEWI#ssc-ewi-bq0008
        // Unknown escapes drop only the backslash, per the string escape table.
        for (source, expected) in [
            (r"'\U0001F600'", "U0001F600"),
            (r"'\U00110000'", "U00110000"),
            (r"'\Uxyz'", "Uxyz"),
            (r"'\u0000'", "\0"),
            (r"'\uD7FF'", "\u{d7ff}"),
            (r"'\uE000'", "\u{e000}"),
            (r"'\uFFFF'", "\u{ffff}"),
            (r"'\u0041B'", "AB"),
        ] {
            let sql = format!("SELECT {source}");
            let prepared = source_sql(&sql, DialectType::Snowflake).unwrap();
            assert_eq!(first_literal(&prepared, DialectType::Snowflake), expected);
        }
    }

    #[test]
    fn paired_unicode_escapes_decode_supplementary_characters() {
        for (source, expected) in [
            (r"'\uD800\uDC00'", "\u{10000}"),
            (r"'\uD83D\uDE00'", "\u{1f600}"),
            (r"'\uDBC0\uDC00'", "\u{100000}"),
            (r"'\uDBFF\uDFFF'", "\u{10ffff}"),
            (
                r"'é\ud83d\ude00\u0041\uD83D\uDE01!'",
                "é\u{1f600}A\u{1f601}!",
            ),
            (r"'\\uD83D\\uDE00'", r"\uD83D\uDE00"),
        ] {
            let sql = format!("SELECT {source}");
            let prepared = source_sql(&sql, DialectType::Snowflake).unwrap();
            let generated = polyglot_sql::Dialect::get(DialectType::Snowflake)
                .transpile(&prepared, DialectType::DuckDB)
                .unwrap();
            assert_eq!(first_literal(&generated[0], DialectType::DuckDB), expected);
        }
    }

    #[test]
    fn preprocessing_preserves_unicode_offsets_identifiers_comments_and_dollars() {
        let sql = "SELECT 'é', '\\u26c4', $$raw\\n'$$, \"id\\n\" -- \\u1234\n";
        let prepared = source_sql(sql, DialectType::Snowflake).unwrap();
        assert_eq!(
            prepared,
            "SELECT 'é', '⛄', $$raw\\n'$$, \"id\\n\" -- \\u1234\n"
        );
    }

    #[test]
    fn canonical_values_survive_snowflake_output_and_input() {
        for value in [
            r"C:\user",
            "slash\\'quote",
            "\n\t\r\u{0008}\u{000c}\0",
            r"literal\u26c4",
            "é⛄$$",
        ] {
            let expression = Expression::string(value);
            let generated = super::super::dialects::emit(
                expression,
                DialectType::DuckDB,
                DialectType::Snowflake,
            )
            .unwrap();
            let query = format!("SELECT {generated}");
            let decoded = source_sql(&query, DialectType::Snowflake).unwrap();
            assert_eq!(first_literal(&decoded, DialectType::Snowflake), value);
        }
    }

    #[test]
    fn malformed_escapes_fail_instead_of_changing_the_value() {
        for sql in [
            r"SELECT '\x2'",
            r"SELECT '\u123'",
            r"SELECT '\u12G4'",
            r"SELECT '\uD800'",
            r"SELECT '\uDFFF'",
            r"SELECT '\uD83D\u0041'",
            r"SELECT '\uD83D\uD800'",
            r"SELECT '\uDE00\uD83D'",
            r"SELECT '\uD83D \uDE00'",
            r"SELECT '\uD83D\\uDE00'",
            r"SELECT '\uD83D\U0000DE00'",
            r"SELECT '\uD83D\uDE0'",
            r"SELECT '\uD83D\uDE0G'",
            r"SELECT '\04'",
        ] {
            assert!(source_sql(sql, DialectType::Snowflake).is_err(), "{sql}");
        }
    }

    #[test]
    fn nested_typed_function_literals_receive_target_escaping() {
        use polyglot_sql::expressions::{BinaryOp, RegexpReplaceFunc};

        let literal = |text: &str| Expression::string(text);
        let expression = Expression::RegexpReplace(Box::new(RegexpReplaceFunc {
            this: Expression::Concat(Box::new(BinaryOp::new(
                literal(r"root\"),
                literal(r"leaf\"),
            ))),
            pattern: literal(r"\w"),
            replacement: literal(r"\1"),
            flags: None,
            options: None,
        }));
        let generated =
            super::super::dialects::emit(expression, DialectType::DuckDB, DialectType::Snowflake)
                .unwrap();
        for expected in [r"'root\\'", r"'leaf\\'", r"'\\w'", r"'\\1'"] {
            assert!(generated.contains(expected), "{generated}");
        }
        let query = format!("SELECT {generated}");
        let decoded = source_sql(&query, DialectType::Snowflake).unwrap();
        let Expression::Select(select) =
            polyglot_sql::parse_one(&decoded, DialectType::Snowflake).unwrap()
        else {
            panic!("expected SELECT");
        };
        // The typed construction above covers target traversal, but the pinned
        // parser represents REGEXP_REPLACE as an ordinary function on reparse.
        let Expression::Function(function) = &select.expressions[0] else {
            panic!("expected regexp_replace function");
        };
        assert!(function.name.eq_ignore_ascii_case("REGEXP_REPLACE"));
        assert_eq!(function.args.len(), 3);
        assert_eq!(function.args[1], literal(r"\w"));
        assert_eq!(function.args[2], literal(r"\1"));
        assert_eq!(
            function.args[0],
            Expression::Concat(Box::new(BinaryOp::new(
                literal(r"root\"),
                literal(r"leaf\")
            )))
        );
    }

    #[test]
    fn snowflake_rejects_non_ascii_octal_and_hex_escapes() {
        for sql in [
            r"SELECT '\200'",
            r"SELECT '\377'",
            r"SELECT '\x80'",
            r"SELECT '\xFF'",
        ] {
            assert!(source_sql(sql, DialectType::Snowflake).is_err(), "{sql}");
        }
        for (sql, expected) in [(r"SELECT '\177'", "\x7f"), (r"SELECT '\x7f'", "\x7f")] {
            let prepared = source_sql(sql, DialectType::Snowflake).unwrap();
            assert_eq!(first_literal(&prepared, DialectType::Snowflake), expected);
        }
    }

    #[test]
    fn postgres_escape_string_decodes_surrogate_pairs() {
        assert_eq!(
            decode_postgres(r"E'\uD83D\U0000DE00'").unwrap(),
            "\u{1f600}"
        );
        assert_eq!(
            decode_postgres(r"E'\U0000D83D\U0000DE00'").unwrap(),
            "\u{1f600}"
        );
    }
}
