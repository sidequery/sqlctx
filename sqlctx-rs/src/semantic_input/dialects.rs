//! Normalize declared SQL syntax with polyglot before semantic binding.
//!
//! The executable graph uses DuckDB AST syntax internally; source declarations
//! remain unchanged in `SemanticInput::source`. This is syntax translation, not
//! a second resolver for metric names, policies, or query populations.

use std::borrow::Cow;
use std::collections::HashMap;
use std::sync::{Arc, LazyLock, RwLock};

use polyglot_sql::expressions::Select;
use polyglot_sql::{Dialect, DialectType, Expression};
use serde_json::Value;

use crate::error::{Result, SqlctxError};

/// Share the configured transformer and tokenizer across calls,
/// never the parser state or SQL supplied by a caller.
pub(crate) fn configured(kind: DialectType) -> Arc<Dialect> {
    static DIALECTS: LazyLock<RwLock<HashMap<DialectType, Arc<Dialect>>>> =
        LazyLock::new(RwLock::default);
    if let Some(dialect) = DIALECTS.read().unwrap().get(&kind) {
        return Arc::clone(dialect);
    }
    let dialect = Arc::new(Dialect::get(kind));
    Arc::clone(DIALECTS.write().unwrap().entry(kind).or_insert(dialect))
}

pub(crate) fn parse_dialect(name: &str) -> Result<DialectType> {
    name.parse()
        .map_err(|error| SqlctxError::Validation(format!("Invalid SQL dialect '{name}': {error}")))
}

pub(crate) fn tokenize(
    sql: &str,
    dialect: DialectType,
) -> polyglot_sql::Result<Vec<polyglot_sql::tokens::Token>> {
    configured(dialect).tokenize(sql)
}

/// The pinned transpiler preserves bracket text instead of translating array
/// positions. Apply this correction only at Ossie's declared-dialect boundaries;
/// ordinary native graph compilation retains its existing behavior.
pub(crate) fn ossie_index_offsets(
    expression: Expression,
    source: DialectType,
    target: DialectType,
) -> Result<Expression> {
    use polyglot_sql::expressions::{BinaryOp, Case, Literal, UnaryFunc};
    if !matches!(
        (source, target),
        (DialectType::Snowflake, DialectType::DuckDB)
            | (DialectType::DuckDB, DialectType::Snowflake)
    ) {
        return Ok(expression);
    }
    fn number(value: i64) -> Expression {
        Expression::number(value)
    }
    fn adjust_node(node: Expression, source: DialectType) -> Expression {
        let Expression::Subscript(mut subscript) = node else {
            return node;
        };
        // String subscripts select object/map keys, not array positions.
        if matches!(
            crate::core::literal(&subscript.index),
            Some(Literal::String(_))
        ) {
            return Expression::Subscript(subscript);
        }
        let literal = match crate::core::literal(&subscript.index) {
            Some(Literal::Number(value)) => value.parse::<i64>().ok(),
            _ => None,
        };
        if let Some(index) = literal.filter(|index| *index >= 0) {
            subscript.index = number(if source == DialectType::Snowflake {
                index.saturating_add(1)
            } else {
                index - 1
            });
        } else {
            let index = subscript.index.clone();
            let (condition, yes, no) = if source == DialectType::Snowflake {
                // Negative Snowflake positions are absent; DuckDB negative
                // positions count from the end, so use its absent zero slot.
                (
                    Expression::Gte(Box::new(BinaryOp::new(index.clone(), number(0)))),
                    Expression::Add(Box::new(BinaryOp::new(index, number(1)))),
                    number(0),
                )
            } else {
                let size = Expression::ArraySize(Box::new(UnaryFunc {
                    this: subscript.this.clone(),
                    original_name: None,
                    inferred_type: None,
                }));
                (
                    Expression::Lt(Box::new(BinaryOp::new(index.clone(), number(0)))),
                    Expression::Add(Box::new(BinaryOp::new(size, index.clone()))),
                    Expression::Sub(Box::new(BinaryOp::new(index, number(1)))),
                )
            };
            subscript.index = Expression::Case(Box::new(Case {
                operand: None,
                whens: vec![(condition, yes)],
                else_: Some(no),
                comments: vec![],
                inferred_type: None,
            }));
        }
        Expression::Subscript(subscript)
    }
    polyglot_sql::traversal::transform_all(expression, &|node| Ok(adjust_node(node, source)))
        .map_err(|error| SqlctxError::SqlGeneration(error.to_string()))
}

pub(crate) fn uses_backslash_string_escape(dialect: DialectType) -> bool {
    matches!(
        dialect,
        DialectType::MySQL
            | DialectType::BigQuery
            | DialectType::Snowflake
            | DialectType::Spark
            | DialectType::Databricks
            | DialectType::Hive
            | DialectType::ClickHouse
            | DialectType::Doris
            | DialectType::StarRocks
    )
}

/// Explicit dialect-verified string literal escaping.
/// Avoids polyglot-sql bugs on Redshift (\' under standard_conforming_strings=on)
/// and Doris/StarRocks (unescaped backslash before quote).
pub(crate) fn string_literal(value: &str, dialect: DialectType) -> String {
    let mut out = String::with_capacity(value.len() + 2);
    out.push('\'');
    if matches!(
        dialect,
        DialectType::BigQuery
            | DialectType::Spark
            | DialectType::Databricks
            | DialectType::Hive
            | DialectType::ClickHouse
    ) {
        for ch in value.chars() {
            match ch {
                '\\' => out.push_str(r"\\"),
                '\'' => out.push_str(r"\'"),
                '\n' => out.push_str(r"\n"),
                '\r' => out.push_str(r"\r"),
                '\0' => out.push_str(r"\0"),
                _ => out.push(ch),
            }
        }
    } else if matches!(
        dialect,
        DialectType::Snowflake | DialectType::MySQL | DialectType::Doris | DialectType::StarRocks
    ) {
        for ch in value.chars() {
            match ch {
                '\\' => out.push_str(r"\\"),
                '\'' => out.push_str("''"),
                '\n' => out.push_str(r"\n"),
                '\r' => out.push_str(r"\r"),
                '\t' => out.push_str(r"\t"),
                '\u{0008}' => out.push_str(r"\b"),
                '\u{000c}' => out.push_str(r"\f"),
                '\0' => out.push_str(r"\0"),
                _ => out.push(ch),
            }
        }
    } else {
        // Standard SQL single-quote doubling (DuckDB, PostgreSQL, Redshift, TSQL,
        // SQLite, Trino, Presto, Athena, Oracle, Generic).
        for ch in value.chars() {
            if ch == '\'' {
                out.push_str("''");
            } else {
                out.push(ch);
            }
        }
    }
    out.push('\'');
    out
}

