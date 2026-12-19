//! A semantic key expression always binds its inputs to the physical source.
//! Reusing a key's own name in its SQL is a raw column reference, not recursion.

use std::collections::{HashMap, HashSet};

use polyglot_sql::expressions::{Literal, StrToDate};
use polyglot_sql::{DialectType, Expression};

use super::{
    parse_semantic_expression, replace_semantic_columns, semantic_column_references, Model,
    SemanticGraph,
};
use crate::error::{Result, SqlctxError};

fn unsupported() -> SqlctxError {
    SqlctxError::UnsupportedSemanticFeatures {
        capabilities: vec!["dimension.computed_key_expression".into()],
    }
}

// Deliberately exclude aggregates, windows, subqueries and arbitrary functions.
// These row-local operators cannot depend on another row or evaluation order.
fn normalize_key_scalar(expression: &mut Expression) -> bool {
    match expression {
        Expression::Column(column) => !column.join_mark,
        Expression::Literal(_) => true,
        Expression::Add(binary)
        | Expression::Sub(binary)
        | Expression::Mul(binary)
        | Expression::Div(binary)
        | Expression::Mod(binary)
        | Expression::Concat(binary) => {
            normalize_key_scalar(&mut binary.left) && normalize_key_scalar(&mut binary.right)
        }
        Expression::Paren(paren) => normalize_key_scalar(&mut paren.this),
        Expression::Neg(unary) => normalize_key_scalar(&mut unary.this),
        Expression::Lower(lower) => normalize_key_scalar(&mut lower.this),
        Expression::Cast(cast) => {
            cast.format.is_none() && cast.default.is_none() && normalize_key_scalar(&mut cast.this)
        }
        Expression::DPipe(concat) => {
            concat.safe.is_none()
                && normalize_key_scalar(&mut concat.this)
                && normalize_key_scalar(&mut concat.expression)
        }
        Expression::Coalesce(arguments) => {
            arguments.expressions.iter_mut().all(normalize_key_scalar)
        }
        Expression::RegexpExtract(extract) => {
            normalize_key_scalar(&mut extract.this)
                && normalize_key_scalar(&mut extract.pattern)
                && extract.group.as_mut().is_none_or(normalize_key_scalar)
        }
        Expression::Function(function)
            if !function.quoted
                && !function.distinct
                && ((function.name.eq_ignore_ascii_case("REGEXP_EXTRACT")
                    && (2..=4).contains(&function.args.len()))
                    || (function.name.eq_ignore_ascii_case("CONCAT")
                        && !function.args.is_empty())) =>
        {
            function.args.iter_mut().all(normalize_key_scalar)
        }
        // BigQuery exports can retain PARSE_DATE in an identity expression.
        // The typed AST emits the right argument order and cast for DuckDB.
        Expression::Function(function)
            if !function.quoted
                && !function.distinct
                && function.name.eq_ignore_ascii_case("PARSE_DATE") =>
        {
            let [unit, value] = function.args.as_mut_slice() else {
                return false;
            };
            let Some(Literal::String(format)) = crate::core::literal(unit) else {
                return false;
            };
            if !matches!(format.as_str(), "%Y%m%d" | "%Y-%m-%d") || !normalize_key_scalar(value) {
                return false;
            }
            *expression = Expression::StrToDate(Box::new(StrToDate {
                this: Box::new(value.clone()),
                format: Some(format.clone()),
                safe: None,
            }));
            true
        }
        Expression::DateTrunc(trunc) | Expression::TimestampTrunc(trunc) => {
            normalize_key_scalar(&mut trunc.this)
        }
        Expression::Function(function)
            if !function.quoted
                && function.name.eq_ignore_ascii_case("DATE_TRUNC")
                && function.args.len() == 2 =>
        {
            matches!(
                crate::core::literal(&function.args[0]),
                Some(Literal::String(_))
            ) && normalize_key_scalar(&mut function.args[1])
        }
        _ => false,
    }
}

