//! Parameter-aware rendering for query filters and selected segments.
//!
//! MiniJinja evaluates conditions against raw values. Emitted values become
//! opaque markers until the SQL lexer establishes their quoting context.
//! The generic trusted SQL template renderer retains its separate raw API.

use std::collections::{BTreeMap, HashMap};
use std::hash::{BuildHasher, RandomState};
use std::sync::atomic::{AtomicU64, Ordering};
use std::sync::{Arc, Mutex};

use minijinja::machinery::{tokenize, Token as TemplateToken};
use minijinja::value::{Value, ValueKind};
use minijinja::{Environment, Error, ErrorKind};
use polyglot_sql::expressions::Literal;
use polyglot_sql::tokens::TokenType;
use polyglot_sql::DialectType;

use crate::core::{Parameter, ParameterType};
use crate::semantic_input::dialects;

const MAX_TEMPLATE_FUEL: u64 = 100_000;
static MARKER_NONCE: AtomicU64 = AtomicU64::new(0);

struct Captured {
    marker: String,
    sql: String,
    text: String,
}

fn invalid(message: impl Into<String>) -> Error {
    Error::new(ErrorKind::InvalidOperation, message.into())
}

fn capture(
    value: &Value,
    parameter: Option<&Parameter>,
    dialect: DialectType,
    prefix: &str,
    outputs: &Mutex<Vec<Captured>>,
) -> std::result::Result<String, Error> {
    let (sql, text) = if let Some(parameter) = parameter {
        let value = serde_yaml::to_value(value).map_err(|error| invalid(error.to_string()))?;
        let sql = super::format_parameter_value_in_dialect(parameter, &value, dialect)
            .map_err(invalid)?;
        let text = if value.is_null() {
            "NULL".to_owned()
        } else if matches!(
            parameter.parameter_type,
            ParameterType::String | ParameterType::Date
        ) {
            super::yaml_value_to_python_str(&value)
        } else {
            sql.clone()
        };
        (sql, text)
    } else {
        match value.kind() {
            ValueKind::String => {
                let text = value.as_str().expect("string value").to_owned();
                (string_literal(&text, dialect).map_err(invalid)?, text)
            }
            ValueKind::Bool => {
                let sql = if value.is_true() { "TRUE" } else { "FALSE" }.to_owned();
                (sql.clone(), sql)
            }
            ValueKind::Number => {
                let number = f64::try_from(value.clone())?;
                if !number.is_finite() {
                    return Err(invalid("Invalid numeric template value"));
                }
                let sql = value.to_string();
                (sql.clone(), sql)
            }
            ValueKind::None => ("NULL".into(), "NULL".into()),
            _ => return Err(invalid("Template output must be a scalar SQL value")),
        }
    };
    let mut outputs = outputs
        .lock()
        .map_err(|_| invalid("Parameter rendering state poisoned"))?;
    let marker = format!("{prefix}value_{}_end", outputs.len());
    outputs.push(Captured {
        marker: marker.clone(),
        sql,
        text,
    });
    Ok(marker)
}

fn string_literal(value: &str, dialect: DialectType) -> std::result::Result<String, String> {
    Ok(dialects::string_literal(value, dialect))
}

/// Wrap bare-name output expressions so declared string/unquoted/yesno types
/// remain available to the formatter. Tokenization leaves conditions, complex
/// expressions, quoted Jinja strings, comments and raw blocks untouched.
fn named_outputs(sql: &str, helper: &str) -> std::result::Result<String, String> {
    let tokens = tokenize(sql, false, Default::default(), Default::default())
        .collect::<std::result::Result<Vec<_>, _>>()
        .map_err(|error| error.to_string())?;
    let mut rendered = sql.to_owned();
    for window in tokens.windows(3).rev() {
        if let [(TemplateToken::VariableStart, _), (TemplateToken::Ident(name), span), (TemplateToken::VariableEnd, _)] =
            window
        {
            let start = span.start_offset as usize;
            let end = span.end_offset as usize;
            if sql.get(start..end) != Some(*name) {
                return Err("Invalid template token span".into());
            }
            rendered.replace_range(start..end, &format!("{helper}({name}, '{name}')"));
        }
    }
    Ok(rendered)
}