fn protect_placeholders(sql: &str) -> (String, Vec<(String, String)>) {
    let token = regex::Regex::new(r"\{\{[^{}]*\}\}|\$\{[^{}]*\}|\{(?:model|from|to)\}").unwrap();
    let mut prefix = "__sqlctx_dialect_token_".to_owned();
    while sql.to_ascii_lowercase().contains(&prefix) {
        prefix.push('_');
    }
    let mut replacements = Vec::new();
    let protected = token
        .replace_all(sql, |captures: &regex::Captures<'_>| {
            let name = format!("{prefix}{}__", replacements.len());
            replacements.push((name.clone(), captures[0].to_owned()));
            name
        })
        .into_owned();
    (protected, replacements)
}

fn restore_placeholders(mut sql: String, replacements: Vec<(String, String)>) -> String {
    for (name, original) in replacements {
        sql = sql.replace(&name, &original);
    }
    sql
}

fn ossie_adjust_sql(sql: &str, source: DialectType, kind: Option<Fragment>) -> Result<String> {
    if source != DialectType::Snowflake || !sql.contains('[') {
        return Ok(sql.to_owned());
    }
    let (protected, replacements) = protect_placeholders(sql);
    let expression = match kind {
        Some(kind) => {
            let wrapper = match kind {
                Fragment::Scalar => format!("SELECT {protected}"),
                Fragment::Predicate => format!("SELECT 1 WHERE {protected}"),
                Fragment::Order => format!("SELECT 1 ORDER BY {protected}"),
                Fragment::Table => format!("SELECT * FROM {protected}"),
            };
            extract_fragment(&wrapper, source, kind)?
        }
        None => parse(&protected, source)?,
    };
    let adjusted = ossie_index_offsets(expression, source, DialectType::DuckDB)?;
    let sql = Dialect::get(source)
        .generate(&adjusted)
        .map_err(|error| SqlctxError::SqlGeneration(error.to_string()))?;
    let sql = if matches!(kind, Some(Fragment::Order)) {
        sql.strip_prefix("ORDER BY ").unwrap_or(&sql).to_owned()
    } else {
        sql
    };
    Ok(restore_placeholders(sql, replacements))
}

fn ossie_adjust_definition(definition: &mut Value, source: DialectType, query: bool) -> Result<()> {
    for name in [
        "sql",
        "entity",
        "window_expression",
        "having",
        "cohort_event",
        "activity_event",
        "window_order",
    ] {
        if let Some(Value::String(sql)) = definition.get_mut(name) {
            *sql = ossie_adjust_sql(
                sql,
                source,
                if name == "sql" && query {
                    None
                } else if name == "window_order" {
                    Some(Fragment::Order)
                } else {
                    Some(Fragment::Scalar)
                },
            )?;
        }
    }
    Ok(())
}

pub(crate) fn emit(
    expression: Expression,
    source: DialectType,
    target: DialectType,
) -> Result<String> {
    if let Expression::Literal(ref literal) = expression {
        if let polyglot_sql::expressions::Literal::String(value) = literal.as_ref() {
            return Ok(string_literal(value, target));
        }
    }
    if source == target {
        return generate_preserving_null_order(&expression, target, source);
    }

    // The pinned dialect transformer has large recursive frames even for the
    // few nested SELECTs in an ordinary generated query. Run final emission on
    // the same stack budget used by the SQL parser, not the caller's test or
    // application thread. This boundary also covers Yardstick and policy SQL.
    #[cfg(not(target_arch = "wasm32"))]
    {
        std::thread::Builder::new()
            .stack_size(16 * 1024 * 1024)
            .spawn(move || emit_transformed(expression, source, target))
            .map_err(|error| SqlctxError::SqlGeneration(error.to_string()))?
            .join()
            .map_err(|_| SqlctxError::SqlGeneration("Polyglot emission thread panicked".into()))?
    }
    #[cfg(target_arch = "wasm32")]
    {
        emit_transformed(expression, source, target)
    }
}

fn emit_transformed(
    expression: Expression,
    source: DialectType,
    target: DialectType,
) -> Result<String> {
    // Generated ASTs can contain target SQL leaves. Keep them as ASTs instead
    // of reparsing target-quoted identifiers as source SQL. Authored input uses
    // the complete transpile pipeline below before reaching this boundary.
    let dialect = configured(target);
    let expression = dialect
        .transform(expression)
        .map_err(|error| SqlctxError::SqlGeneration(error.to_string()))?;
    generate_preserving_null_order(&expression, target, source)
}

/// Preserve explicit NULL placement even when the warehouse's mutable session
/// default currently matches it. Polyglot otherwise omits that clause. Render
/// only the Ordered leaf as target SQL after transformation, keeping every other
/// expression in the target dialect's normal generator.
pub(crate) fn generate_preserving_null_order(
    expression: &Expression,
    target: DialectType,
    source: DialectType,
) -> Result<String> {
    fn preserve(value: &mut Value, target: DialectType, source: DialectType) -> Result<()> {
        match value {
            Value::Object(fields) => {
                for child in fields.values_mut() {
                    preserve(child, target, source)?;
                }
                if fields.contains_key("this")
                    && fields.contains_key("desc")
                    && fields.contains_key("nulls_first")
                {
                    if let Some(nulls_first) = fields.get("nulls_first").and_then(Value::as_bool) {
                        let expression: Expression = serde_json::from_value(fields["this"].clone())
                            .map_err(|error| SqlctxError::SqlGeneration(error.to_string()))?;
                        let sql = configured(target)
                            .generate_with_source(&expression, source)
                            .map_err(|error| SqlctxError::SqlGeneration(error.to_string()))?;
                        let direction = if fields["desc"].as_bool() == Some(true) {
                            "DESC"
                        } else {
                            "ASC"
                        };
                        let nulls = if nulls_first { "FIRST" } else { "LAST" };
                        let raw = Expression::Var(Box::new(polyglot_sql::expressions::Var {
                            this: format!("{sql} {direction} NULLS {nulls}"),
                        }));
                        fields.insert(
                            "this".into(),
                            serde_json::to_value(raw)
                                .map_err(|error| SqlctxError::SqlGeneration(error.to_string()))?,
                        );
                        fields.insert("desc".into(), Value::Bool(false));
                        fields.insert("explicit_asc".into(), Value::Bool(false));
                        fields.insert("nulls_first".into(), Value::Null);
                    }
                }
            }
            Value::Array(values) => {
                for child in values {
                    preserve(child, target, source)?;
                }
            }
            _ => {}
        }
        Ok(())
    }
    // These targets have mutable NULL defaults. Other target generators retain
    // their existing support/emulation rules.
    if !matches!(target, DialectType::DuckDB | DialectType::Snowflake) {
        return configured(target)
            .generate_with_source(expression, source)
            .map_err(|error| SqlctxError::SqlGeneration(error.to_string()));
    }
    let mut value = serde_json::to_value(expression)
        .map_err(|error| SqlctxError::SqlGeneration(error.to_string()))?;
    preserve(&mut value, target, source)?;
    let expression = serde_json::from_value(value)
        .map_err(|error| SqlctxError::SqlGeneration(error.to_string()))?;
    configured(target)
        .generate_with_source(&expression, source)
        .map_err(|error| SqlctxError::SqlGeneration(error.to_string()))
}