fn source_column(alias: Option<&str>, key: &str, dialect: DialectType) -> Result<Expression> {
    fn identifier(name: &str, dialect: DialectType) -> String {
        // CTE declarations preserve case for these targets, including DuckDB
        // intermediate SQL that is later emitted as PostgreSQL or Redshift.
        let preserve_case = matches!(
            dialect,
            DialectType::DuckDB | DialectType::PostgreSQL | DialectType::Redshift
        ) && name.chars().any(|character| character.is_ascii_uppercase());
        let mut chars = name.chars();
        if !preserve_case
            && chars
                .next()
                .is_some_and(|c| c.is_ascii_alphabetic() || c == '_')
            && chars.all(|c| c.is_ascii_alphanumeric() || c == '_')
        {
            name.to_string()
        } else {
            format!("\"{}\"", name.replace('"', "\"\""))
        }
    }
    let sql = alias.map_or_else(
        || identifier(key, dialect),
        |alias| {
            format!(
                "{}.{}",
                identifier(alias, dialect),
                identifier(key, dialect)
            )
        },
    );
    // DATE and TIME are also type tokens. The key is known to be a column
    // here, so quote it if the parser would otherwise interpret it as SQL.
    if let Ok(column @ Expression::Column(_)) = parse_semantic_expression(&sql) {
        return Ok(column);
    }
    let quoted = format!("\"{}\"", key.replace('"', "\"\""));
    match alias {
        Some(alias) => {
            parse_semantic_expression(&format!("{}.{}", identifier(alias, dialect), quoted))
        }
        None => parse_semantic_expression(&quoted),
    }
}

/// Validate and bind a declared key (including a foreign-key dimension).
/// SQL inputs remain physical columns even when their names shadow dimensions.
pub fn key_expression(
    model: &Model,
    key: &str,
    alias: Option<&str>,
    dialect: DialectType,
) -> Result<Expression> {
    let Some(dimension) = model.get_dimension(key) else {
        return source_column(alias, key, dialect);
    };
    if dimension.window.is_some() {
        return Err(unsupported());
    }
    let Some(sql) = dimension.sql.as_deref().filter(|sql| *sql != key) else {
        return source_column(alias, key, dialect);
    };
    let owner = format!("\"{}\"", model.name.replace('"', "\"\""));
    let sql = super::replace_model_placeholder(sql, Some(&owner))?;
    let mut expression = parse_semantic_expression(&sql)?;
    let identity = matches!(&expression, Expression::Column(column)
        if column.name.name == key && column.table.as_ref().is_none_or(|owner| owner.name == model.name));
    // A time dimension's grain controls display, not its row identity. Joins and
    // deduplication must keep the unbucketed expression even when it has a grain.
    if !identity
        && dimension.granularity.is_some()
        && dimension.r#type != super::DimensionType::Time
    {
        return Err(unsupported());
    }
    if !normalize_key_scalar(&mut expression) {
        return Err(unsupported());
    }
    let columns = semantic_column_references(&sql)?;
    if columns.is_empty() {
        return Err(unsupported());
    }
    let mut replacements = HashMap::new();
    for column in columns {
        if column
            .model
            .as_deref()
            .is_some_and(|owner| owner != model.name)
            || column.aggregate_input
        {
            return Err(unsupported());
        }
        let replacement = source_column(alias, &column.field, dialect)?;
        let replacement = polyglot_sql::generate(&replacement, dialect)
            .map_err(|error| SqlctxError::SqlGeneration(error.to_string()))?;
        replacements.insert((column.model, column.field), replacement);
    }
    replace_semantic_columns(expression, &replacements)
}

pub fn semantic_key_names(graph: &SemanticGraph, model: &Model) -> HashSet<String> {
    let mut keys: HashSet<_> = model.primary_keys().into_iter().collect();
    // Use resolved adjacency so omitted keys, direction, roles and junctions
    // follow the same contract as the actual joins.
    keys.extend(graph.join_key_names(&model.name));
    keys
}

pub fn is_computed_key(model: &Model, key: &str) -> Result<bool> {
    let expression = key_expression(model, key, None, DialectType::DuckDB)?;
    if let Expression::Column(column) = &expression {
        return Ok(column.name.name != key || column.table.is_some());
    }
    // Column replacement nodes are Raw; parse the bound result to distinguish
    // an identity column from a renamed column or a computed expression.
    let sql = polyglot_sql::generate(&expression, DialectType::DuckDB)
        .map_err(|error| SqlctxError::SqlGeneration(error.to_string()))?;
    Ok(
        !matches!(parse_semantic_expression(&sql)?, Expression::Column(column) if column.name.name == key && column.table.is_none()),
    )
}