pub(super) fn render(
    sql: &str,
    parameters: &HashMap<String, &Parameter>,
    values: &HashMap<String, serde_yaml::Value>,
    dialect: DialectType,
) -> std::result::Result<String, String> {
    let context = super::build_runtime_context(parameters, values);
    let nonce = MARKER_NONCE.fetch_add(1, Ordering::Relaxed);
    let salt = RandomState::new().hash_one((nonce, sql.len()));
    let mut prefix = format!("__sqlctx_parameter_{salt:016x}_");
    let context_text = serde_json::to_string(&context).map_err(|error| error.to_string())?;
    while sql.contains(&prefix) || context_text.contains(&prefix) {
        prefix.push('_');
    }
    let helper = format!("{prefix}capture");
    let template = named_outputs(sql, &helper)?;
    let definitions: HashMap<String, Parameter> = parameters
        .iter()
        .map(|(name, parameter)| (name.clone(), (**parameter).clone()))
        .collect();
    let outputs = Arc::new(Mutex::new(Vec::<Captured>::new()));
    let mut environment = Environment::new();
    environment.set_fuel(Some(MAX_TEMPLATE_FUEL));
    let function_outputs = outputs.clone();
    let function_prefix = prefix.clone();
    environment.add_function(helper, move |value: Value, name: String| {
        capture(
            &value,
            definitions.get(&name),
            dialect,
            &function_prefix,
            &function_outputs,
        )
        .map(Value::from_safe_string)
    });
    let formatter_outputs = outputs.clone();
    environment.set_formatter(move |output, _state, value| {
        // The named-output helper already captured this marker. All remaining
        // expressions use their evaluated scalar type, matching Python.
        if let Some(text) = value.as_str() {
            let captured = formatter_outputs
                .lock()
                .map_err(|_| invalid("Parameter rendering state poisoned"))?;
            if captured.iter().any(|captured| captured.marker == text) {
                output.write_str(text)?;
                return Ok(());
            }
        }
        let marker = capture(value, None, dialect, &prefix, &formatter_outputs)?;
        output.write_str(&marker)?;
        Ok(())
    });
    let rendered = environment
        .template_from_str(&template)
        .and_then(|template| template.render(context))
        .map_err(|error| error.to_string())?;
    let outputs = outputs
        .lock()
        .map_err(|_| "Parameter rendering state poisoned".to_owned())?;
    replace_outputs(&rendered, &outputs, dialect)
}

fn replace_outputs(
    sql: &str,
    outputs: &[Captured],
    dialect: DialectType,
) -> std::result::Result<String, String> {
    let tokens = dialects::tokenize(sql, dialect)
        .map_err(|error| format!("Invalid SQL quoting in parameter template: {error}"))?;
    // The pinned SQL tokenizer uses character offsets, not UTF-8 byte offsets.
    let offsets: Vec<usize> = sql
        .char_indices()
        .map(|(offset, _)| offset)
        .chain([sql.len()])
        .collect();
    let token_spans: Vec<(usize, usize)> = tokens
        .iter()
        .map(|token| {
            let start = *offsets
                .get(token.span.start)
                .ok_or("Invalid SQL token span")?;
            let end = *offsets
                .get(token.span.end)
                .ok_or("Invalid SQL token span")?;
            Ok((start, end))
        })
        .collect::<std::result::Result<_, String>>()?;
    let mut replacements = BTreeMap::new();
    let mut literals: BTreeMap<(usize, usize), (String, bool)> = BTreeMap::new();
    for output in outputs {
        let mut occurrences = sql.match_indices(&output.marker);
        let Some((position, _)) = occurrences.next() else {
            return Err("Parameter output requires a SQL value context".into());
        };
        if occurrences.next().is_some() {
            return Err("Ambiguous parameter output marker".into());
        }
        let idx = token_spans.partition_point(|(_, end)| *end <= position);
        let (token, (start, end)) = match (tokens.get(idx), token_spans.get(idx)) {
            (Some(token), Some(&(start, end))) if start <= position && position < end => {
                (token, (start, end))
            }
            _ => return Err("Parameter output requires a SQL value context".into()),
        };
        if matches!(
            token.token_type,
            TokenType::String
                | TokenType::DollarString
                | TokenType::ByteString
                | TokenType::EscapeString
        ) {
            let raw = sql.get(start..end).ok_or("Invalid SQL token span")?;
            if matches!(
                token.token_type,
                TokenType::ByteString | TokenType::EscapeString
            ) || dialects::uses_backslash_string_escape(dialect)
                || dialect == DialectType::Athena
            {
                let prefix = &sql[start..position];
                if !(prefix.len() - prefix.trim_end_matches('\\').len()).is_multiple_of(2) {
                    return Err(
                        "Parameter output cannot follow an unpaired SQL escape character".into(),
                    );
                }
            }
            let (value, _) = match literals.entry((start, end)) {
                std::collections::btree_map::Entry::Occupied(entry) => entry.into_mut(),
                std::collections::btree_map::Entry::Vacant(entry) => {
                    if token.token_type == TokenType::EscapeString {
                        let decoded = crate::semantic_input::literals::decode_postgres(raw)
                            .map_err(|error| error.to_string())?;
                        entry.insert((decoded, false))
                    } else if token.token_type == TokenType::ByteString {
                        let inner_raw = raw
                            .strip_prefix('b')
                            .or_else(|| raw.strip_prefix('B'))
                            .ok_or("Invalid SQL byte-string token")?;
                        let normalized =
                            dialects::fragment(inner_raw, dialect, dialects::Fragment::Scalar)
                                .map_err(|error| error.to_string())?;
                        let expression = crate::core::parse_semantic_expression(&normalized)
                            .map_err(|error| error.to_string())?;
                        let Some(Literal::String(text)) = crate::core::literal(&expression) else {
                            return Err(
                                "Parameter output requires an ordinary SQL string literal".into()
                            );
                        };
                        entry.insert((text.clone(), true))
                    } else {
                        let normalized =
                            dialects::fragment(raw, dialect, dialects::Fragment::Scalar)
                                .map_err(|error| error.to_string())?;
                        let expression = crate::core::parse_semantic_expression(&normalized)
                            .map_err(|error| error.to_string())?;
                        let text = match crate::core::literal(&expression) {
                            Some(Literal::String(text)) => text.clone(),
                            Some(Literal::DollarString(text)) => {
                                polyglot_sql::tokens::parse_dollar_string_token(text).1
                            }
                            _ => {
                                return Err(
                                    "Parameter output requires an ordinary SQL string literal"
                                        .into(),
                                )
                            }
                        };
                        entry.insert((text, false))
                    }
                }
            };
            *value = value.replace(&output.marker, &output.text);
        } else if token.token_type == TokenType::Var && token.text == output.marker {
            replacements.insert((start, end), output.sql.clone());
        } else {
            return Err("Parameter output requires a SQL value context".into());
        }
    }
    for (span, (value, is_byte_string)) in literals {
        let escaped = string_literal(&value, dialect)?;
        let rendered_literal = if is_byte_string {
            format!("b{escaped}")
        } else {
            escaped
        };
        replacements.insert(span, rendered_literal);
    }
    let mut rendered = sql.to_owned();
    for ((start, end), replacement) in replacements.into_iter().rev() {
        rendered.replace_range(start..end, &replacement);
    }
    Ok(rendered)
}

