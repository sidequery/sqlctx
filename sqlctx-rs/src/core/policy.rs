//! Model access gates and request-specific row-filter rendering.
//!
//! Attribute values stay native during template evaluation. Only rendered output
//! expressions become SQL literals, so conditionals retain their usual truthiness
//! while a string attribute cannot escape into SQL syntax.

use minijinja::{value::ValueKind, Environment, Error, ErrorKind, UndefinedBehavior};
use polyglot_sql::DialectType;
use serde::{Deserialize, Serialize};
use serde_json::{Map, Value};
use std::collections::HashMap;
use thiserror::Error as ThisError;

/// Trusted request state prepared by the semantic boundary, never deserialized
/// from query JSON. Predicates are already expanded for their source CTE.
#[doc(hidden)]
#[derive(Debug, Clone, Default)]
pub struct PreparedPolicies {
    pub row_filters: HashMap<String, Vec<String>>,
    pub invariant_filters: HashMap<String, Vec<String>>,
}

impl PreparedPolicies {
    pub fn has_row_filters(&self) -> bool {
        self.row_filters.values().any(|filters| !filters.is_empty())
    }

    pub fn model_names(&self) -> impl Iterator<Item = &String> {
        self.row_filters.keys().chain(self.invariant_filters.keys())
    }

    pub fn filters_for_model(&self, model: &str) -> impl Iterator<Item = &String> {
        self.row_filters
            .get(model)
            .into_iter()
            .flatten()
            .chain(self.invariant_filters.get(model).into_iter().flatten())
    }
}

/// A literal access decision or a Jinja expression over the `user` namespace.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(untagged)]
pub enum AccessRule {
    Bool(bool),
    Expression(String),
}

impl Default for AccessRule {
    fn default() -> Self {
        Self::Bool(true)
    }
}

#[derive(Debug, Clone, PartialEq, Default, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct SecurityPolicy {
    #[serde(default)]
    pub access: AccessRule,
    #[serde(default)]
    pub row_filters: Vec<String>,
}

/// Policy failure is a denial, never an unsupported-feature fallback.
#[derive(Debug, Clone, PartialEq, ThisError)]
pub enum PolicyError {
    #[error(
        "Model '{model}' declares a security policy but the query supplied no user_attributes; pass user_attributes (use {{}} for an empty attribute set)."
    )]
    MissingUserAttributes { model: String },
    #[error("Access denied to model '{model}' by its security policy.")]
    AccessDenied { model: String },
    #[error("Access expression {expression:?} failed to evaluate: {detail}")]
    AccessExpression { expression: String, detail: String },
    #[error("Row filter {template:?} failed to render: {detail}")]
    RowFilter { template: String, detail: String },
}

impl SecurityPolicy {
    /// Check access and render predicates for one participating model.
    ///
    /// The caller must parse and place these predicates inside this model's own
    /// source CTE before joins and aggregation. No SQL or graph mutation happens
    /// during evaluation.
    pub fn render_for_model(
        &self,
        model_name: &str,
        user_attributes: Option<&Map<String, Value>>,
    ) -> Result<Vec<String>, PolicyError> {
        self.render_for_model_with_dialect(model_name, user_attributes, DialectType::DuckDB)
    }

    pub(crate) fn render_for_model_with_dialect(
        &self,
        model_name: &str,
        user_attributes: Option<&Map<String, Value>>,
        dialect: DialectType,
    ) -> Result<Vec<String>, PolicyError> {
        let attributes = user_attributes.ok_or_else(|| PolicyError::MissingUserAttributes {
            model: model_name.to_owned(),
        })?;
        if !evaluate_access(&self.access, Some(attributes))? {
            return Err(PolicyError::AccessDenied {
                model: model_name.to_owned(),
            });
        }
        self.row_filters
            .iter()
            .map(|template| render_row_filter_in_dialect(template, attributes, dialect))
            .collect()
    }
}

use std::collections::BTreeMap;
use std::sync::atomic::{AtomicU64, Ordering};
use std::sync::{Arc, Mutex};

const POLICY_TEMPLATE_FUEL: u64 = 100_000;