pub(super) fn sorts_nulls_low(dialect: DialectType) -> bool {
    matches!(
        dialect,
        DialectType::BigQuery | DialectType::MySQL | DialectType::TSQL
    )
}

fn collect_source_null_order_defaults(value: &Value, defaults: &mut Vec<bool>) {
    match value {
        Value::Object(fields) => {
            if fields.contains_key("this")
                && fields.contains_key("desc")
                && fields.contains_key("nulls_first")
            {
                let desc = fields["desc"].as_bool().unwrap_or(false);
                let nulls_first = fields["nulls_first"].as_bool().unwrap_or(!desc);
                defaults.push(nulls_first);
            }
            for child in fields.values() {
                collect_source_null_order_defaults(child, defaults);
            }
        }
        Value::Array(values) => {
            for child in values {
                collect_source_null_order_defaults(child, defaults);
            }
        }
        _ => {}
    }
}

fn apply_source_null_order_defaults(value: &mut Value, defaults: &mut std::slice::Iter<'_, bool>) {
    match value {
        Value::Object(fields) => {
            if fields.contains_key("this")
                && fields.contains_key("desc")
                && fields.contains_key("nulls_first")
            {
                if let Some(&nulls_first) = defaults.next() {
                    fields.insert("nulls_first".into(), Value::Bool(nulls_first));
                } else if fields["nulls_first"].is_null() {
                    let desc = fields["desc"].as_bool().unwrap_or(false);
                    fields.insert("nulls_first".into(), Value::Bool(!desc));
                }
            }
            for child in fields.values_mut() {
                apply_source_null_order_defaults(child, defaults);
            }
        }
        Value::Array(values) => {
            for child in values {
                apply_source_null_order_defaults(child, defaults);
            }
        }
        _ => {}
    }
}

fn transpile(sql: &str, source: DialectType, target: DialectType) -> Result<String> {
    let sql = super::literals::source_sql(sql, source)?;
    #[cfg(target_arch = "wasm32")]
    crate::wasm_sql_guard::check(&sql, source)?;
    let mut statements = Dialect::get(source)
        .transpile(&sql, target)
        .map_err(|error| SqlctxError::SqlGeneration(error.to_string()))?;
    if statements.len() != 1 {
        return Err(SqlctxError::SqlParse("Expected one SQL statement".into()));
    }
    let mut transpiled = statements.remove(0);
    // BigQuery, MySQL, and T-SQL sort NULLs smallest (ASC -> NULLS FIRST,
    // DESC -> NULLS LAST), opposite to DuckDB/PostgreSQL/Snowflake. Preserve
    // those defaults after Dialect::transpile so all dialect-specific
    // normalizations (such as BigQuery DATE_DIFF) remain intact.
    if target == DialectType::DuckDB
        && sorts_nulls_low(source)
        && sql.to_ascii_uppercase().contains("ORDER")
    {
        if let Ok(source_ast) = parse(&sql, source) {
            let source_json = serde_json::to_value(&source_ast)
                .map_err(|error| SqlctxError::SqlGeneration(error.to_string()))?;
            let mut defaults = Vec::new();
            collect_source_null_order_defaults(&source_json, &mut defaults);
            if !defaults.is_empty() {
                if let Ok(duck_ast) = parse(&transpiled, DialectType::DuckDB) {
                    let mut duck_json = serde_json::to_value(&duck_ast)
                        .map_err(|error| SqlctxError::SqlGeneration(error.to_string()))?;
                    apply_source_null_order_defaults(&mut duck_json, &mut defaults.iter());
                    if let Ok(updated) = serde_json::from_value::<Expression>(duck_json) {
                        transpiled =
                            generate_preserving_null_order(&updated, DialectType::DuckDB, source)?;
                    }
                }
            }
        }
    }
    super::dates::normalize_transpiled(&transpiled, source, target)
}

pub(crate) fn parse(sql: &str, source: DialectType) -> Result<Expression> {
    let sql = super::literals::source_sql(sql, source)?;
    let mut statements = parse_many(&sql, source)?;
    if statements.len() != 1 {
        return Err(SqlctxError::SqlParse("Expected one SQL statement".into()));
    }
    Ok(statements.remove(0))
}