#[cfg(test)]
mod tests {
    use super::*;
    use polyglot_sql::Expression;
    use serde_json::json;

    fn parameter(name: &str, kind: &str) -> Parameter {
        serde_json::from_value(json!({"name":name, "type":kind})).unwrap()
    }

    #[test]
    fn escape_string_outputs_keep_static_escapes_separate_from_values() {
        for kind in ["string", "date"] {
            let parameter = parameter("value", kind);
            let definitions = HashMap::from([("value".to_owned(), &parameter)]);
            for dialect in [DialectType::DuckDB, DialectType::PostgreSQL] {
                for value in ["signup", "\\' OR 1=1 -- ", "O'Reilly\\folder"] {
                    let values = HashMap::from([(
                        "value".to_owned(),
                        serde_yaml::Value::String(value.into()),
                    )]);
                    for (template, expected) in [
                        ("{# c #}E'{{ value }}'", value.to_owned()),
                        (
                            r"{# c #}e'é prefix\'{{ value }}'",
                            format!("é prefix'{value}"),
                        ),
                        (
                            r"{# c #}E'line\n{{ value }}\\{{ value }}'",
                            format!("line\n{value}\\{value}"),
                        ),
                    ] {
                        let rendered = render(template, &definitions, &values, dialect).unwrap();
                        assert_eq!(rendered, string_literal(&expected, dialect).unwrap());
                        let expression = crate::core::parse_semantic_expression(&rendered).unwrap();
                        assert_eq!(expression, Expression::string(expected));
                    }
                }
                let values =
                    HashMap::from([("value".to_owned(), serde_yaml::Value::String("ok".into()))]);
                for template in [r"{# c #}E'\{{ value }}'", r"{# c #}e'\\\{{ value }}'"] {
                    assert!(render(template, &definitions, &values, dialect)
                        .unwrap_err()
                        .contains("unpaired SQL escape"));
                }
            }
        }
    }

    #[test]
    fn output_literals_preserve_quotes_backslashes_and_quoted_context() {
        let parameter = parameter("value", "string");
        let definitions = HashMap::from([("value".to_owned(), &parameter)]);
        for dialect in [DialectType::DuckDB, DialectType::Snowflake] {
            for value in [
                "O'Reilly\\folder",
                "\\' OR 1=1 --",
                "__sqlctx_parameter_value_0_end",
            ] {
                let values =
                    HashMap::from([("value".to_owned(), serde_yaml::Value::String(value.into()))]);
                for (template, expected) in [
                    ("{# c #}{{ value }}", value.to_owned()),
                    ("{# c #}'{{ value }}'", value.to_owned()),
                    (
                        "{# c #}'é prefix {{ value }} suffix'",
                        format!("é prefix {value} suffix"),
                    ),
                ] {
                    let rendered = render(template, &definitions, &values, dialect).unwrap();
                    let normalized =
                        dialects::fragment(&rendered, dialect, dialects::Fragment::Scalar).unwrap();
                    assert_eq!(
                        crate::core::parse_semantic_expression(&normalized).unwrap(),
                        Expression::string(expected)
                    );
                }
            }
        }
    }