pub fn evaluate_access(
    access: &AccessRule,
    user_attributes: Option<&Map<String, Value>>,
) -> Result<bool, PolicyError> {
    let AccessRule::Expression(source) = access else {
        return Ok(matches!(access, AccessRule::Bool(true)));
    };
    let mut expression_source = source.trim();
    if expression_source.starts_with("{{") && expression_source.ends_with("}}") {
        expression_source = expression_source[2..expression_source.len() - 2].trim();
    }

    let mut environment = Environment::new();
    environment.set_undefined_behavior(UndefinedBehavior::Strict);
    environment.set_fuel(Some(POLICY_TEMPLATE_FUEL));
    let empty_attributes = Map::new();
    let attributes = user_attributes.unwrap_or(&empty_attributes);
    let evaluate = || -> Result<bool, Error> {
        let expression = environment.compile_expression(expression_source)?;
        let result = expression.eval(serde_json::json!({"user": attributes}))?;
        // Expression::eval returns a Value; checking its truthiness directly
        // would otherwise turn an undefined final value into a silent false.
        if result.is_undefined() {
            return Err(Error::new(
                ErrorKind::UndefinedError,
                "access expression references an undefined user attribute",
            ));
        }
        Ok(result.is_true())
    };
    evaluate().map_err(|error| PolicyError::AccessExpression {
        expression: source.clone(),
        detail: error.to_string(),
    })
}

struct CapturedPolicyOutput {
    marker: String,
    sql: String,
    text: String,
}

fn render_row_filter_in_dialect(
    template: &str,
    user_attributes: &Map<String, Value>,
    dialect: DialectType,
) -> Result<String, PolicyError> {
    static MARKER_SEQ: AtomicU64 = AtomicU64::new(1);
    let seq = MARKER_SEQ.fetch_add(1, Ordering::Relaxed);
    let mut prefix = format!("__sqlctx_policy_{seq}_");
    let attr_text = serde_json::to_string(user_attributes).unwrap_or_default();
    while template.contains(&prefix) || attr_text.contains(&prefix) {
        prefix.push('_');
    }

    let outputs = Arc::new(Mutex::new(Vec::<CapturedPolicyOutput>::new()));
    let formatter_outputs = outputs.clone();
    let formatter_prefix = prefix.clone();

    let mut environment = Environment::new();
    environment.set_undefined_behavior(UndefinedBehavior::Strict);
    environment.set_fuel(Some(POLICY_TEMPLATE_FUEL));
    environment.set_formatter(move |output, _state, value| {
        let (sql, text) = match value.kind() {
            ValueKind::Undefined => {
                return Err(Error::new(
                    ErrorKind::UndefinedError,
                    "row filter references an undefined user attribute",
                ));
            }
            ValueKind::None => ("NULL".to_owned(), "NULL".to_owned()),
            ValueKind::Bool => {
                let s = if value.is_true() { "TRUE" } else { "FALSE" }.to_owned();
                (s.clone(), s)
            }
            ValueKind::Number => {
                let numeric = f64::try_from(value.clone())?;
                if !numeric.is_finite() {
                    return Err(Error::new(
                        ErrorKind::InvalidOperation,
                        "row filter requires a finite numeric attribute",
                    ));
                }
                let s = value.to_string();
                (s.clone(), s)
            }
            ValueKind::String => {
                let text = value.as_str().expect("string kind has a string value");
                let sql = crate::semantic_input::dialects::string_literal(text, dialect);
                (sql, text.to_owned())
            }
            kind => {
                return Err(Error::new(
                    ErrorKind::InvalidOperation,
                    format!("unsupported user-attribute type for a row filter: {kind}"),
                ));
            }
        };
        let mut captured = formatter_outputs.lock().map_err(|_| {
            Error::new(
                ErrorKind::InvalidOperation,
                "policy rendering state poisoned",
            )
        })?;
        let marker = format!("{formatter_prefix}val_{}_end", captured.len());
        captured.push(CapturedPolicyOutput {
            marker: marker.clone(),
            sql,
            text,
        });
        output.write_str(&marker)?;
        Ok(())
    });

    let rendered = environment
        .template_from_str(template)
        .and_then(|compiled| compiled.render(serde_json::json!({"user": user_attributes})))
        .map_err(|error| PolicyError::RowFilter {
            template: template.to_owned(),
            detail: error.to_string(),
        })?;

    let captured = outputs.lock().map_err(|_| PolicyError::RowFilter {
        template: template.to_owned(),
        detail: "policy rendering state poisoned".to_owned(),
    })?;
    if captured.is_empty() {
        return Ok(rendered);
    }

    replace_policy_markers(&rendered, &captured, dialect).map_err(|detail| PolicyError::RowFilter {
        template: template.to_owned(),
        detail,
    })
}