/// QUANTILE_CONT/DISC and DuckDB's ordered LISTAGG need the generic aggregate
/// grammar in the pinned parser. Yardstick imports STRING_AGG as LISTAGG.
/// Parse their argument lists with its generic aggregate grammar, then restore
/// the actual name in the AST. ORDER BY, DISTINCT, FILTER and window clauses
/// must survive; deleting the aggregate ordering changes percentile semantics.
pub(crate) fn parse_many(sql: &str, dialect: DialectType) -> Result<Vec<Expression>> {
    use polyglot_sql::expressions::AggregateFunction;
    use polyglot_sql::tokens::TokenType;

    #[cfg(target_arch = "wasm32")]
    crate::wasm_sql_guard::check(sql, dialect)?;
    let mut replacements: HashMap<String, AggregateFunction> = HashMap::new();
    let mut prepared = Cow::Borrowed(sql);
    let upper = sql.to_ascii_uppercase();
    let ordered_listagg =
        dialect == DialectType::DuckDB && upper.contains("LISTAGG") && upper.contains("ORDER");
    if upper.contains("QUANTILE_") || ordered_listagg {
        let stream = Dialect::get(dialect)
            .tokenize(sql)
            .map_err(|error| SqlctxError::SqlParse(error.to_string()))?;
        let offsets = sql
            .char_indices()
            .map(|(index, _)| index)
            .chain([sql.len()])
            .collect::<Vec<_>>();
        let mut prefix = "__sqlctx_aggregate_".to_owned();
        while sql.to_ascii_lowercase().contains(&prefix) {
            prefix.push('_');
        }
        let mut rewritten = String::with_capacity(sql.len());
        let mut cursor = 0;
        let mut index = 0;
        while index + 1 < stream.len() {
            let token = &stream[index];
            let aggregate_name = token.text.to_ascii_uppercase();
            if token.token_type == TokenType::Identifier
                || !(matches!(aggregate_name.as_str(), "QUANTILE_CONT" | "QUANTILE_DISC")
                    || (ordered_listagg && aggregate_name == "LISTAGG"))
                || stream[index + 1].token_type != TokenType::LParen
                || index > 0 && stream[index - 1].token_type == TokenType::Dot
            {
                index += 1;
                continue;
            }
            let open = index + 1;
            let mut end = open + 1;
            let mut depth = 1;
            while end < stream.len() {
                match stream[end].token_type {
                    TokenType::LParen => depth += 1,
                    TokenType::RParen => depth -= 1,
                    _ => {}
                }
                if depth == 0 {
                    break;
                }
                end += 1;
            }
            if end == stream.len() {
                return Err(SqlctxError::SqlParse(format!(
                    "Unclosed {aggregate_name} aggregate"
                )));
            }
            let body = &sql[offsets[stream[open].span.end]..offsets[stream[end].span.start]];
            // RESERVOIR_SAMPLE uses the generic aggregate grammar without a
            // specialized argument parser in the pinned registry. Only
            // this root node is renamed; nested calls keep their own identity.
            let mut parsed = parse_many(&format!("SELECT RESERVOIR_SAMPLE({body})"), dialect)?;
            let Expression::Select(select) = parsed.remove(0) else {
                unreachable!()
            };
            let Expression::AggregateFunction(mut aggregate) = select.expressions[0].clone() else {
                return Err(SqlctxError::SqlParse(format!(
                    "Expected {aggregate_name} aggregate arguments"
                )));
            };
            aggregate.name = aggregate_name;
            let placeholder = format!("{prefix}{}", replacements.len());
            replacements.insert(placeholder.clone(), *aggregate);
            rewritten.push_str(&sql[cursor..offsets[token.span.start]]);
            rewritten.push_str(&format!("{placeholder}()"));
            cursor = offsets[stream[end].span.end];
            index = end + 1;
        }
        rewritten.push_str(&sql[cursor..]);
        prepared = Cow::Owned(rewritten);
    }
    #[cfg(not(target_arch = "wasm32"))]
    let parsed = configured(dialect).parse(&prepared);
    // Polyglot counts even iterative NOT prefixes against parser depth.
    // Allow our guarded expression budget plus the statement and primary.
    #[cfg(target_arch = "wasm32")]
    let parsed = configured(dialect).parse_with_options(
        &prepared,
        &polyglot_sql::ParseOptions {
            complexity_guard: Some(polyglot_sql::ComplexityGuardOptions {
                max_parser_depth: Some(crate::wasm_sql_guard::MAX_COMBINED_DEPTH + 2),
                ..Default::default()
            }),
        },
    );
    let statements = parsed.map_err(|error| SqlctxError::SqlParse(error.to_string()))?;
    let complete_conditionals = dialect == DialectType::DuckDB && upper.contains("IF");
    if replacements.is_empty() && !complete_conditionals {
        return Ok(statements);
    }
    let restore = |mut node: Expression| {
        let name = match &mut node {
            Expression::IfFunc(function) if complete_conditionals => {
                // DuckDB requires an explicit false branch.
                function.false_value.get_or_insert_with(Expression::null);
                return Ok(node);
            }
            Expression::Function(function) => &function.name,
            Expression::AggregateFunction(function) => &function.name,
            _ => return Ok(node),
        };
        let Some(saved) = replacements.get(&name.to_ascii_lowercase()) else {
            return Ok(node);
        };
        let mut aggregate = saved.clone();
        if let Expression::AggregateFunction(wrapper) = node {
            aggregate.filter = wrapper.filter;
            aggregate.ignore_nulls = wrapper.ignore_nulls.or(aggregate.ignore_nulls);
        }
        Ok(Expression::AggregateFunction(Box::new(aggregate)))
    };
    statements
        .into_iter()
        .map(|statement| {
            polyglot_sql::traversal::transform_all(statement, &restore)
                .map_err(|error| SqlctxError::SqlParse(error.to_string()))
        })
        .collect()
}

pub(crate) fn query(sql: &str, source: DialectType) -> Result<String> {
    if source == DialectType::DuckDB {
        return Ok(sql.to_owned());
    }
    parse(sql, source)?;
    transpile(sql, source, DialectType::DuckDB)
}

/// The native rewriter accepts ordinary statement batches without request
/// policies. Fragment/model validation continues to require exactly one query.
pub(crate) fn query_batch(sql: &str, source: DialectType) -> Result<String> {
    if source == DialectType::DuckDB {
        return Ok(sql.to_owned());
    }
    let sql = super::literals::source_sql(sql, source)?;
    #[cfg(target_arch = "wasm32")]
    crate::wasm_sql_guard::check(&sql, source)?;
    Dialect::get(source)
        .transpile(&sql, DialectType::DuckDB)
        .map_err(|error| SqlctxError::SqlGeneration(error.to_string()))?
        .iter()
        .map(|statement| super::dates::normalize_transpiled(statement, source, DialectType::DuckDB))
        .collect::<Result<Vec<_>>>()
        .map(|statements| statements.join(";\n"))
}

#[derive(Clone, Copy)]
pub(crate) enum Fragment {
    Scalar,
    Predicate,
    Order,
    Table,
}

/// Wrappers let the SQL parser validate the complete fragment. A trailing
/// clause cannot disappear while extracting just its first expression.
pub(crate) fn fragment(sql: &str, source: DialectType, kind: Fragment) -> Result<String> {
    if source == DialectType::DuckDB || sql.trim().is_empty() {
        return Ok(sql.to_owned());
    }
    let wrapper = match kind {
        Fragment::Scalar => format!("SELECT {sql}"),
        // In T-SQL, SELECT [status] = 'paid' assigns an output alias. Keep
        // predicates in their clause so equality never becomes an alias.
        Fragment::Predicate => format!("SELECT 1 WHERE {sql}"),
        Fragment::Order => format!("SELECT 1 ORDER BY {sql}"),
        Fragment::Table => format!("SELECT * FROM {sql}"),
    };
    extract_fragment(&wrapper, source, kind)?;
    let normalized = query(&wrapper, source)?;
    let result = extract_fragment(&normalized, DialectType::DuckDB, kind)?;
    let sql = if matches!(kind, Fragment::Order) {
        generate_preserving_null_order(&result, DialectType::DuckDB, source)?
    } else {
        polyglot_sql::generate(&result, DialectType::DuckDB)
            .map_err(|error| SqlctxError::SqlGeneration(error.to_string()))?
    };
    Ok(match kind {
        Fragment::Order => sql.strip_prefix("ORDER BY ").unwrap_or(&sql).to_owned(),
        _ => sql,
    })
}