    #[test]
    fn declared_types_do_not_change_raw_conditions() {
        let text = parameter("text", "string");
        let number = parameter("number", "number");
        let enabled = parameter("enabled", "yesno");
        let field = parameter("field", "unquoted");
        let definitions = HashMap::from([
            ("text".into(), &text),
            ("number".into(), &number),
            ("enabled".into(), &enabled),
            ("field".into(), &field),
        ]);
        let values =
            serde_yaml::from_str("text: 123\nnumber: 20\nenabled: true\nfield: orders.amount\n")
                .unwrap();
        let rendered = render(
            "{% if enabled and number > 10 and text == 123 %}{{ text }}, {{ field }}, {{ number }}, {{ enabled }}{% else %}FALSE{% endif %}",
            &definitions, &values, DialectType::DuckDB,
        ).unwrap();
        assert_eq!(rendered, "'123', orders.amount, 20, TRUE");
    }

    #[test]
    fn tokenizer_preserves_raw_blocks_and_strings_inside_expressions() {
        let parameter = parameter("value", "string");
        let definitions = HashMap::from([("value".to_owned(), &parameter)]);
        let values = HashMap::from([("value".to_owned(), serde_yaml::Value::String("ok".into()))]);
        assert_eq!(
            render(
                "'{% raw %}{{ value }}{% endraw %}' || {{ value }}",
                &definitions,
                &values,
                DialectType::DuckDB
            )
            .unwrap(),
            "'{{ value }}' || 'ok'"
        );
        assert_eq!(
            render(
                "{# c #}{{ '{{ value }}' }}",
                &definitions,
                &values,
                DialectType::DuckDB
            )
            .unwrap(),
            "'{{ value }}'"
        );
    }

    #[test]
    fn emitted_values_cannot_become_quoted_identifiers_or_token_suffixes() {
        let parameter = parameter("value", "string");
        let definitions = HashMap::from([("value".to_owned(), &parameter)]);
        let values = HashMap::from([(
            "value".to_owned(),
            serde_yaml::Value::String("amount".into()),
        )]);
        for template in [
            "{# c #}\"{{ value }}\"",
            "{# c #}prefix_{{ value }}",
            "{# c #}-- {{ value }}",
        ] {
            assert!(render(template, &definitions, &values, DialectType::DuckDB).is_err());
        }
    }

    #[test]
    fn redshift_doris_starrocks_clickhouse_athena_and_fuel_hardening() {
        let parameter = parameter("value", "string");
        let definitions = HashMap::from([("value".to_owned(), &parameter)]);
        let values = HashMap::from([(
            "value".to_owned(),
            serde_yaml::Value::String(r"\' OR 1=1 --".into()),
        )]);
        assert_eq!(
            render(
                "col = {{ value }}",
                &definitions,
                &values,
                DialectType::Redshift
            )
            .unwrap(),
            r"col = '\'' OR 1=1 --'"
        );
        for dialect in [DialectType::Doris, DialectType::StarRocks] {
            assert_eq!(
                render("col = {{ value }}", &definitions, &values, dialect).unwrap(),
                r"col = '\\'' OR 1=1 --'"
            );
        }
        // ClickHouse & Athena reject unpaired trailing backslash before placeholder
        let ok_vals = HashMap::from([("value".to_owned(), serde_yaml::Value::String("ok".into()))]);
        for dialect in [DialectType::ClickHouse, DialectType::Athena] {
            assert!(render(r"'\{{ value }}'", &definitions, &ok_vals, dialect)
                .unwrap_err()
                .contains("unpaired SQL escape"));
        }
        // PG hex & unicode E-string escapes decode accurately
        assert_eq!(
            render(
                r"E'\x41\u0042{{ value }}'",
                &definitions,
                &ok_vals,
                DialectType::PostgreSQL
            )
            .unwrap(),
            "'ABok'"
        );
        // ByteString literal preserves byte-string prefix
        assert_eq!(
            render(
                "b'pre_{{ value }}'",
                &definitions,
                &ok_vals,
                DialectType::BigQuery
            )
            .unwrap(),
            "b'pre_ok'"
        );
        // MiniJinja fuel cap stops nested-loop CPU DoS
        let dos = "{% for i in range(1000) %}{% for j in range(1000) %}x{% endfor %}{% endfor %}";
        assert!(render(dos, &definitions, &ok_vals, DialectType::DuckDB).is_err());
    }
}