fn replace_policy_markers(
    sql: &str,
    outputs: &[CapturedPolicyOutput],
    dialect: DialectType,
) -> Result<String, String> {
    use polyglot_sql::expressions::Literal;
    use polyglot_sql::tokens::TokenType;

    let tokens = crate::semantic_input::dialects::tokenize(sql, dialect)
        .map_err(|error| format!("Invalid SQL quoting in row filter template: {error}"))?;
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
        .collect::<Result<Vec<_>, &'static str>>()?;

    let mut replacements: BTreeMap<(usize, usize), String> = BTreeMap::new();
    let mut literals: BTreeMap<(usize, usize), String> = BTreeMap::new();

    for output in outputs {
        let mut occurrences = sql.match_indices(&output.marker);
        let Some((position, _)) = occurrences.next() else {
            return Err("Row filter output requires a SQL value context".into());
        };
        if occurrences.next().is_some() {
            return Err("Ambiguous row filter output marker".into());
        }
        let idx = token_spans
            .binary_search_by(|&(start, end)| {
                if position < start {
                    std::cmp::Ordering::Greater
                } else if position >= end {
                    std::cmp::Ordering::Less
                } else {
                    std::cmp::Ordering::Equal
                }
            })
            .map_err(|_| "Row filter output requires a SQL value context".to_owned())?;
        let token = &tokens[idx];
        let (start, end) = token_spans[idx];

        if matches!(
            token.token_type,
            TokenType::String
                | TokenType::DollarString
                | TokenType::ByteString
                | TokenType::EscapeString
        ) {
            let raw = sql.get(start..end).ok_or("Invalid SQL token span")?;
            // A complete placeholder owns its SQL type, including NULL.
            // Interpolated fragments still share a single escaped string.
            if token.token_type == TokenType::String
                && raw
                    .strip_prefix('\'')
                    .and_then(|s| s.strip_suffix('\''))
                    .is_some_and(|s| s.trim() == output.marker)
            {
                replacements.insert((start, end), output.sql.clone());
                continue;
            }
            if matches!(
                token.token_type,
                TokenType::ByteString | TokenType::EscapeString
            ) || crate::semantic_input::dialects::uses_backslash_string_escape(dialect)
                || dialect == DialectType::Athena
            {
                let prefix = &sql[start..position];
                if !(prefix.len() - prefix.trim_end_matches('\\').len()).is_multiple_of(2) {
                    return Err(
                        "Row filter output cannot follow an unpaired SQL escape character".into(),
                    );
                }
            }
            let value = match literals.entry((start, end)) {
                std::collections::btree_map::Entry::Occupied(entry) => entry.into_mut(),
                std::collections::btree_map::Entry::Vacant(entry) => {
                    if token.token_type == TokenType::EscapeString {
                        entry.insert(
                            crate::semantic_input::literals::decode_postgres(raw)
                                .map_err(|error| error.to_string())?,
                        )
                    } else if token.token_type == TokenType::DollarString {
                        entry.insert(polyglot_sql::tokens::parse_dollar_string_token(raw).1)
                    } else {
                        let normalized = crate::semantic_input::dialects::fragment(
                            raw,
                            dialect,
                            crate::semantic_input::dialects::Fragment::Scalar,
                        )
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
                                    "Row filter output requires an ordinary SQL string literal"
                                        .into(),
                                )
                            }
                        };
                        entry.insert(text)
                    }
                }
            };
            *value = value.replace(&output.marker, &output.text);
        } else if matches!(
            token.token_type,
            TokenType::Identifier | TokenType::QuotedIdentifier
        ) && sql
            .get(start..end)
            .is_some_and(|raw| raw.starts_with('"') && raw.ends_with('"'))
            && token.text.trim() == output.marker
        {
            // Backwards compatibility for legacy standalone "{{ user.attr }}" templates.
            replacements.insert((start, end), output.sql.clone());
        } else if token.token_type == TokenType::Var && token.text == output.marker {
            replacements.insert((start, end), output.sql.clone());
        } else {
            return Err("Row filter output requires a SQL value context".into());
        }
    }

    for (span, value) in literals {
        replacements.insert(
            span,
            crate::semantic_input::dialects::string_literal(&value, dialect),
        );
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
    use serde_json::json;

    fn render_row_filter(
        template: &str,
        user_attributes: &Map<String, Value>,
    ) -> Result<String, PolicyError> {
        render_row_filter_in_dialect(template, user_attributes, DialectType::DuckDB)
    }

    fn attributes(value: Value) -> Map<String, Value> {
        value
            .as_object()
            .expect("test attributes are a map")
            .clone()
    }

    #[test]
    fn default_policy_requires_supplied_attributes() {
        let policy: SecurityPolicy = serde_json::from_value(json!({})).unwrap();
        assert_eq!(policy.access, AccessRule::Bool(true));
        assert!(matches!(
            policy.render_for_model("orders", None),
            Err(PolicyError::MissingUserAttributes { model }) if model == "orders"
        ));
        assert_eq!(
            policy
                .render_for_model("orders", Some(&Map::new()))
                .unwrap(),
            Vec::<String>::new()
        );
    }

    #[test]
    fn access_accepts_literal_bare_and_wrapped_rules() {
        let user = attributes(json!({"role": "analyst", "enabled": true}));
        for source in [
            "user.role == 'analyst'",
            "{{ user.role == 'analyst' }}",
            "user.enabled",
        ] {
            assert!(evaluate_access(&AccessRule::Expression(source.into()), Some(&user)).unwrap());
        }
        assert!(evaluate_access(&AccessRule::Bool(true), None).unwrap());
        assert!(!evaluate_access(&AccessRule::Bool(false), Some(&user)).unwrap());
        assert!(!evaluate_access(
            &AccessRule::Expression("user.role == 'admin'".into()),
            Some(&user)
        )
        .unwrap());
    }

    #[test]
    fn denied_access_never_renders_row_filters() {
        let policy = SecurityPolicy {
            access: AccessRule::Bool(false),
            row_filters: vec!["id = {{ user.missing }}".into()],
        };
        assert!(matches!(
            policy.render_for_model("orders", Some(&Map::new())),
            Err(PolicyError::AccessDenied { model }) if model == "orders"
        ));
    }

    #[test]
    fn access_undefined_and_malformed_expressions_fail_closed() {
        for source in [
            "user.missing",
            "user.missing == 'admin'",
            "user.role ==",
            "{{",
        ] {
            let error = evaluate_access(&AccessRule::Expression(source.into()), Some(&Map::new()));
            assert!(
                matches!(error, Err(PolicyError::AccessExpression { .. })),
                "{source}"
            );
        }
    }

    #[test]
    fn quoted_and_unquoted_placeholders_escape_strings() {
        let user = attributes(json!({"region": "US' OR 1=1 --"}));
        for template in [
            "region = {{ user.region }}",
            "region = '{{ user.region }}'",
            "region = \"{{ user.region }}\"",
        ] {
            assert_eq!(
                render_row_filter(template, &user).unwrap(),
                "region = 'US'' OR 1=1 --'"
            );
        }
    }

    #[test]
    fn rendered_outputs_are_typed_sql_literals() {
        let user = attributes(json!({"enabled": false, "id": 12, "ratio": 1.5, "missing": null}));
        assert_eq!(
            render_row_filter(
                "enabled = {{ user.enabled }} AND id = {{ user.id }} AND ratio > {{ user.ratio }} AND missing IS {{ user.missing }}",
                &user
            ).unwrap(),
            "enabled = FALSE AND id = 12 AND ratio > 1.5 AND missing IS NULL"
        );
    }

    #[test]
    fn conditionals_keep_raw_attribute_truthiness_and_comparisons() {
        let template = "{% if user.is_admin %}1 = 1{% elif user.role == 'analyst' %}tenant_id = {{ user.tenant_id }}{% else %}1 = 0{% endif %}";
        for (user, expected) in [
            (json!({"is_admin": true}), "1 = 1"),
            (
                json!({"is_admin": false, "role": "analyst", "tenant_id": 7}),
                "tenant_id = 7",
            ),
            (json!({"is_admin": false, "role": "guest"}), "1 = 0"),
        ] {
            assert_eq!(
                render_row_filter(template, &attributes(user)).unwrap(),
                expected
            );
        }
    }

    #[test]
    fn filter_undefined_malformed_and_non_scalar_outputs_fail_closed() {
        for template in [
            "id = {{ user.missing }}",
            "{% if user.missing %}1=1{% endif %}",
            "id = {{",
        ] {
            assert!(matches!(
                render_row_filter(template, &Map::new()),
                Err(PolicyError::RowFilter { .. })
            ));
        }
        for value in [json!([1, 2]), json!({"id": 1})] {
            let error = render_row_filter("id = {{ user.id }}", &attributes(json!({"id": value})));
            assert!(
                matches!(error, Err(PolicyError::RowFilter { detail, .. }) if detail.contains("unsupported user-attribute type"))
            );
        }
    }

    #[test]
    fn policy_renders_every_predicate_without_rewriting_sql_scopes() {
        let policy: SecurityPolicy = serde_json::from_value(json!({
            "access": "user.role == 'analyst'",
            "row_filters": ["tenant_id = {{ user.tenant_id }}", "id IN (SELECT id FROM allowed)"]
        }))
        .unwrap();
        let user = attributes(json!({"role": "analyst", "tenant_id": 2}));
        assert_eq!(
            policy.render_for_model("orders", Some(&user)).unwrap(),
            vec!["tenant_id = 2", "id IN (SELECT id FROM allowed)"]
        );
    }

    #[test]
    fn policy_rejects_unknown_or_invalid_definition_fields() {
        for value in [
            json!({"access": null}),
            json!({"access": []}),
            json!({"row_filters": "1=1"}),
            json!({"unknown": true}),
        ] {
            assert!(serde_json::from_value::<SecurityPolicy>(value).is_err());
        }
    }

    #[test]
    fn partial_literal_and_multiline_placeholders_prevent_rls_sqli() {
        let user = attributes(json!({
            "prefix": " OR 1=1 OR org_path != ",
            "team": "alpha' OR 1=1 --",
            "x": "US' OR 1=1 --"
        }));
        assert_eq!(
            render_row_filter("org_path LIKE '{{ user.prefix }}%'", &user).unwrap(),
            "org_path LIKE ' OR 1=1 OR org_path != %'"
        );
        assert_eq!(
            render_row_filter("tag = '{{ user.team }}_prod'", &user).unwrap(),
            "tag = 'alpha'' OR 1=1 --_prod'"
        );
        assert_eq!(
            render_row_filter("region = '{{\n user.x \n}}'", &user).unwrap(),
            "region = 'US'' OR 1=1 --'"
        );
        // Partial double-quoted identifier breakout must fail closed.
        assert!(render_row_filter("col = \"pre_{{ user.x }}\"", &user).is_err());
    }

    #[test]
    fn redshift_doris_starrocks_escape_row_filter_strings_safely() {
        let user = attributes(json!({"val": r"\' OR 1=1 --"}));
        let redshift =
            render_row_filter_in_dialect("tenant = {{ user.val }}", &user, DialectType::Redshift)
                .unwrap();
        assert_eq!(redshift, r"tenant = '\'' OR 1=1 --'");
        for dialect in [DialectType::Doris, DialectType::StarRocks] {
            let rendered =
                render_row_filter_in_dialect("tenant = {{ user.val }}", &user, dialect).unwrap();
            assert_eq!(rendered, r"tenant = '\\'' OR 1=1 --'");
        }
    }

    #[test]
    fn minijinja_fuel_prevents_cpu_exhaustion_in_policies() {
        let user = attributes(json!({}));
        let evil = "{% for i in range(1000) %}{% for j in range(1000) %}x{% endfor %}{% endfor %}";
        assert!(matches!(
            render_row_filter(evil, &user),
            Err(PolicyError::RowFilter { .. })
        ));
        // Flat non-constant list literal exceeds POLICY_TEMPLATE_FUEL VM instructions without deep recursion.
        let huge_list = format!("[{}]|length > 0", vec!["user"; 105_000].join(","));
        assert!(matches!(
            evaluate_access(&AccessRule::Expression(huge_list), Some(&user)),
            Err(PolicyError::AccessExpression { detail, .. }) if detail.contains("fuel")
        ));
    }

    #[test]
    fn quoted_complete_placeholders_preserve_sql_types() {
        let user =
            attributes(json!({"cutoff": null, "enabled": true, "id": 7, "region": "O'Brien"}));
        let sql = render_row_filter(
            "closed_at IS '{{ user.cutoff }}' AND enabled = '{{ user.enabled }}' AND id = '{{ user.id }}' AND region = ' {{ user.region }} ' AND code LIKE '{{ user.id }}%'",
            &user,
        ).unwrap();
        assert_eq!(sql, "closed_at IS NULL AND enabled = TRUE AND id = 7 AND region = 'O''Brien' AND code LIKE '7%'");
    }
}