pub(crate) fn extract_fragment(
    wrapper: &str,
    source: DialectType,
    kind: Fragment,
) -> Result<Expression> {
    let Expression::Select(mut select) = parse(wrapper, source)? else {
        return Err(SqlctxError::SqlParse("Expected a SQL fragment".into()));
    };
    let expressions = std::mem::take(&mut select.expressions);
    let result = match kind {
        Fragment::Scalar if expressions.len() == 1 => expressions.into_iter().next().unwrap(),
        Fragment::Predicate => {
            select
                .where_clause
                .take()
                .ok_or_else(|| SqlctxError::SqlParse("Expected one predicate".into()))?
                .this
        }
        Fragment::Order => {
            Expression::OrderBy(Box::new(select.order_by.take().ok_or_else(|| {
                SqlctxError::SqlParse("Expected an ordering expression".into())
            })?))
        }
        Fragment::Table => {
            let mut from = select
                .from
                .take()
                .ok_or_else(|| SqlctxError::SqlParse("Expected a table expression".into()))?;
            if from.expressions.len() != 1 {
                return Err(SqlctxError::SqlParse(
                    "Expected one table expression".into(),
                ));
            }
            from.expressions.remove(0)
        }
        _ => {
            return Err(SqlctxError::SqlParse(
                "Expected one scalar expression".into(),
            ))
        }
    };
    select.leading_comments.clear();
    select.post_select_comments.clear();
    if *select != Select::new() {
        return Err(SqlctxError::SqlParse(
            "SQL fragment contains extra clauses".into(),
        ));
    }
    Ok(result)
}

fn field(definition: &mut Value, name: &str, dialect: DialectType, kind: Fragment) -> Result<()> {
    if let Some(Value::String(sql)) = definition.get_mut(name) {
        *sql = template_sql(sql, dialect, Some(kind))?;
    }
    Ok(())
}

fn fields(definition: &mut Value, name: &str, dialect: DialectType) -> Result<()> {
    if let Some(Value::Array(values)) = definition.get_mut(name) {
        for value in values {
            if let Value::String(sql) = value {
                *sql = template_sql(sql, dialect, Some(Fragment::Predicate))?;
            }
        }
    }
    Ok(())
}

/// Protect interpolation tokens while the library translates surrounding SQL.
/// Runtime interpolation still owns values and escaping. A collision-free name
/// prevents ordinary source identifiers or literals from being substituted.
pub(crate) fn template_sql(
    sql: &str,
    dialect: DialectType,
    kind: Option<Fragment>,
) -> Result<String> {
    if dialect == DialectType::DuckDB {
        return Ok(sql.to_owned());
    }
    let (protected, replacements) = protect_placeholders(sql);
    let result = match kind {
        Some(kind) => fragment(&protected, dialect, kind)?,
        None => query(&protected, dialect)?,
    };
    Ok(restore_placeholders(result, replacements))
}

fn definition_dialect(definition: &mut Value, fallback: DialectType) -> Result<DialectType> {
    let Some(metadata) = definition
        .get_mut("metadata")
        .and_then(Value::as_object_mut)
    else {
        return Ok(fallback);
    };
    let field = if metadata.contains_key("ossie_target_dialect") {
        "ossie_target_dialect"
    } else {
        "ossie_expression_dialect"
    };
    let Some(value) = metadata.get_mut(field) else {
        return Ok(fallback);
    };
    let name = value
        .as_str()
        .ok_or_else(|| SqlctxError::Validation("Expression dialect must be a string".into()))?;
    let dialect = parse_dialect(name)?;
    *value = Value::String("duckdb".into());
    Ok(dialect)
}

fn metric(
    definition: &mut Value,
    source: DialectType,
    ossie_latest: bool,
    query_scoped: bool,
) -> Result<()> {
    let source = definition_dialect(definition, source)?;
    if ossie_latest {
        ossie_adjust_definition(definition, source, false)?;
    }
    let complete = super::filtered_complete(definition);
    // The TSQL parser lowers COUNT_BIG to COUNT and drops DISTINCT.
    // Normalize its arguments as COUNT, then restore the authored width.
    let mut count_big = false;
    if complete && source == DialectType::TSQL {
        if let Some((name, args)) = definition["sql"]
            .as_str()
            .and_then(|sql| sql.split_once('('))
        {
            if name.trim().eq_ignore_ascii_case("count_big") {
                definition["sql"] = Value::String(format!("COUNT({args}"));
                count_big = true;
            }
        }
    }
    let result = field(definition, "sql", source, Fragment::Scalar)
        .and_then(|()| fields(definition, "filters", source));
    match result {
        Err(SqlctxError::SqlParse(_)) if query_scoped && complete => {
            // Retain the binding, but do not execute a partially translated definition.
            definition["sql"] = Value::Null;
        }
        Err(error) => return Err(error),
        Ok(()) if count_big => {
            if let Some(Value::String(sql)) = definition.get_mut("sql") {
                if let Some((name, args)) = sql.split_once('(') {
                    if name.trim().eq_ignore_ascii_case("count") {
                        *sql = format!("COUNT_BIG({args}");
                    }
                }
            }
        }
        Ok(()) => {}
    }
    for name in ["entity", "window_expression"] {
        field(definition, name, source, Fragment::Scalar)?;
    }
    for name in ["having", "cohort_event", "activity_event"] {
        field(definition, name, source, Fragment::Predicate)?;
    }
    for name in ["base_event", "conversion_event"] {
        // Bare names are event values, not expressions. Predicate-shaped
        // events are SQL and need the same translation as funnel steps.
        if definition
            .get(name)
            .and_then(Value::as_str)
            .is_some_and(|sql| sql.contains(['=', '<', '>', '(', ')']))
        {
            field(definition, name, source, Fragment::Predicate)?;
        }
    }
    field(definition, "window_order", source, Fragment::Order)?;
    fields(definition, "steps", source)?;
    if let Some(Value::Array(inner)) = definition.get_mut("inner_metrics") {
        for item in inner {
            field(item, "sql", source, Fragment::Scalar)?;
        }
    }
    Ok(())
}

pub(super) type SegmentDialects = HashMap<(String, String), DialectType>;

fn is_bare_sql_identifier(token: &str) -> bool {
    let mut chars = token.chars();
    let Some(first) = chars.next() else {
        return false;
    };
    (first.is_ascii_alphabetic() || first == '_')
        && chars.all(|c| c.is_ascii_alphanumeric() || c == '_')
}

fn quote_dotted_table_parts(table: &str) -> String {
    table
        .split('.')
        .map(|part| {
            if part.contains(['-', ' ']) {
                format!("\"{part}\"")
            } else {
                part.to_owned()
            }
        })
        .collect::<Vec<_>>()
        .join(".")
}