pub fn has_computed_keys(graph: &SemanticGraph, model: &Model) -> Result<bool> {
    for key in semantic_key_names(graph, model) {
        if is_computed_key(model, &key)? {
            return Ok(true);
        }
    }
    Ok(false)
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::core::Dimension;

    #[test]
    fn date_and_time_identities_are_physical_columns() {
        for name in ["date", "time", "timestamp"] {
            let model =
                Model::new("events", name).with_dimension(Dimension::time(name).with_sql(name));
            assert!(!is_computed_key(&model, name).unwrap());
            let bound = key_expression(&model, name, Some("e"), DialectType::DuckDB).unwrap();
            assert!(matches!(bound, Expression::Column(column)
                if column.name.name == name && column.table.as_ref().is_some_and(|table| table.name == "e")));
        }
    }

    #[test]
    fn lower_key_binds_physical_column_and_rejects_unsupported_inputs() {
        let key = |input: &str| {
            let model = Model::new("users", "id")
                .with_dimension(Dimension::new("id").with_sql(format!("LOWER({input})")));
            key_expression(&model, "id", Some("u"), DialectType::DuckDB)
        };
        let bound = polyglot_sql::generate(&key("raw_id").unwrap(), DialectType::DuckDB).unwrap();
        assert_eq!(bound, "LOWER(u.raw_id)");
        let expression = key("'{model}:' || {model}.raw_id").unwrap();
        let bound = polyglot_sql::generate(&expression, DialectType::DuckDB).unwrap();
        assert_eq!(bound, "LOWER('{model}:' || u.raw_id)");
        for input in [
            "other.raw_id",
            "MAX(raw_id)",
            "random() || raw_id",
            "custom(raw_id)",
            "(SELECT raw_id)",
            "ROW_NUMBER() OVER ()",
            "'constant'",
        ] {
            assert!(key(input).is_err(), "{input}");
        }
    }

    #[test]
    fn imported_session_key_validates_nested_function_arguments() {
        for input in [
            "random()",
            "MAX(raw_date)",
            "other.raw_date",
            "(select raw_date)",
        ] {
            let sql = format!("CONCAT(id, PARSE_DATE('%Y%m%d', {input}))");
            let model =
                Model::new("events", "id").with_dimension(Dimension::new("id").with_sql(sql));
            assert!(key_expression(&model, "id", None, DialectType::DuckDB).is_err());
        }
    }

    #[test]
    fn imported_regexp_key_binds_only_the_physical_column() {
        let sql = r"regexp_extract(raw_id, r'^\d+')";
        let model = Model::new("events", "id").with_dimension(Dimension::new("id").with_sql(sql));
        let expression = key_expression(&model, "id", Some("e"), DialectType::DuckDB).unwrap();
        let bound = polyglot_sql::generate(&expression, DialectType::DuckDB).unwrap();
        assert!(
            bound.contains("e.raw_id") && bound.contains(r"'^\d+'"),
            "{bound}"
        );
    }

    #[test]
    fn key_inputs_preserve_quoted_cte_case() {
        for dialect in [
            DialectType::DuckDB,
            DialectType::PostgreSQL,
            DialectType::Redshift,
        ] {
            for sql in [None, Some("id"), Some("tenant * 100 + id")] {
                let mut model = Model::new("ACCOUNTS", "id");
                if let Some(sql) = sql {
                    model.dimensions.push(Dimension::new("id").with_sql(sql));
                }
                let expression =
                    key_expression(&model, "id", Some("ACCOUNTS_cte"), dialect).unwrap();
                let sql = polyglot_sql::generate(&expression, dialect).unwrap();
                assert!(sql.contains("\"ACCOUNTS_cte\".id"), "{sql}");
                if sql.contains("tenant") {
                    assert!(sql.contains("\"ACCOUNTS_cte\".tenant"), "{sql}");
                }
            }
        }
    }

    #[test]
    fn date_bucket_keys_keep_physical_input_scope() {
        let model = Model::new("monthly_sales", "month")
            .with_dimension(Dimension::new("month").with_sql("DATE_TRUNC('month', order_date)"));
        let expression = key_expression(&model, "month", Some("s"), DialectType::DuckDB).unwrap();
        let sql = polyglot_sql::generate(&expression, DialectType::DuckDB).unwrap();
        assert!(
            sql.to_ascii_uppercase()
                .contains("DATE_TRUNC('MONTH', S.ORDER_DATE)"),
            "{sql}"
        );
        assert!(is_computed_key(&model, "month").unwrap());
        for input in ["random()", "SUM(order_date)", "other.order_date"] {
            let model = Model::new("monthly_sales", "month").with_dimension(
                Dimension::new("month").with_sql(format!("DATE_TRUNC('month', {input})")),
            );
            assert!(key_expression(&model, "month", None, DialectType::DuckDB).is_err());
        }
    }

    #[test]
    fn key_classification_uses_resolved_direction_and_composite_defaults() {
        use crate::core::{Relationship, RelationshipType};
        for role in [false, true] {
            for kind in [RelationshipType::ManyToOne, RelationshipType::OneToMany] {
                let mut graph = SemanticGraph::new();
                let target = Model::new("accounts", "account_key")
                    .with_table("accounts")
                    .with_primary_key_columns(vec!["tenant".into(), "account_key".into()]);
                graph.add_model(target).unwrap();
                let mut relationship = Relationship::new(if role { "buyer" } else { "accounts" });
                relationship.target_model = role.then(|| "accounts".into());
                relationship.r#type = kind.clone();
                relationship.foreign_key_columns =
                    Some(vec!["tenant_ref".into(), "account_ref".into()]);
                let source = Model::new("events", "event_key")
                    .with_table("events")
                    .with_primary_key_columns(vec!["tenant".into(), "event_key".into()])
                    .with_relationship(relationship);
                graph.add_model(source).unwrap();
                let accounts = semantic_key_names(&graph, graph.get_model("accounts").unwrap());
                let events = semantic_key_names(&graph, graph.get_model("events").unwrap());
                assert!(!accounts.contains("id"));
                assert!(!events.contains("id"));
                if kind == RelationshipType::ManyToOne {
                    assert!(events.contains("account_ref"));
                    assert!(!accounts.contains("account_ref"));
                } else {
                    assert!(accounts.contains("account_ref"));
                    assert!(!events.contains("account_ref"));
                }
            }
        }
    }

    #[test]
    fn computed_identity_binds_every_input_without_recursing_into_its_own_name() {
        let model = Model::new("accounts", "id")
            .with_dimension(Dimension::new("id").with_sql("{model}.tenant * 100 + id"));
        let expression = key_expression(&model, "id", Some("a"), DialectType::DuckDB).unwrap();
        let sql = polyglot_sql::generate(&expression, DialectType::DuckDB).unwrap();
        assert_eq!(sql, "a.tenant * 100 + a.id");
        assert!(is_computed_key(&model, "id").unwrap());
        let expression = key_expression(&model, "id", None, DialectType::DuckDB).unwrap();
        assert_eq!(
            polyglot_sql::generate(&expression, DialectType::DuckDB).unwrap(),
            "tenant * 100 + id"
        );
    }

    #[test]
    fn identity_and_renamed_keys_are_distinguished() {
        for (sql, computed) in [
            ("id", false),
            ("\"accounts\".\"id\"", false),
            ("raw_id", true),
        ] {
            let model =
                Model::new("accounts", "id").with_dimension(Dimension::new("id").with_sql(sql));
            assert_eq!(is_computed_key(&model, "id").unwrap(), computed);
        }
    }

    #[test]
    fn time_grain_does_not_change_bound_identity() {
        let mut dimension = Dimension::time("event_time").with_sql("CAST(raw_time AS TIMESTAMP)");
        dimension.granularity = Some("day".into());
        let model = Model::new("events", "event_time").with_dimension(dimension);
        let identity =
            key_expression(&model, "event_time", Some("e"), DialectType::DuckDB).unwrap();
        let sql = polyglot_sql::generate(&identity, DialectType::DuckDB).unwrap();
        assert_eq!(sql, "CAST(e.raw_time AS TIMESTAMP)");
        assert!(is_computed_key(&model, "event_time").unwrap());
    }

    #[test]
    fn deterministic_string_keys_preserve_raw_column_scope() {
        let model = Model::new("accounts", "id").with_dimension(
            Dimension::new("id").with_sql("CAST(tenant AS VARCHAR) || ':' || CAST(id AS VARCHAR)"),
        );
        let expression = key_expression(&model, "id", Some("a"), DialectType::DuckDB).unwrap();
        let sql = polyglot_sql::generate(&expression, DialectType::DuckDB).unwrap();
        assert!(sql.contains("a.tenant"), "{sql}");
        assert!(sql.contains("a.id"), "{sql}");
        assert!(sql.contains("':'"), "{sql}");
    }
}