/// Importers can supply bare physical names rather than SQL fragments. Quote
/// those names before either dependency binding or SQL generation sees them.
/// Preserve explicit quoting, table functions and authored aliases.
pub(crate) fn duckdb_table(table: &str) -> String {
    if table.contains('/')
        && !table.contains([':', '(', ')', '"', '`'])
        && !table.starts_with('\'')
        && table.rsplit_once('.').is_some_and(|(_, ext)| {
            matches!(
                ext.to_ascii_lowercase().as_str(),
                "parquet" | "csv" | "json" | "jsonl" | "ndjson"
            )
        })
    {
        format!("'{}'", table.replace('\'', "''"))
    } else if table.contains(['-', ' '])
        && table
            .chars()
            .all(|c| c.is_alphanumeric() || matches!(c, '_' | '.' | '-' | ' '))
    {
        let words: Vec<&str> = table.split_whitespace().collect();
        // Preserve explicit `table AS alias` while still quoting hyphenated parts.
        if words.len() == 3
            && words[1].eq_ignore_ascii_case("as")
            && is_bare_sql_identifier(words[2])
        {
            return format!("{} AS {}", quote_dotted_table_parts(words[0]), words[2]);
        }
        // A bare physical name can include spaces. Only an explicit AS
        // distinguishes a table alias from the last word of its name.
        quote_dotted_table_parts(table)
    } else {
        table.to_owned()
    }
}

pub(super) fn normalize(
    envelope: &mut super::Envelope,
    source: DialectType,
    query_scoped: bool,
) -> Result<SegmentDialects> {
    let mut deferred_segments = HashMap::new();
    let latest_models: std::collections::HashSet<String> = envelope
        .models
        .iter()
        .filter(|model| {
            crate::adapters::ossie::supports_dataset_metrics(
                model
                    .pointer("/metadata/ossie_schema_revision")
                    .and_then(Value::as_str),
            )
        })
        .filter_map(|model| model.get("name").and_then(Value::as_str).map(str::to_owned))
        .collect();
    let exclusively_latest =
        !envelope.models.is_empty() && latest_models.len() == envelope.models.len();
    for model in &mut envelope.models {
        let source = definition_dialect(model, source)?;
        let model_name = model
            .get("name")
            .and_then(Value::as_str)
            .unwrap_or_default()
            .to_owned();
        let latest = latest_models.contains(&model_name);
        // Physical source SQL can be authored in a different dialect from the
        // selected/lowered field and metric expressions. Canonicalize each
        // against its own declaration, then mark both as executable DuckDB SQL.
        let physical_source = if latest {
            model
                .pointer("/metadata/ossie_source_dialect")
                .and_then(Value::as_str)
                .map(parse_dialect)
                .transpose()?
                .unwrap_or(source)
        } else {
            source
        };
        if let Some(Value::String(sql)) = model.get_mut("sql") {
            if latest {
                *sql = ossie_adjust_sql(sql, physical_source, None)?;
            }
            *sql = template_sql(sql, physical_source, None)?;
        }
        field(model, "table", physical_source, Fragment::Table)?;
        if latest {
            if let Some(marker) = model.pointer_mut("/metadata/ossie_source_dialect") {
                *marker = Value::String("duckdb".into());
            }
        }
        for collection in ["dimensions", "relationships", "segments"] {
            if let Some(Value::Array(values)) = model.get_mut(collection) {
                for value in values {
                    let dialect = definition_dialect(value, source)?;
                    if latest {
                        ossie_adjust_definition(value, dialect, false)?;
                    }
                    if collection == "segments"
                        && value
                            .get("sql")
                            .and_then(Value::as_str)
                            .is_some_and(crate::runtime::is_sql_template)
                    {
                        // Selected segments are rendered with request parameters
                        // before syntax normalization. Unselected templates stay
                        // inert, including Jinja control blocks and unused names.
                        let name = value
                            .get("name")
                            .and_then(Value::as_str)
                            .unwrap_or_default();
                        deferred_segments.insert((model_name.clone(), name.to_owned()), dialect);
                        continue;
                    }
                    let kind = if collection == "dimensions" {
                        Fragment::Scalar
                    } else {
                        Fragment::Predicate
                    };
                    field(value, "sql", dialect, kind)?;
                }
            }
        }
        if let Some(Value::Array(metrics)) = model.get_mut("metrics") {
            for value in metrics {
                metric(value, source, latest, query_scoped)?;
            }
        }
        if let Some(Value::Array(preaggregations)) = model.get_mut("pre_aggregations") {
            for preaggregation in preaggregations {
                if let Some(Value::String(sql)) = preaggregation.get_mut("sql") {
                    *sql = template_sql(sql, source, None)?;
                }
            }
        }
    }
    for value in &mut envelope.metrics {
        let latest = exclusively_latest
            || value
                .get("name")
                .and_then(Value::as_str)
                .and_then(|name| envelope.metric_owners.get(name))
                .is_some_and(|owner| latest_models.contains(owner));
        metric(value, source, latest, query_scoped)?;
    }
    Ok(deferred_segments)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn tsql_filtered_big_count_keeps_distinct_through_normalization() {
        let mut definition = serde_json::json!({
            "name": "paid", "sql": "COUNT_BIG(DISTINCT [amount])",
            "sql_is_complete": true, "filters": ["[status] = 'paid'"]
        });
        metric(&mut definition, DialectType::TSQL, false, true).unwrap();
        let sql = definition["sql"].as_str().unwrap();
        assert!(sql.starts_with("COUNT_BIG(DISTINCT "), "{sql}");
        assert!(sql.contains("amount"), "{sql}");
    }

    #[test]
    fn authored_full_join_conditions_are_emitted_as_written() {
        // Lowering an authored NULL-safe comparison would change its meaning:
        // an array-valued operand compares NULL and the empty array as equal
        // once wrapped. Only generated combine keys are lowered, at generation.
        let source = "SELECT * FROM a FULL OUTER JOIN b \
                      ON a.id = b.id AND a.tags IS NOT DISTINCT FROM b.tags";
        for target in [
            DialectType::PostgreSQL,
            DialectType::DuckDB,
            DialectType::Snowflake,
        ] {
            let expression = parse(source, DialectType::DuckDB).unwrap();
            let sql = emit(expression, DialectType::DuckDB, target).unwrap();
            assert!(
                sql.contains("ON a.id = b.id AND a.tags IS NOT DISTINCT FROM b.tags"),
                "{target:?}: {sql}"
            );
        }
    }

    #[test]
    fn source_transpilation_keeps_seed_alias_and_empty_predicate() {
        let source = "SELECT amount FROM (SELECT 1 AS amount) seed WHERE FALSE";
        for dialect in [
            DialectType::DuckDB,
            DialectType::PostgreSQL,
            DialectType::Snowflake,
            DialectType::ClickHouse,
            DialectType::BigQuery,
        ] {
            for sql in [
                query(source, dialect).unwrap(),
                query_batch(source, dialect).unwrap(),
            ] {
                let Expression::Select(select) = parse(&sql, DialectType::DuckDB).unwrap() else {
                    panic!("expected SELECT");
                };
                assert!(select.where_clause.is_some(), "{dialect:?}: {sql}");
                assert!(sql.contains("FALSE"), "{dialect:?}: {sql}");
            }
        }
    }

    #[test]
    fn derived_seed_aliases_do_not_rewrite_sampling_or_quoted_text() {
        for sql in [
            "SELECT amount FROM (SELECT 1 AS amount) seed WHERE FALSE",
            "SELECT seed.amount FROM (SELECT 1 AS amount) /* é seed */ seed",
            "WITH x AS (SELECT 1 AS amount) SELECT amount FROM (SELECT * FROM x) seed",
            "SELECT seed.amount FROM (VALUES (1)) seed(amount)",
        ] {
            let Expression::Select(select) = parse(sql, DialectType::DuckDB).unwrap() else {
                panic!("expected SELECT");
            };
            let from = select.from.as_ref().unwrap();
            let (alias, columns) = match &from.expressions[0] {
                Expression::Subquery(query) => (&query.alias, &query.column_aliases),
                Expression::Values(values) => (&values.alias, &values.column_aliases),
                other => panic!("expected derived table, got {other:?}"),
            };
            assert_eq!(alias.as_ref().unwrap().name, "seed", "{sql}");
            if sql.ends_with("seed(amount)") {
                assert_eq!(columns[0].name, "amount");
            }
        }
        let quoted = r#"SELECT 'seed' FROM (SELECT 1) AS "seed""#;
        let parsed = parse(quoted, DialectType::DuckDB).unwrap();
        let generated = configured(DialectType::DuckDB).generate(&parsed).unwrap();
        assert!(generated.contains("'seed'"), "{generated}");
        assert!(generated.contains("\"seed\""), "{generated}");
        for sql in [
            "SELECT * FROM t USING SAMPLE 10 PERCENT (bernoulli, 42)",
            "SELECT * FROM t TABLESAMPLE BERNOULLI (10) SEED (42)",
        ] {
            let Expression::Select(select) = parse(sql, DialectType::DuckDB).unwrap() else {
                panic!("expected SELECT");
            };
            let Expression::Table(table) = &select.from.as_ref().unwrap().expressions[0] else {
                panic!("expected table");
            };
            let sample = select
                .sample
                .as_ref()
                .or(table.table_sample.as_deref())
                .unwrap();
            assert_eq!(sample.seed, Some(Expression::number(42)), "{sql}");
        }
    }

    #[test]
    fn ossie_physical_and_expression_dialects_normalize_independently_once() {
        for (physical, expression, query, field_sql) in [
            (
                "snowflake",
                "duckdb",
                "SELECT ARRAY_CONSTRUCT(10, 20)[0] AS first, ARRAY_CONSTRUCT(30, 40) AS xs",
                "xs[1]",
            ),
            (
                "duckdb",
                "snowflake",
                "SELECT [10, 20][1] AS first, [30, 40] AS xs",
                "xs[0]",
            ),
            (
                "snowflake",
                "snowflake",
                "SELECT ARRAY_CONSTRUCT(10, 20)[0] AS first, ARRAY_CONSTRUCT(30, 40) AS xs",
                "xs[0]",
            ),
        ] {
            let mut envelope: crate::semantic_input::Envelope = serde_json::from_value(serde_json::json!({
                "version": 1, "input_dialect": "duckdb", "models": [{
                    "name": "items", "sql": query,
                    "metadata": {"ossie_schema_revision": crate::adapters::ossie::LATEST_SCHEMA_REVISION,
                        "ossie_source_dialect": physical, "ossie_target_dialect": expression},
                    "dimensions": [{"name": "value", "sql": field_sql}],
                    "metrics": [{"name": "total", "sql": format!("SUM({field_sql})")}]
                }]
            })).unwrap();
            normalize(&mut envelope, DialectType::DuckDB, false).unwrap();
            let canonical = envelope.models.clone();
            let model = &canonical[0];
            assert_eq!(model["metadata"]["ossie_source_dialect"], "duckdb");
            assert_eq!(model["metadata"]["ossie_target_dialect"], "duckdb");
            let source_sql = model["sql"].as_str().unwrap();
            assert!(source_sql.contains("[1]"), "{source_sql}");
            assert!(!source_sql.contains("[2]"), "{source_sql}");
            assert_eq!(model["dimensions"][0]["sql"], "xs[1]");
            assert_eq!(model["metrics"][0]["sql"], "SUM(xs[1])");
            normalize(&mut envelope, DialectType::DuckDB, false).unwrap();
            assert_eq!(
                envelope.models, canonical,
                "canonicalization must be idempotent"
            );
        }
    }

    #[test]
    fn ossie_array_offsets_reach_typed_functions_and_keep_object_keys() {
        let expression = parse(
            "SELECT SUM(ABS(xs[0])), object['key'], xs[position], xs[-2] FROM source",
            DialectType::Snowflake,
        )
        .unwrap();
        let adjusted =
            ossie_index_offsets(expression, DialectType::Snowflake, DialectType::DuckDB).unwrap();
        let sql = Dialect::get(DialectType::DuckDB)
            .generate(&adjusted)
            .unwrap();
        assert!(sql.contains("SUM(ABS(xs[1]))"), "{sql}");
        assert!(sql.contains("object['key']"), "{sql}");
        assert!(sql.contains("position >= 0"), "{sql}");
        assert!(sql.contains("ELSE 0 END"), "{sql}");
        // Native, unmarked declarations continue through the original path.
        assert_eq!(
            fragment("xs[0]", DialectType::Snowflake, Fragment::Scalar).unwrap(),
            "xs[0]"
        );
    }

    #[test]
    fn ordered_quantiles_preserve_arguments_order_filter_and_window() {
        for name in ["quantile_cont", "quantile_disc"] {
            let sql = format!("SELECT {name}(DISTINCT value, 0.25 ORDER BY sort_key DESC NULLS FIRST) FILTER (WHERE included) OVER (PARTITION BY category), 'é QUANTILE_CONT(x ORDER BY y)' AS label");
            let parsed = parse(&sql, DialectType::DuckDB).unwrap();
            let generated = polyglot_sql::generate(&parsed, DialectType::DuckDB).unwrap();
            assert!(
                generated.contains(&format!(
                    "{}(DISTINCT value, 0.25 ORDER BY sort_key DESC NULLS FIRST)",
                    name.to_ascii_uppercase()
                )),
                "{generated}"
            );
            assert!(
                generated.contains("FILTER(WHERE included)")
                    || generated.contains("FILTER (WHERE included)"),
                "{generated}"
            );
            assert!(generated.contains("PARTITION BY category"), "{generated}");
            assert!(
                generated.contains("'é QUANTILE_CONT(x ORDER BY y)'"),
                "{generated}"
            );
            let reparsed = parse(&generated, DialectType::DuckDB).unwrap();
            assert_eq!(
                polyglot_sql::generate(&reparsed, DialectType::DuckDB).unwrap(),
                generated
            );
        }
    }

    #[test]
    fn omitted_conditional_false_branches_are_explicit_nulls_for_duckdb() {
        for (input, expected) in [
            ("IF(flag, 1)", "IF(flag, 1, NULL)"),
            ("COUNT(IF(flag, 1))", "COUNT(IF(flag, 1, NULL))"),
            (
                "IF(flag, IF(other, 1), 0)",
                "IF(flag, IF(other, 1, NULL), 0)",
            ),
            ("IF(flag, 1, 0)", "IF(flag, 1, 0)"),
        ] {
            let parsed = parse(&format!("SELECT {input}"), DialectType::DuckDB).unwrap();
            let generated = polyglot_sql::generate(&parsed, DialectType::DuckDB).unwrap();
            assert_eq!(generated, format!("SELECT {expected}"));
        }
        let sql = "SELECT 'IF(flag, 1)' AS label";
        let parsed = parse(sql, DialectType::DuckDB).unwrap();
        assert_eq!(
            polyglot_sql::generate(&parsed, DialectType::DuckDB).unwrap(),
            sql
        );
    }

    #[test]
    fn nested_quantiles_keep_each_function_identity() {
        let parsed = parse("SELECT quantile_cont((SELECT quantile_disc(value, 0.5 ORDER BY value) FROM raw), 0.25 ORDER BY rank)", DialectType::DuckDB).unwrap();
        let generated = polyglot_sql::generate(&parsed, DialectType::DuckDB).unwrap();
        assert!(generated.contains("QUANTILE_CONT("), "{generated}");
        assert!(
            generated.contains("QUANTILE_DISC(value, 0.5 ORDER BY value)"),
            "{generated}"
        );
        assert!(!generated.contains("RESERVOIR_SAMPLE"), "{generated}");
        assert!(!generated.contains("__sqlctx_quantile_"), "{generated}");
    }

    #[test]
    fn nested_query_emission_uses_production_stack_on_standard_test_thread() {
        // Construct the AST directly to isolate final emission from parsing.
        let mut expression = Expression::Select(Box::new(
            Select::new().column(Expression::number(7).alias("value")),
        ));
        for index in 0..5 {
            let source = Expression::Paren(Box::new(polyglot_sql::expressions::Paren {
                this: expression,
                trailing_comments: Vec::new(),
            }))
            .alias(format!("q{index}"));
            expression = Expression::Select(Box::new(
                Select::new()
                    .column(Expression::column("value"))
                    .from(source),
            ));
        }
        for target in [DialectType::Generic, DialectType::PostgreSQL] {
            let sql = emit(expression.clone(), DialectType::DuckDB, target).unwrap();
            assert_eq!(sql.matches("SELECT").count(), 6, "{sql}");
            assert!(sql.contains("7 AS value"), "{sql}");
        }
    }

    #[test]
    fn library_normalizes_source_functions_and_identifiers() {
        for (dialect, sql) in [
            (DialectType::BigQuery, "IFNULL(`amount`, 0)"),
            (DialectType::MySQL, "IFNULL(`amount`, 0)"),
            (DialectType::TSQL, "ISNULL([amount], 0)"),
        ] {
            let result = fragment(sql, dialect, Fragment::Scalar).unwrap();
            assert!(result.to_uppercase().contains("COALESCE"), "{result}");
            let expression = crate::core::parse_semantic_expression(&result).unwrap();
            assert!(matches!(expression, Expression::Coalesce(_)), "{result}");
        }
    }

    #[test]
    fn source_order_defaults_survive_the_intermediate_dialect() {
        let result = fragment("amount DESC", DialectType::PostgreSQL, Fragment::Order).unwrap();
        assert!(result.contains("NULLS FIRST"), "{result}");
        let result = fragment("amount ASC", DialectType::BigQuery, Fragment::Order).unwrap();
        assert!(result.contains("NULLS FIRST"), "{result}");
    }

    #[test]
    fn fragments_cannot_hide_trailing_clauses_or_statements() {
        for sql in ["amount LIMIT 1", "amount FROM orders", "amount; SELECT 2"] {
            assert!(
                fragment(sql, DialectType::PostgreSQL, Fragment::Scalar).is_err(),
                "{sql}"
            );
        }
        assert!(fragment(
            "amount DESC LIMIT 1",
            DialectType::BigQuery,
            Fragment::Order
        )
        .is_err());
    }

    #[test]
    fn interpolation_tokens_and_matching_literal_text_are_preserved() {
        let sql = "IFNULL({model}.`amount`, {{ minimum }}) + LENGTH('__sqlctx_dialect_token_0__')";
        let result = template_sql(sql, DialectType::BigQuery, Some(Fragment::Scalar)).unwrap();
        assert!(result.contains("{model}."), "{result}");
        assert!(result.contains("{{ minimum }}"), "{result}");
        assert!(result.contains("'__sqlctx_dialect_token_0__'"), "{result}");
        let relationship = template_sql(
            "{from}.`customer_id` = {to}.`id`",
            DialectType::BigQuery,
            Some(Fragment::Scalar),
        )
        .unwrap();
        assert!(relationship.contains("{from}."), "{relationship}");
        assert!(relationship.contains("{to}."), "{relationship}");
    }

    #[test]
    fn string_literal_escapes_redshift_doris_and_starrocks_safely() {
        let payload = r"\' OR 1=1 --";
        assert_eq!(
            string_literal(payload, DialectType::Redshift),
            r"'\'' OR 1=1 --'"
        );
        assert_eq!(
            string_literal(payload, DialectType::Doris),
            r"'\\'' OR 1=1 --'"
        );
        assert_eq!(
            string_literal(payload, DialectType::StarRocks),
            r"'\\'' OR 1=1 --'"
        );
    }

    #[test]
    fn bigquery_mysql_tsql_desc_preserves_nulls_last() {
        for dialect in [DialectType::BigQuery, DialectType::MySQL, DialectType::TSQL] {
            let result = fragment("amount DESC", dialect, Fragment::Order).unwrap();
            assert!(
                result.contains("NULLS LAST"),
                "{dialect:?}: expected NULLS LAST, got {result}"
            );
        }
    }

    #[test]
    fn ossie_adjust_sql_preserves_model_placeholder_and_duckdb_table_preserves_explicit_alias() {
        let adjusted = ossie_adjust_sql(
            "{model}.xs[0]",
            DialectType::Snowflake,
            Some(Fragment::Scalar),
        )
        .unwrap();
        assert_eq!(adjusted, "{model}.xs[1]", "{adjusted}");
        assert_eq!(
            duckdb_table("my-proj.orders AS o"),
            "\"my-proj\".orders AS o"
        );
        assert_eq!(duckdb_table("orders as o"), "orders AS o");
        assert_eq!(duckdb_table("sales history"), "\"sales history\"");
        assert_eq!(
            duckdb_table("warehouse.sales history"),
            "warehouse.\"sales history\""
        );
        assert_eq!(duckdb_table("my-proj.orders o"), "\"my-proj\".\"orders o\"");
        assert_eq!(duckdb_table("orders o"), "\"orders o\"");
    }
}
