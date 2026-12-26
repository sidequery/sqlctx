//! Yardstick evaluation contexts lowered into ordinary correlated SQL.
//!
//! Polyglot does not parse SEMANTIC, curly measure references, or AT chains.
//! Only those extension tokens are normalized here. Every measure reference,
//! modifier expression, query, and generated subquery uses Polyglot's AST.

use std::collections::{HashMap, HashSet};

use super::{parse_sql_with_dialect, table_name_and_alias, QueryRewriter, MEASURE_TABLE_FUNCTIONS};
use crate::core::MetricType;
use crate::error::{Result, SqlctxError};
use crate::semantic_input::dialects;
use polyglot_sql::dialects::{DialectImpl, SnowflakeDialect};
use polyglot_sql::expressions::{Alias, GroupBy, Identifier, JoinKind, Select, Where};
use polyglot_sql::tokens::{Token, TokenType, Tokenizer};
use polyglot_sql::traversal::ExpressionWalk;
use polyglot_sql::{generate as polyglot_generate, DialectType, Expression};
use serde_json::Value;

#[path = "yardstick_current.rs"]
mod current;
#[path = "yardstick_ergonomics.rs"]
mod ergonomics;
#[path = "yardstick_lineage.rs"]
mod lineage;
#[path = "yardstick_membership.rs"]
mod membership;
#[path = "yardstick_payloads.rs"]
mod payloads;
#[path = "yardstick_windows.rs"]
mod windows;

#[derive(Clone)]
struct Call {
    argument: Expression,
    modifiers: Vec<String>,
    visible: bool,
    decoration: Option<String>,
    window: Option<String>,
    output_name: Option<String>,
}

struct ContextFilter {
    predicate: Expression,
    joined_visibility: bool,
    removed: HashSet<String>,
    position: usize,
    current_bindings: HashMap<String, Expression>,
}

enum JoinedVisibility {
    Native(String),
    Imported(Box<Select>),
}

struct Lowerer<'a, 'g> {
    rewriter: &'a QueryRewriter<'g>,
    source_dialect: DialectType,
    calls: HashMap<String, Call>,
    reserved: HashSet<String>,
    changed: bool,
}

fn invalid(message: impl Into<String>) -> SqlctxError {
    SqlctxError::Validation(message.into())
}

fn encode<T: serde::Serialize>(value: T) -> Result<Value> {
    serde_json::to_value(value).map_err(|error| invalid(error.to_string()))
}

fn decode<T: serde::de::DeserializeOwned>(value: Value) -> Result<T> {
    serde_json::from_value(value).map_err(|error| invalid(error.to_string()))
}

fn tokens(sql: &str, dialect: DialectType) -> Result<Vec<Token>> {
    let mut tokens = if dialect == DialectType::Snowflake {
        // Lex the original escaped string spans. Literal decoding is performed
        // once later by dialect normalization, not by this extension scanner.
        let mut config = SnowflakeDialect.tokenizer_config();
        config.string_escapes.push('\\');
        Tokenizer::new(config).tokenize(sql)
    } else {
        dialects::tokenize(sql, dialect)
    }
    .map_err(|error| SqlctxError::SqlParse(error.to_string()))?;
    // Polyglot spans count Unicode scalars; Rust string slices use bytes.
    let offsets = sql
        .char_indices()
        .map(|(offset, _)| offset)
        .chain([sql.len()])
        .collect::<Vec<_>>();
    for token in &mut tokens {
        token.span.start = *offsets
            .get(token.span.start)
            .ok_or_else(|| invalid("Invalid Yardstick token span"))?;
        token.span.end = *offsets
            .get(token.span.end)
            .ok_or_else(|| invalid("Invalid Yardstick token span"))?;
    }
    Ok(tokens)
}

fn matching(tokens: &[Token], open: usize) -> Result<usize> {
    let mut depth = 0;
    for (index, token) in tokens.iter().enumerate().skip(open) {
        match token.token_type {
            TokenType::LParen | TokenType::LBrace => depth += 1,
            TokenType::RParen | TokenType::RBrace => {
                depth -= 1;
                if depth == 0 {
                    return Ok(index);
                }
            }
            _ => {}
        }
    }
    Err(invalid("Unclosed Yardstick expression"))
}

// DuckDB serializes the left side of AT with parentheses. Consume those
// grouping delimiters only when an AT clause follows, preserving all other
// authored parentheses (including ordinary function arguments).
fn at_operand_bounds(tokens: &[Token], start: usize, end: usize) -> Result<(usize, usize)> {
    let mut wrapped_start = start;
    let mut wrapped_end = end;
    while wrapped_start > 0
        && tokens[wrapped_start - 1].token_type == TokenType::LParen
        && tokens
            .get(wrapped_end + 1)
            .is_some_and(|token| token.token_type == TokenType::RParen)
        && matching(tokens, wrapped_start - 1)? == wrapped_end + 1
    {
        wrapped_start -= 1;
        wrapped_end += 1;
    }
    if tokens
        .get(wrapped_end + 1)
        .is_some_and(|token| token.text.eq_ignore_ascii_case("AT"))
        && tokens
            .get(wrapped_end + 2)
            .is_some_and(|token| token.token_type == TokenType::LParen)
    {
        Ok((wrapped_start, wrapped_end))
    } else {
        Ok((start, end))
    }
}

fn reference(expression: &Expression) -> Option<(Option<String>, String)> {
    match expression {
        Expression::Column(column) => Some((
            column.table.as_ref().map(|table| table.name.clone()),
            column.name.name.clone(),
        )),
        Expression::Identifier(identifier) => Some((None, identifier.name.clone())),
        _ => None,
    }
}

// A source span also has a numeric "column" field. Only the single-key
// expression variants are SQL references.
fn is_reference_node(fields: &serde_json::Map<String, Value>) -> bool {
    fields.len() == 1 && (fields.contains_key("column") || fields.contains_key("identifier"))
}

fn output_identifier(expression: &Expression) -> Option<Identifier> {
    match expression {
        Expression::Column(column) => Some(column.name.clone()),
        Expression::Identifier(identifier) => Some(identifier.clone()),
        _ => None,
    }
}

/// Walk serialized expressions in the current SELECT, respecting lambda bindings.
fn map_columns(
    value: &mut Value,
    callback: &mut impl FnMut(Expression) -> Result<Expression>,
) -> Result<()> {
    map_columns_with_bindings(value, callback, &HashSet::new(), false)
}

fn map_grouping_columns(
    value: &mut Value,
    callback: &mut impl FnMut(Expression) -> Result<Expression>,
) -> Result<()> {
    match value {
        Value::Object(fields) => {
            if fields.contains_key("select") {
                return Ok(());
            }
            if fields.contains_key("grouping")
                || fields.contains_key("grouping_id")
                || fields
                    .get("function")
                    .and_then(|function| function["name"].as_str())
                    .is_some_and(|name| {
                        name.eq_ignore_ascii_case("GROUPING")
                            || name.eq_ignore_ascii_case("GROUPING_ID")
                    })
            {
                return map_columns(value, callback);
            }
            for child in fields.values_mut() {
                map_grouping_columns(child, callback)?;
            }
        }
        Value::Array(children) => {
            for child in children {
                map_grouping_columns(child, callback)?;
            }
        }
        _ => {}
    }
    Ok(())
}

fn map_columns_with_bindings(
    value: &mut Value,
    callback: &mut impl FnMut(Expression) -> Result<Expression>,
    bindings: &HashSet<String>,
    skip_aggregates: bool,
) -> Result<()> {
    if skip_aggregates && aggregate_context(value) {
        return Ok(());
    }
    match value {
        Value::Object(fields) => {
            if fields.len() == 1 && fields.contains_key("select") {
                return Ok(());
            }
            if let Some(lambda) = fields.get_mut("lambda") {
                let mut bindings = bindings.clone();
                bindings.extend(
                    lambda["parameters"]
                        .as_array()
                        .into_iter()
                        .flatten()
                        .filter_map(|parameter| parameter["name"].as_str())
                        .map(str::to_ascii_lowercase),
                );
                return map_columns_with_bindings(
                    &mut lambda["body"],
                    callback,
                    &bindings,
                    skip_aggregates,
                );
            }
            // Polyglot represents bare type-keyword column names such as DATE
            // as Identifier expressions, including when originally quoted.
            if is_reference_node(fields) {
                let column: Expression = decode(value.clone())?;
                if reference(&column).is_some_and(|(qualifier, name)| {
                    bindings.contains(&qualifier.unwrap_or(name).to_ascii_lowercase())
                }) {
                    return Ok(());
                }
                *value = encode(callback(column)?)?;
                return Ok(());
            }
            for child in fields.values_mut() {
                map_columns_with_bindings(child, callback, bindings, skip_aggregates)?;
            }
        }
        Value::Array(children) => {
            for child in children {
                map_columns_with_bindings(child, callback, bindings, skip_aggregates)?;
            }
        }
        _ => {}
    }
    Ok(())
}

/// Visit references to the containing query across nested scalar SELECTs while
/// respecting their relation aliases, local columns, and lambda parameters.
fn map_free_columns(
    value: &mut Value,
    callback: &mut impl FnMut(Expression, &HashSet<String>) -> Result<Expression>,
) -> Result<()> {
    fn visit(
        value: &mut Value,
        aliases: &HashSet<String>,
        names: &HashSet<String>,
        local_rows: bool,
        callback: &mut impl FnMut(Expression, &HashSet<String>) -> Result<Expression>,
    ) -> Result<()> {
        if let Some(select) = value.get_mut("select") {
            let mut aliases = aliases.clone();
            let projection_names = names.clone();
            let mut names = names.clone();
            let mut local_rows = local_rows;
            let relations = select["from"]["expressions"]
                .as_array()
                .into_iter()
                .flatten()
                .chain(
                    select["joins"]
                        .as_array()
                        .into_iter()
                        .flatten()
                        .map(|join| &join["this"]),
                );
            for relation in relations {
                local_rows = true;
                let alias = relation["alias"]["alias"]["name"]
                    .as_str()
                    .or_else(|| relation["subquery"]["alias"]["name"].as_str())
                    .or_else(|| relation["table"]["alias"]["name"].as_str())
                    .or_else(|| relation["table"]["name"]["name"].as_str());
                if let Some(alias) = alias {
                    aliases.insert(alias.to_ascii_lowercase());
                }
            }
            names.extend(
                select["expressions"]
                    .as_array()
                    .into_iter()
                    .flatten()
                    .filter_map(|projection| projection["alias"]["alias"]["name"].as_str())
                    .map(str::to_ascii_lowercase),
            );
            for (key, child) in select
                .as_object_mut()
                .into_iter()
                .flat_map(|fields| fields.iter_mut())
            {
                visit(
                    child,
                    &aliases,
                    if key == "expressions" {
                        &projection_names
                    } else {
                        &names
                    },
                    local_rows,
                    callback,
                )?;
            }
            return Ok(());
        }
        if let Some(lambda) = value.get_mut("lambda") {
            let mut names = names.clone();
            names.extend(
                lambda["parameters"]
                    .as_array()
                    .into_iter()
                    .flatten()
                    .filter_map(|parameter| parameter["name"].as_str())
                    .map(str::to_ascii_lowercase),
            );
            return visit(&mut lambda["body"], aliases, &names, local_rows, callback);
        }
        if value.as_object().is_some_and(is_reference_node) {
            let column: Expression = decode(value.clone())?;
            let Some((qualifier, name)) = reference(&column) else {
                unreachable!()
            };
            if qualifier.as_ref().map_or(
                local_rows || names.contains(&name.to_ascii_lowercase()),
                |qualifier| {
                    aliases.contains(&qualifier.to_ascii_lowercase())
                        || names.contains(&qualifier.to_ascii_lowercase())
                },
            ) {
                return Ok(());
            }
            *value = encode(callback(column, aliases)?)?;
            return Ok(());
        }
        match value {
            Value::Object(fields) => {
                for child in fields.values_mut() {
                    visit(child, aliases, names, local_rows, callback)?;
                }
            }
            Value::Array(children) => {
                for child in children {
                    visit(child, aliases, names, local_rows, callback)?;
                }
            }
            _ => {}
        }
        Ok(())
    }
    visit(value, &HashSet::new(), &HashSet::new(), false, callback)
}

impl Lowerer<'_, '_> {
    fn expression(&self, sql: &str) -> Result<Expression> {
        let statements = parse_sql_with_dialect(&format!("SELECT {sql}"), DialectType::DuckDB)?;
        match statements.as_slice() {
            [Expression::Select(select)] if select.expressions.len() == 1 => {
                let mut remainder = (**select).clone();
                remainder.expressions.clear();
                remainder.leading_comments.clear();
                remainder.post_select_comments.clear();
                if remainder != Select::new() {
                    return Err(invalid(format!("Expected one Yardstick expression: {sql}")));
                }
                Ok(select.expressions[0].clone())
            }
            _ => Err(invalid(format!("Expected one Yardstick expression: {sql}"))),
        }
    }

    fn sql(&self, expression: &Expression) -> Result<String> {
        polyglot_generate(expression, DialectType::DuckDB)
            .map_err(|error| SqlctxError::SqlGeneration(error.to_string()))
    }

    fn authored_expression(&self, sql: &str) -> Result<Expression> {
        self.expression(&dialects::fragment(
            sql,
            self.source_dialect,
            dialects::Fragment::Scalar,
        )?)
    }

    fn view_definition(&self, model_name: &str) -> Result<Option<Box<Select>>> {
        let view_sql = self
            .rewriter
            .graph
            .get_model(model_name)
            .and_then(|model| model.metadata.as_ref())
            .and_then(|metadata| metadata.get("yardstick"))
            .and_then(|metadata| metadata.get("view_sql"))
            .and_then(Value::as_str);
        let Some(view_sql) = view_sql else {
            return Ok(None);
        };
        let mut statements = parse_sql_with_dialect(view_sql, self.source_dialect)?;
        Ok(match statements.pop() {
            Some(Expression::Select(select)) if statements.is_empty() => Some(select),
            _ => None,
        })
    }

    fn has_wildcard_source(&self, model_name: &str) -> Result<bool> {
        Ok(self.view_definition(model_name)?.is_some_and(|select| {
            select.expressions.iter().any(|projection| {
                matches!(projection, Expression::Star(_))
                    || reference(projection).is_some_and(|(_, name)| name == "*")
            })
        }))
    }

    fn register(&mut self, mut call: Call) -> String {
        call.output_name = reference(&call.argument).map(|(_, name)| name);
        let mut index = self.calls.len();
        loop {
            let name = format!("__sqlctx_yardstick_{index}");
            index += 1;
            if self.reserved.insert(name.clone()) {
                self.calls.insert(name.clone(), call);
                return name;
            }
        }
    }
}

fn substitute_model_alias(sql: &str, alias: &str) -> Result<String> {
    let quoted = format!("\"{}\"", alias.replace('"', "\"\""));
    crate::core::replace_model_placeholder(sql, Some(&quoted))
}

impl Lowerer<'_, '_> {
    fn normalize(&mut self, sql: &str) -> Result<(String, bool)> {
        let stream = tokens(sql, self.source_dialect)?;
        self.reserved
            .extend(stream.iter().map(|token| token.text.to_lowercase()));
        let mut semantic = false;
        let mut cursor = 0usize;
        let mut index = 0usize;
        while index < stream.len() && stream[index].text.eq_ignore_ascii_case("SEMANTIC") {
            semantic = true;
            cursor = stream[index].span.end;
            index += 1;
        }
        let mut output = String::new();
        while index < stream.len() {
            let mut start = index;
            let mut end = index;
            let mut argument = None;
            let mut visible = false;
            let mut decoration = None;
            let mut window = None;
            if stream[index].text.eq_ignore_ascii_case("AGGREGATE")
                && stream
                    .get(index + 1)
                    .is_some_and(|token| token.token_type == TokenType::LParen)
            {
                end = matching(&stream, index + 1)?;
                let mut argument_start = index + 2;
                if stream
                    .get(argument_start)
                    .is_some_and(|token| token.text.eq_ignore_ascii_case("DISTINCT"))
                {
                    argument_start += 1;
                }
                let mut argument_end = argument_start;
                while argument_end + 2 < end
                    && stream[argument_end + 1].token_type == TokenType::Dot
                {
                    argument_end += 2;
                }
                let candidate = if argument_start < end {
                    &sql[stream[argument_start].span.start..stream[argument_end].span.end]
                } else {
                    ""
                };
                argument = self
                    .authored_expression(candidate)
                    .ok()
                    .filter(|expr| reference(expr).is_some());
                if argument_end + 1 < end
                    && !stream[argument_end + 1]
                        .text
                        .eq_ignore_ascii_case("ORDER BY")
                    && !stream[argument_end + 1].text.eq_ignore_ascii_case("ORDER")
                {
                    argument = None;
                }
                visible = true;
                if index >= 2
                    && stream[index - 1].token_type == TokenType::Dot
                    && stream[index - 2].span.start >= cursor
                    && matches!(
                        stream[index - 2].token_type,
                        TokenType::Var | TokenType::Identifier | TokenType::QuotedIdentifier
                    )
                {
                    start = index - 2;
                }
                // Keep DuckDB's complete aggregate syntax as an authored AST
                // payload. Its native binder owns FILTER/ORDER/DISTINCT/state
                // types; Polyglot need not understand EXPORT_STATE or frames.
                let call_end = end;
                if stream
                    .get(end + 1)
                    .is_some_and(|token| token.text.eq_ignore_ascii_case("FILTER"))
                    && stream
                        .get(end + 2)
                        .is_some_and(|token| token.token_type == TokenType::LParen)
                {
                    end = matching(&stream, end + 2)?;
                }
                let decoration_end = end;
                if stream
                    .get(end + 1)
                    .is_some_and(|token| token.text.eq_ignore_ascii_case("OVER"))
                {
                    let next = end + 2;
                    if next >= stream.len() {
                        return Err(invalid("Expected window specification after OVER"));
                    }
                    end = if stream[next].token_type == TokenType::LParen {
                        matching(&stream, next)?
                    } else {
                        next
                    };
                    window =
                        Some(sql[stream[index].span.start..stream[end].span.end].to_owned());
                }
                if stream
                    .get(end + 1)
                    .is_some_and(|token| token.text.eq_ignore_ascii_case("EXPORT_STATE"))
                {
                    end += 1;
                }
                if call_end != end || argument_start != index + 2 || argument_end + 1 != call_end {
                    let last = if window.is_some() {
                        decoration_end
                    } else {
                        end
                    };
                    decoration =
                        Some(sql[stream[index].span.start..stream[last].span.end].to_owned());
                }
            } else if stream[index].token_type == TokenType::LBrace {
                end = matching(&stream, index)?;
                let candidate = &sql[stream[index].span.end..stream[end].span.start];
                argument = self
                    .authored_expression(candidate)
                    .ok()
                    .filter(|expr| reference(expr).is_some());
                // Curly references have the plain measure evaluation context;
                // only AGGREGATE(...) inherits the visible row predicate.
            } else {
                while stream
                    .get(end + 1)
                    .is_some_and(|token| token.token_type == TokenType::Dot)
                    && end + 2 < stream.len()
                {
                    end += 2;
                }
                let (_, operand_end) = at_operand_bounds(&stream, start, end)?;
                if stream
                    .get(operand_end + 1)
                    .is_some_and(|token| token.text.eq_ignore_ascii_case("AT"))
                    && stream
                        .get(operand_end + 2)
                        .is_some_and(|token| token.token_type == TokenType::LParen)
                {
                    argument = self
                        .authored_expression(&sql[stream[index].span.start..stream[end].span.end])
                        .ok()
                        .filter(|expr| reference(expr).is_some());
                }
            }
            let Some(argument) = argument else {
                index += 1;
                continue;
            };
            let mut clauses = Vec::new();
            loop {
                let (next_start, next_end) = at_operand_bounds(&stream, start, end)?;
                if stream[next_start].span.start >= cursor {
                    start = next_start;
                    end = next_end;
                }
                if !(stream
                    .get(end + 1)
                    .is_some_and(|token| token.text.eq_ignore_ascii_case("AT"))
                    && stream
                        .get(end + 2)
                        .is_some_and(|token| token.token_type == TokenType::LParen))
                {
                    break;
                }
                let open = end + 2;
                end = matching(&stream, open)?;
                clauses.push(split_modifiers(
                    &sql[stream[open].span.end..stream[end].span.start],
                    self.source_dialect,
                )?);
            }
            if stream[start].span.start < cursor {
                return Err(invalid("Overlapping aggregate or modifier span"));
            }
            output.push_str(&sql[cursor..stream[start].span.start]);
            output.push_str(&self.register(Call {
                argument,
                modifiers: clauses.into_iter().rev().flatten().collect(),
                visible,
                decoration,
                window,
                output_name: None,
            }));
            cursor = stream[end].span.end;
            index = end + 1;
        }
        output.push_str(&sql[cursor..]);
        Ok((output, semantic))
    }

    fn remap(
        &self,
        expression: Expression,
        aliases: &[&str],
        target: &str,
        unqualified: bool,
    ) -> Result<Expression> {
        let mut value = encode(expression)?;
        map_free_columns(&mut value, &mut |node, local_aliases| {
            if let Expression::Column(mut column) = node {
                let table = column.table.as_ref().map(|table| table.name.as_str());
                if table.is_some_and(|table| {
                    aliases
                        .iter()
                        .any(|alias| alias.eq_ignore_ascii_case(table))
                }) || (table.is_none() && unqualified)
                {
                    if local_aliases.contains(&target.to_ascii_lowercase()) {
                        return Err(SqlctxError::YardstickBinding(format!(
                            "Conflicting recomputation alias '{target}'"
                        )));
                    }
                    column.table = (!target.is_empty()).then(|| {
                        if target
                            .chars()
                            .all(|character| character.is_ascii_alphanumeric() || character == '_')
                        {
                            Identifier::new(target)
                        } else {
                            Identifier::quoted(target)
                        }
                    });
                }
                return Ok(Expression::Column(column));
            }
            Ok(node)
        })?;
        decode(value)
    }

    fn signature(&self, expression: Expression) -> Result<String> {
        let mut value = encode(expression)?;
        map_columns(&mut value, &mut |node| {
            if let Expression::Column(mut column) = node {
                column.table = None;
                // Quoting is syntax, not a different context dimension. The
                // declared dimension expansion may have removed source quotes.
                column.name.quoted = false;
                return Ok(Expression::Column(column));
            }
            Ok(node)
        })?;
        let sql = self.sql(&decode(value)?)?;
        let stream = tokens(&sql, DialectType::DuckDB)?;
        let mut signature = String::new();
        let mut cursor = 0;
        for token in stream {
            signature.push_str(&sql[cursor..token.span.start].to_lowercase());
            let text = &sql[token.span.start..token.span.end];
            if matches!(
                token.token_type,
                TokenType::String
                    | TokenType::DollarString
                    | TokenType::RawString
                    | TokenType::NationalString
                    | TokenType::EscapeString
                    | TokenType::TripleDoubleQuotedString
                    | TokenType::TripleSingleQuotedString
            ) {
                signature.push_str(text);
            } else {
                signature.push_str(&text.to_lowercase());
            }
            cursor = token.span.end;
        }
        signature.push_str(&sql[cursor..].to_lowercase());
        Ok(signature)
    }

    fn resolve(
        &self,
        expression: &Expression,
        sources: &[(String, String)],
        implicit: bool,
    ) -> Result<Option<(String, String, String)>> {
        let Some((qualifier, name)) = reference(expression) else {
            return Ok(None);
        };
        let matches = sources
            .iter()
            .filter(|(model, alias)| {
                qualifier.as_ref().is_none_or(|qualifier| {
                    qualifier.eq_ignore_ascii_case(alias)
                        || (!implicit && qualifier.eq_ignore_ascii_case(model))
                }) && self.rewriter.graph.get_model(model).is_some_and(|model| {
                    (!implicit
                        || model
                            .metadata
                            .as_ref()
                            .is_some_and(|metadata| metadata.get("yardstick").is_some()))
                        && (!implicit
                            || !model
                                .metadata
                                .as_ref()
                                .and_then(|metadata| {
                                    metadata["sqlctx_measure_view"]["materialized_measures"]
                                        .as_array()
                                })
                                .is_some_and(|fields| {
                                    fields.iter().any(|field| {
                                        field
                                            .as_str()
                                            .is_some_and(|field| field.eq_ignore_ascii_case(&name))
                                    })
                                }))
                        && model.get_metric(&name).is_some()
                })
            })
            .collect::<Vec<_>>();
        match matches.as_slice() {
            [(model, alias)] => Ok(Some((model.clone(), alias.clone(), name))),
            [] => Ok(None),
            _ if implicit => Ok(None),
            _ => Err(SqlctxError::YardstickBinding(format!(
                "Ambiguous Yardstick measure '{name}'"
            ))),
        }
    }

    fn scopes(&mut self, value: &mut Value) -> Result<()> {
        // A window consumer needs the authored CTE/subquery relation to recover
        // original row identities. Lowering its children first would replace
        // that relation with evaluated measures and discard their provenance.
        if value.get("select").is_some() {
            let Expression::Select(select) = decode(value.clone())? else {
                unreachable!()
            };
            if let Some(select) = self.window_lineage_scope(*select)? {
                *value = encode(Expression::Select(Box::new(select)))?;
                return Ok(());
            }
        }
        match value {
            Value::Object(fields) => {
                for child in fields.values_mut() {
                    self.scopes(child)?;
                }
                if fields.len() == 1 && fields.contains_key("select") {
                    let Expression::Select(select) = decode(value.clone())? else {
                        unreachable!()
                    };
                    *value = encode(Expression::Select(Box::new(self.select(*select)?)))?;
                }
            }
            Value::Array(children) => {
                for child in children {
                    self.scopes(child)?;
                }
            }
            _ => {}
        }
        Ok(())
    }

    fn grouping_dimensions(
        &self,
        expression: &Expression,
        sources: &[(String, String)],
    ) -> Result<Vec<Expression>> {
        let mut value = encode(expression)?;
        if !contains_kind(&value, "select") {
            return Ok(vec![expression.clone()]);
        }
        // SQL disallows subqueries in GROUP BY. A scalar subquery contributes
        // only dependencies bound to this SELECT; its own local columns and
        // aggregates do not change the outer measure's evaluation grain.
        let mut dimensions = Vec::new();
        map_free_columns(&mut value, &mut |mut column, _| {
            let Some((qualifier, name)) = reference(&column) else {
                unreachable!()
            };
            let source = if let Some(qualifier) = &qualifier {
                sources.iter().find(|(model, alias)| {
                    qualifier.eq_ignore_ascii_case(model) || qualifier.eq_ignore_ascii_case(alias)
                })
            } else if sources.len() == 1 {
                sources.first()
            } else {
                None
            };
            if let Some((_, alias)) = source {
                if let Expression::Column(column) = &mut column {
                    column.name = Identifier::quoted(name);
                    column.table = Some(Identifier::quoted(alias));
                }
                if !dimensions.contains(&column) {
                    dimensions.push(column.clone());
                }
            }
            Ok(column)
        })?;
        Ok(dimensions)
    }

    fn check_reaggregation(
        &self,
        value: &Value,
        sources: &[(String, String)],
        windowed: bool,
    ) -> Result<()> {
        if value.get("select").is_some() {
            return Ok(());
        }
        if crate::core::is_aggregate_ast_node(value) {
            let mut measure = None;
            map_columns(&mut value.clone(), &mut |node| {
                let marker = reference(&node).and_then(|(_, name)| self.calls.get(&name));
                // SUM(AGGREGATE(m)) OVER (...) operates on evaluated groups.
                // SUM(m) is still an aggregate over a virtual input column.
                if windowed && marker.is_some() {
                    return Ok(node);
                }
                let argument = marker.map_or(&node, |call| &call.argument);
                if let Some((model, _, name)) = self.resolve(argument, sources, marker.is_none())? {
                    if self.rewriter.graph.get_model(&model).is_some_and(|model| {
                        model.metadata.as_ref().is_some_and(|metadata| {
                            metadata.get("sqlctx_measure_view").is_some()
                                || metadata.get("yardstick").is_some()
                        })
                    }) {
                        measure.get_or_insert(name);
                    }
                }
                Ok(node)
            })?;
            if let Some(name) = measure {
                let field = format!("\"{}\"", name.replace('"', "\"\""));
                return Err(SqlctxError::YardstickBinding(format!(
                    "Cannot safely reaggregate measure {field} over its source rows. Use AGGREGATE({field}) at the desired grouping, or aggregate an explicitly grouped subquery."
                )));
            }
        }
        match value {
            Value::Object(fields) => {
                for (field, child) in fields {
                    if matches!(field.as_str(), "window_function" | "window") && child.is_object() {
                        for (name, expression) in child.as_object().unwrap() {
                            self.check_reaggregation(expression, sources, name == "this")?;
                        }
                    } else {
                        self.check_reaggregation(child, sources, false)?;
                    }
                }
            }
            Value::Array(children) => {
                for child in children {
                    self.check_reaggregation(child, sources, false)?;
                }
            }
            _ => {}
        }
        Ok(())
    }

    fn require_native_measure_helpers(&self, feature: &str) -> Result<()> {
        if !self.rewriter.native_measure_helpers
            || !matches!(
                self.rewriter.emitted_dialect.get(),
                Some(DialectType::DuckDB | DialectType::Generic)
            )
        {
            return Err(invalid(format!(
                "{feature} requires a DuckDB host with native measure helpers enabled"
            )));
        }
        Ok(())
    }

    fn expand_dimensions(
        &self,
        select: &mut Select,
        sources: &[(String, String)],
        single: bool,
        scope_calls: &HashSet<String>,
        output_aliases: &HashSet<String>,
    ) -> Result<()> {
        let original_names = select
            .expressions
            .iter()
            .map(output_identifier)
            .collect::<Vec<_>>();
        let mut value = encode(&*select)?;
        // Expand declared dimension expressions before computing context keys.
        // GROUPING arguments identify input grouping keys even inside ORDER BY,
        // where ordinary column expressions prefer output aliases.
        map_grouping_columns(&mut value, &mut |node| {
            if let Some((None, name)) = reference(&node) {
                let inputs = sources
                    .iter()
                    .filter(|(model, _)| {
                        self.rewriter
                            .graph
                            .get_model(model)
                            .is_some_and(|model| model.get_dimension(&name).is_some())
                    })
                    .collect::<Vec<_>>();
                if let [(_, alias)] = inputs.as_slice() {
                    return self.remap(node, &[], alias, true);
                }
            }
            Ok(node)
        })?;
        for (clause, value) in value.as_object_mut().unwrap() {
            map_columns(value, &mut |node| {
                let Some((table, name)) = reference(&node) else {
                    return Ok(node);
                };
                if scope_calls.contains(&name) {
                    return Ok(node);
                }
                // ORDER BY resolves output aliases first, including inside scalar
                // expressions. SELECT, GROUP BY and HAVING retain input precedence.
                if clause == "order_by"
                    && table.is_none()
                    && output_aliases.contains(&name.to_ascii_lowercase())
                {
                    return Ok(node);
                }
                let matches =
                    sources
                        .iter()
                        .filter(|(model, alias)| {
                            table.as_ref().map_or_else(
                                || {
                                    single
                                        || self.rewriter.graph.get_model(model).is_some_and(
                                            |model| model.get_dimension(&name).is_some(),
                                        )
                                },
                                |table| table == alias || table == model,
                            )
                        })
                        .collect::<Vec<_>>();
                if let [(model_name, alias)] = matches.as_slice() {
                    let model = self.rewriter.graph.get_model(model_name).unwrap();
                    if membership::projected(model) {
                        return if single && table.is_none() && model.get_dimension(&name).is_some()
                        {
                            self.remap(node, &[], alias, true)
                        } else {
                            Ok(node)
                        };
                    }
                    if table.is_none()
                        && select.joins.iter().any(|join| {
                            matches!(join.kind, JoinKind::Full | JoinKind::Right)
                                && join.using.iter().any(|key| key.name == name)
                        })
                    {
                        return Ok(node);
                    }
                    if let Some(dimension) = model.get_dimension(&name) {
                        let expression =
                            self.expression(&substitute_model_alias(dimension.sql_expr(), alias)?)?;
                        return self.remap(expression, &[model_name, alias], alias, true);
                    }
                    if table.is_none() && single {
                        if output_aliases.contains(&name.to_ascii_lowercase()) {
                            return Ok(node);
                        }
                        return self.remap(node, &[], alias, true);
                    }
                }
                Ok(node)
            })?;
        }
        *select = decode(value)?;
        for (projection, original_name) in select.expressions.iter_mut().zip(original_names) {
            if let Some(name) = original_name {
                if !scope_calls.contains(&name.name) {
                    *projection = Expression::Alias(Box::new(Alias::new(projection.clone(), name)));
                }
            }
        }
        Ok(())
    }

    // DuckDB cannot bind an EXCLUDE list containing logical measures
    // against the physical table. Expand the declared dimensions before
    // GROUP BY ALL infers its grain. Wildcard views keep their live schema.
    fn excluded_measure_star(
        &self,
        projection: &Expression,
        model_name: &str,
        alias: &str,
    ) -> Result<Option<Vec<Expression>>> {
        let Expression::Star(star) = projection else {
            return Ok(None);
        };
        let Some(except) = &star.except else {
            return Ok(None);
        };
        if star.replace.is_some()
            || star.rename.is_some()
            || star.table.as_ref().is_some_and(|table| table.name != alias)
        {
            return Ok(None);
        }
        let model = self.rewriter.graph.get_model(model_name).unwrap();
        let excluded: HashSet<_> = except
            .iter()
            .map(|name| name.name.to_ascii_lowercase())
            .collect();
        if model.metrics.is_empty()
            || excluded.len() != except.len()
            || model
                .metrics
                .iter()
                .any(|metric| !excluded.contains(&metric.name.to_ascii_lowercase()))
            || self.view_definition(model_name)?.is_none()
            || self.has_wildcard_source(model_name)?
        {
            return Ok(None);
        }
        for field in except {
            if !model
                .dimensions
                .iter()
                .any(|d| d.name.eq_ignore_ascii_case(&field.name))
                && !model
                    .metrics
                    .iter()
                    .any(|m| m.name.eq_ignore_ascii_case(&field.name))
            {
                return Err(invalid(format!(
                    "Column '{}' in EXCLUDE list not found in {alias}",
                    field.name
                )));
            }
        }
        let visible: Vec<_> = model
            .dimensions
            .iter()
            .filter(|dimension| !excluded.contains(&dimension.name.to_ascii_lowercase()))
            .map(|dimension| {
                let mut field = Expression::qualified_column(alias, &dimension.name);
                if let Expression::Column(column) = &mut field {
                    column.name = Identifier::quoted(&dimension.name);
                    column.table = Some(Identifier::quoted(alias));
                }
                field
            })
            .collect();
        Ok((!visible.is_empty()).then_some(visible))
    }

    fn select(&mut self, mut select: Select) -> Result<Select> {
        if let Some(from) = &mut select.from {
            for source in &mut from.expressions {
                self.table_function(source)?;
            }
        }
        for join in &mut select.joins {
            self.table_function(&mut join.this)?;
        }
        let relations = lineage::relation_leaves(&select);
        let hidden = membership::hidden_relations(&select);
        let sources = relations
            .iter()
            .filter_map(|source| table_name_and_alias(source))
            .filter(|(name, alias)| !hidden.contains(alias.as_ref().unwrap_or(name)))
            .filter(|(name, _)| self.rewriter.graph.get_model(name).is_some())
            .map(|(name, alias)| (name.clone(), alias.unwrap_or(name)))
            .collect::<Vec<_>>();
        let single = sources.len() == 1 && relations.len() == 1;
        let alias_namespace = !relations
            .iter()
            .filter_map(|relation| table_name_and_alias(relation))
            .any(|(name, alias)| alias.unwrap_or(name).eq_ignore_ascii_case("alias"));
        // SQLCtx-authored measure views have a closed, ordered projection.
        // Expand their stars before recognizing implicit measures so dimensions
        // participate in grain inference just as explicitly selected fields do.
        // Imported Yardstick wildcard sources retain their existing row scope.
        let mut projections = Vec::new();
        for projection in select.expressions {
            let selected = match &projection {
                Expression::Star(star) => sources
                    .iter()
                    .find(|(model, alias)| {
                        star.table
                            .as_ref()
                            .map_or(single, |table| table.name == *alias || table.name == *model)
                            && self
                                .rewriter
                                .graph
                                .get_model(model)
                                .and_then(|model| model.metadata.as_ref())
                                .is_some_and(|metadata| {
                                    metadata.get("sqlctx_measure_view").is_some()
                                })
                    })
                    .map(|source| (star, source)),
                _ => None,
            };
            if let Some((star, (model, alias))) = selected {
                let model = self.rewriter.graph.get_model(model).unwrap();
                let order = model
                    .metadata
                    .as_ref()
                    .and_then(|metadata| {
                        metadata["sqlctx_measure_view"]["projection_order"].as_array()
                    })
                    .ok_or_else(|| invalid("measure view is missing its projection order"))?;
                for name in order {
                    let name = name
                        .as_str()
                        .ok_or_else(|| invalid("invalid measure view field name"))?;
                    if star.except.as_ref().is_some_and(|excluded| {
                        excluded
                            .iter()
                            .any(|field| field.name.eq_ignore_ascii_case(name))
                    }) {
                        continue;
                    }
                    if let Some(replacement) = star.replace.as_ref().and_then(|replacements| {
                        replacements
                            .iter()
                            .find(|field| field.alias.name.eq_ignore_ascii_case(name))
                    }) {
                        projections.push(Expression::Alias(Box::new(replacement.clone())));
                        continue;
                    }
                    let mut column = Expression::qualified_column(alias, name);
                    if let Expression::Column(column) = &mut column {
                        column.name = Identifier::quoted(name);
                        column.table = Some(Identifier::quoted(alias));
                    }
                    if let Some((_, renamed)) = star.rename.as_ref().and_then(|renames| {
                        renames
                            .iter()
                            .find(|(field, _)| field.name.eq_ignore_ascii_case(name))
                    }) {
                        column = column.alias(&renamed.name);
                        if let Expression::Alias(column) = &mut column {
                            column.alias = renamed.clone();
                        }
                    }
                    projections.push(column);
                }
            } else {
                if single && self.source_dialect == DialectType::DuckDB {
                    // An imported view exposes its declared columns only.
                    // In particular, don't group by a private fact-ID list.
                    if let Expression::Star(star) = &projection {
                        let (name, alias) = &sources[0];
                        let model = self.rewriter.graph.get_model(name).unwrap();
                        if model.metadata.as_ref().is_some_and(|meta| {
                            meta.get("yardstick").is_some()
                                && meta.get("sqlctx_measure_view").is_none()
                        }) && !self.has_wildcard_source(name)?
                            && !model.dimensions.is_empty()
                            && star.table.as_ref().is_none_or(|table| table.name == *alias)
                            && star.except.is_none()
                            && star.replace.is_none()
                            && star.rename.is_none()
                        {
                            projections.extend(model.dimensions.iter().map(|dimension| {
                                let mut item = Expression::qualified_column(alias, &dimension.name);
                                if let Expression::Column(column) = &mut item {
                                    column.name = Identifier::quoted(&dimension.name);
                                    column.table = Some(Identifier::quoted(alias));
                                }
                                item
                            }));
                            continue;
                        }
                    }
                    if let Some(fields) =
                        self.excluded_measure_star(&projection, &sources[0].0, &sources[0].1)?
                    {
                        projections.extend(fields);
                        continue;
                    }
                }
                projections.push(projection);
            }
        }
        select.expressions = projections;
        self.check_reaggregation(&encode(&select)?, &sources, false)?;
        // Implicit measures apply to projection/HAVING/ORDER only. WHERE columns
        // remain row predicates, unless the caller used an explicit AT call.
        for projection in &mut select.expressions {
            let alias = self
                .resolve(projection, &sources, true)?
                .and_then(|_| output_identifier(projection));
            let mut value = encode(&*projection)?;
            map_columns(&mut value, &mut |node| {
                if self.resolve(&node, &sources, true)?.is_some() {
                    let name = self.register(Call {
                        argument: node,
                        modifiers: vec![],
                        visible: false,
                        decoration: None,
                        window: None,
                        output_name: None,
                    });
                    self.expression(&name)
                } else {
                    Ok(node)
                }
            })?;
            *projection = decode(value)?;
            if let Some(alias) = alias {
                *projection = Expression::Alias(Box::new(Alias::new(projection.clone(), alias)));
            }
        }
        let output_aliases = select
            .expressions
            .iter()
            .filter_map(|projection| {
                if let Expression::Alias(alias) = projection {
                    Some(alias.alias.name.to_ascii_lowercase())
                } else {
                    None
                }
            })
            .collect::<HashSet<_>>();
        for mut value in [encode(&select.having)?, encode(&select.order_by)?]
            .into_iter()
            .enumerate()
        {
            map_columns(&mut value.1, &mut |node| {
                if value.0 == 1
                    && reference(&node).is_some_and(|(qualifier, name)| {
                        qualifier.is_none() && output_aliases.contains(&name.to_ascii_lowercase())
                    })
                {
                    return Ok(node);
                }
                if self.resolve(&node, &sources, true)?.is_some() {
                    let name = self.register(Call {
                        argument: node,
                        modifiers: vec![],
                        visible: false,
                        decoration: None,
                        window: None,
                        output_name: None,
                    });
                    self.expression(&name)
                } else {
                    Ok(node)
                }
            })?;
            if value.0 == 0 {
                select.having = decode(value.1)?;
            } else {
                select.order_by = decode(value.1)?;
            }
        }
        let mut scope_calls = HashSet::new();
        let mut value = encode(&select)?;
        map_columns(&mut value, &mut |node| {
            if let Some((None, name)) = reference(&node) {
                if self.calls.contains_key(&name) {
                    scope_calls.insert(name);
                }
            }
            Ok(node)
        })?;
        if scope_calls.is_empty() {
            // A measure declaration retains its raw row relation. Queries that
            // do not evaluate measures (COUNT(*), dimension projections, joins)
            // must not enter the ordinary model compiler's implicit grouping.
            let raw_measure_source = sources.iter().any(|(name, _)| {
                self.rewriter.graph.get_model(name).is_some_and(|model| {
                    model
                        .metadata
                        .as_ref()
                        .is_some_and(|metadata| metadata.get("sqlctx_measure_view").is_some())
                })
            });
            if raw_measure_source && !self.rewriter.security_controls {
                // Visible sources already expose the declared projection. Raw
                // sources still need their dimension formulas, even when this
                // query never evaluates a measure or requests grouping.
                let raw_sources = sources
                    .iter()
                    .filter(|(name, _)| {
                        self.rewriter.graph.get_model(name).is_some_and(|model| {
                            model
                                .metadata
                                .as_ref()
                                .and_then(|metadata| metadata.get("sqlctx_measure_view"))
                                .is_some_and(|declaration| {
                                    declaration["visible_source_sql"].as_str().is_none()
                                })
                        })
                    })
                    .cloned()
                    .collect::<Vec<_>>();
                if !raw_sources.is_empty() {
                    self.expand_dimensions(
                        &mut select,
                        &raw_sources,
                        single,
                        &scope_calls,
                        &output_aliases,
                    )?;
                }
                if let Some(from) = &mut select.from {
                    for source in &mut from.expressions {
                        self.source(source)?;
                    }
                }
                for join in &mut select.joins {
                    self.source(&mut join.this)?;
                }
                self.changed = true;
            }
            return Ok(select);
        }
        if sources.is_empty() {
            return Err(SqlctxError::YardstickBinding(
                "Yardstick query must reference a known semantic model in FROM/JOIN".into(),
            ));
        }
        // A mixed projection of computed measures has one requested grain.
        // Recompute a materialized aggregate beside its virtual sibling rather
        // than correlating raw rows on the aggregate's visible result column.
        // A projection of visible values alone took the row-preserving path above.
        for projection in &mut select.expressions {
            let field = match &*projection {
                Expression::Alias(alias) => &alias.this,
                field => field,
            };
            let Some(output) = output_identifier(field) else {
                continue;
            };
            let Some((source, _, name)) = self.resolve(field, &sources, false)? else {
                continue;
            };
            let model = self.rewriter.graph.get_model(&source).unwrap();
            let Some(materialized) = model.metadata.as_ref().and_then(|metadata| {
                metadata["sqlctx_measure_view"]["materialized_measures"].as_array()
            }) else {
                continue;
            };
            if !materialized.iter().any(|item| {
                item.as_str()
                    .is_some_and(|item| item.eq_ignore_ascii_case(&name))
            }) {
                continue;
            }
            let metric = model.get_metric(&name).unwrap();
            let formula = encode(&self.expression(metric.sql.as_deref().unwrap_or(&name))?)?;
            if has_scope_window(&formula) {
                continue;
            }
            let marker = self.register(Call {
                argument: field.clone(),
                modifiers: vec![],
                visible: false,
                decoration: None,
                window: None,
                output_name: None,
            });
            let replacement = self.expression(&marker)?;
            scope_calls.insert(marker);
            if let Expression::Alias(alias) = projection {
                alias.this = replacement;
            } else {
                *projection = Expression::Alias(Box::new(Alias::new(replacement, output)));
            }
        }
        // Match transport_security: Yardstick's independent evaluation contexts
        // cannot enter a request with semantic access or row-security controls.
        if self.rewriter.security_controls {
            return Err(SqlctxError::Security(
                "Yardstick SQL is not supported while semantic security controls are active".into(),
            ));
        }
        if scope_calls
            .iter()
            .any(|name| self.calls[name].window.is_some())
        {
            self.changed = true;
            return self.window_select(select, &sources, &scope_calls);
        }
        self.changed = true;
        self.bind_natural_joins(&mut select, &sources)?;
        let wildcard_source = single
            && self.source_dialect == DialectType::DuckDB
            && self.has_wildcard_source(&sources[0].0)?;
        let physical_column = |name: &str| {
            self.rewriter
                .wildcard_column
                .is_none_or(|lookup| lookup(&sources[0].0, name))
        };
        if wildcard_source {
            // Wildcard imports leave physical columns undeclared. In projection
            // expressions they take precedence over same-named output aliases.
            // Keep ORDER BY/HAVING aliases outside this qualification pass.
            let mut aliases = HashSet::new();
            for projection in &mut select.expressions {
                let mut expression = encode(&*projection)?;
                map_columns(&mut expression, &mut |node| {
                    if reference(&node).is_some_and(|(table, name)| {
                        table.is_none()
                            && !scope_calls.contains(&name)
                            && (!aliases.contains(&name.to_ascii_lowercase())
                                || physical_column(&name))
                    }) {
                        self.remap(node, &[], &sources[0].1, true)
                    } else {
                        Ok(node)
                    }
                })?;
                *projection = decode(expression)?;
                if let Expression::Alias(alias) = projection {
                    aliases.insert(alias.alias.name.to_ascii_lowercase());
                }
            }
        }
        self.expand_dimensions(&mut select, &sources, single, &scope_calls, &output_aliases)?;
        let contains_call = |expression: &Expression| -> Result<bool> {
            let mut found = false;
            map_columns(&mut encode(expression)?, &mut |node| {
                found |= reference(&node).is_some_and(|(_, name)| scope_calls.contains(&name));
                Ok(node)
            })?;
            Ok(found)
        };
        // DuckDB supports aliases in later SELECT expressions, but not when
        // the aliased expression contains the scalar subqueries used below.
        // Resolve these references before lowering, which also prevents ratio
        // expressions over measure aliases becoming grouping dimensions.
        let mut earlier_aliases: HashMap<String, Expression> = HashMap::new();
        for projection in &mut select.expressions {
            let mut value = encode(&*projection)?;
            map_columns(&mut value, &mut |node| {
                if let Some((None, name)) = reference(&node) {
                    let input_dimension = sources.iter().any(|(model, _)| {
                        self.rewriter
                            .graph
                            .get_model(model)
                            .is_some_and(|model| model.get_dimension(&name).is_some())
                    });
                    if !input_dimension {
                        if let Some(expression) = earlier_aliases.get(&name.to_ascii_lowercase()) {
                            return Ok(expression.clone());
                        }
                    }
                }
                Ok(node)
            })?;
            *projection = decode(value)?;
            if let Expression::Alias(alias) = projection {
                earlier_aliases.insert(alias.alias.name.to_ascii_lowercase(), alias.this.clone());
            }
        }
        let mut scalar_aggregate = false;
        if select.group_by.is_none()
            && select
                .expressions
                .iter()
                .any(|expr| contains_call(expr).unwrap_or(false))
        {
            let mut groups = Vec::new();
            for expression in &select.expressions {
                let expression = match expression {
                    Expression::Alias(alias) => &alias.this,
                    other => other,
                };
                if !contains_call(expression)?
                    && !has_scope_aggregate(&encode(expression)?)
                    && !matches!(
                        expression,
                        Expression::Literal(_) | Expression::Null(_) | Expression::Boolean(_)
                    )
                {
                    groups.extend(self.grouping_dimensions(expression, &sources)?);
                }
            }
            if groups.is_empty() {
                scalar_aggregate = true;
            } else {
                select.group_by = Some(GroupBy {
                    expressions: groups,
                    all: None,
                    totals: false,
                    comments: vec![],
                });
            }
        }
        if select
            .group_by
            .as_ref()
            .is_some_and(|group| group.all == Some(true))
            && !select
                .expressions
                .iter()
                .any(|projection| matches!(projection, Expression::Star(_)))
        {
            let mut groups = Vec::new();
            for projection in &select.expressions {
                let expression = match projection {
                    Expression::Alias(alias) => &alias.this,
                    other => other,
                };
                if !contains_call(expression)?
                    && !has_scope_aggregate(&encode(expression)?)
                    && !matches!(
                        expression,
                        Expression::Literal(_) | Expression::Null(_) | Expression::Boolean(_)
                    )
                {
                    groups.extend(self.grouping_dimensions(expression, &sources)?);
                }
            }
            if !groups.is_empty() {
                select.group_by = Some(GroupBy {
                    expressions: groups,
                    all: None,
                    totals: false,
                    comments: vec![],
                });
            }
        }
        if let Some(group) = &mut select.group_by {
            for expression in &mut group.expressions {
                *expression = map_group_items(expression.clone(), &mut |expression| {
                    let mut expression = expression;
                    if let Ok(index) = self.sql(&expression)?.parse::<usize>() {
                        if let Some(projection) = index
                            .checked_sub(1)
                            .and_then(|index| select.expressions.get(index))
                        {
                            expression = match projection {
                                Expression::Alias(alias) => alias.this.clone(),
                                other => other.clone(),
                            };
                        }
                    } else if let Some((None, name)) = reference(&expression) {
                        if let Some(Expression::Alias(alias)) = select.expressions.iter().find(|projection| matches!(projection, Expression::Alias(alias) if alias.alias.name == name)) {
                        expression = if wildcard_source && contains_call(&alias.this)? && physical_column(&name) {
                            // A wildcard input column wins over a measure alias
                            // with the same name, just as it does in SELECT.
                            self.remap(expression.clone(), &[], &sources[0].1, true)?
                        } else {
                            alias.this.clone()
                        };
                    }
                    }
                    Ok(expression)
                })?;
            }
        }
        let mut groups = select
            .group_by
            .as_ref()
            .map(|group| group.expressions.clone())
            .unwrap_or_default();
        let joined_outputs = self.joined_outputs(&select, &sources)?;
        if let Some(rhs) = &joined_outputs {
            // Resolve both halves of an equijoin the same way as its group
            // keys. CURRENT must recognize ON id=y as well as ON d.id=v.y.
            let right = membership::relation_alias(&select.joins[0].this);
            let qualify = |expression: &mut Expression, grouping: bool| -> Result<()> {
                let mut value = encode(&*expression)?;
                map_columns(&mut value, &mut |node| {
                    if let Some((None, name)) = reference(&node) {
                        let name = name.to_ascii_lowercase();
                        if rhs.contains(&name) {
                            if let Some(right) = &right {
                                return self.remap(node, &[], right, true);
                            }
                        } else if !grouping || !output_aliases.contains(&name) {
                            return self.remap(node, &[], &sources[0].1, true);
                        }
                    }
                    Ok(node)
                })?;
                *expression = decode(value)?;
                Ok(())
            };
            for group in &mut groups {
                qualify(group, true)?;
            }
            if let Some(on) = &mut select.joins[0].on {
                qualify(on, false)?;
            }
        }
        let mut context_aliases = HashMap::new();
        for projection in &mut select.expressions {
            if !matches!(
                projection,
                Expression::Alias(_)
                    | Expression::Column(_)
                    | Expression::Literal(_)
                    | Expression::Null(_)
                    | Expression::Boolean(_)
            ) && !contains_call(projection)?
            {
                let mut columns = false;
                map_columns(&mut encode(&*projection)?, &mut |node| {
                    columns = true;
                    Ok(node)
                })?;
                if columns {
                    let alias = format!("__ysdim_{}", context_aliases.len());
                    *projection = projection.clone().alias(alias);
                }
            }
            if let Expression::Alias(alias) = projection {
                if !contains_call(&alias.this)? {
                    context_aliases.insert(
                        self.signature(alias.this.clone())?,
                        alias.alias.name.clone(),
                    );
                }
            }
        }
        let mut having_calls = HashSet::new();
        if let Some(having) = &select.having {
            map_columns(&mut encode(&having.this)?, &mut |node| {
                if let Some((None, name)) = reference(&node) {
                    if scope_calls.contains(&name) {
                        having_calls.insert(name);
                    }
                }
                Ok(node)
            })?;
        }
        let no_aliases = HashMap::new();
        let mut replacements = HashMap::new();
        for name in &scope_calls {
            let call = &self.calls[name];
            let (model, alias, measure) = self
                .resolve(&call.argument, &sources, false)?
                .ok_or_else(|| {
                    SqlctxError::YardstickBinding(format!(
                        "Unknown Yardstick measure {}",
                        self.sql(&call.argument).unwrap_or_default()
                    ))
                })?;
            let mut correlated = false;
            let joined_visibility =
                self.joined_visibility(&select, &model, &alias, single, joined_outputs.is_some())?;
            let mut expression = self.measure(
                &model,
                &alias,
                &measure,
                call,
                &groups,
                select.where_clause.as_ref(),
                joined_visibility.as_ref(),
                single,
                if having_calls.contains(name) {
                    &no_aliases
                } else {
                    &context_aliases
                },
                &mut HashSet::new(),
                &mut correlated,
            )?;
            if scalar_aggregate && correlated {
                // Preserve Yardstick's maximum across correlated contexts,
                // including LIST values that MAX(subquery) cannot bind in 2.0.
                expression =
                    self.expression(&format!("LIST_MAX(LIST({}))", self.sql(&expression)?))?;
            }
            replacements.insert(name.clone(), expression);
        }
        self.label_measure_outputs(&mut select)?;
        let mut value = encode(&select)?;
        map_columns(&mut value, &mut |node| {
            if let Some((None, name)) = reference(&node) {
                if let Some(replacement) = replacements.get(&name) {
                    return Ok(replacement.clone());
                }
            }
            Ok(node)
        })?;
        select = decode(value)?;
        if scalar_aggregate {
            // DISTINCT drops the global aggregate row on an empty input.
            let parsed = parse_sql_with_dialect("SELECT 1 GROUP BY ()", DialectType::DuckDB)?;
            let Expression::Select(global) = &parsed[0] else {
                unreachable!()
            };
            select.group_by = global.group_by.clone();
        }
        let mut aliases = HashMap::new();
        for projection in &select.expressions {
            if let Expression::Alias(alias) = projection {
                // Only scalar-subquery aliases need substitution. Keeping
                // ordinary aliases avoids re-evaluating volatile values
                // such as random() in the ordering expression.
                if contains_kind(&encode(&alias.this)?, "select") {
                    aliases.insert(alias.alias.name.to_ascii_lowercase(), alias.this.clone());
                }
            }
        }
        let output_reference = |node: &Expression| {
            reference(node).and_then(|(qualifier, name)| {
                (qualifier.is_none()
                    || (alias_namespace
                        && qualifier
                            .as_deref()
                            .is_some_and(|qualifier| qualifier.eq_ignore_ascii_case("alias"))))
                .then(|| name.to_ascii_lowercase())
            })
        };
        if let Some(order) = &mut select.order_by {
            for ordered in &mut order.expressions {
                if output_reference(&ordered.this).is_some_and(|name| aliases.contains_key(&name)) {
                    continue;
                }
                let mut value = encode(&ordered.this)?;
                map_columns(&mut value, &mut |node| {
                    if let Some(name) = output_reference(&node) {
                        if let Some(expression) = aliases.get(&name) {
                            return Ok(expression.clone());
                        }
                    }
                    Ok(node)
                })?;
                ordered.this = decode(value)?;
            }
        }
        // Rewrite only current source relations; already-lowered nested queries
        // retain their independently bound contexts.
        if let Some(from) = &mut select.from {
            for source in &mut from.expressions {
                self.source(source)?;
            }
        }
        for join in &mut select.joins {
            self.source(&mut join.this)?;
        }
        self.materialize_facts(select, &sources)
    }

    /// Resolve unqualified keys only when the other side of a DuckDB join
    /// has a known projection. USING keys belong to the measure source too.
    fn joined_outputs(
        &self,
        select: &Select,
        sources: &[(String, String)],
    ) -> Result<Option<HashSet<String>>> {
        let ([(model, alias)], [join], Some(from)) =
            (sources, select.joins.as_slice(), select.from.as_ref())
        else {
            return Ok(None);
        };
        let [Expression::Table(source)] = from.expressions.as_slice() else {
            return Ok(None);
        };
        if self.source_dialect != DialectType::DuckDB
            || source.schema.is_some()
            || source.catalog.is_some()
            || source.name.name != *model
            || (!membership::natural(join.kind)
                && (!matches!(join.kind, JoinKind::Inner | JoinKind::Left)
                    || (join.on.is_none() && join.using.is_empty())))
            || !self
                .rewriter
                .graph
                .get_model(model)
                .and_then(|model| model.metadata.as_ref())
                .is_some_and(|metadata| {
                    metadata.get("yardstick").is_some()
                        && metadata.get("sqlctx_measure_view").is_none()
                })
        {
            return Ok(None);
        }
        let (rhs, aliases) = match &join.this {
            Expression::Table(table)
                if table.schema.is_none()
                    && table.catalog.is_none()
                    && table.column_aliases.is_empty() =>
            {
                if let Some(right) = self.rewriter.graph.get_model(&table.name.name) {
                    if !self.has_wildcard_source(&right.name)? {
                        return Ok(Some(
                            right
                                .dimensions
                                .iter()
                                .map(|field| field.name.to_ascii_lowercase())
                                .collect(),
                        ));
                    }
                }
                let Some(cte) = select
                    .with
                    .as_ref()
                    .filter(|with| !with.recursive)
                    .and_then(|with| {
                        with.ctes
                            .iter()
                            .find(|cte| cte.alias.name == table.name.name && cte.columns.is_empty())
                    })
                else {
                    return Ok(None);
                };
                (&cte.this, &cte.columns)
            }
            Expression::Subquery(query) if !query.lateral => (&query.this, &query.column_aliases),
            Expression::Values(values) => (&join.this, &values.column_aliases),
            _ => return Ok(None),
        };
        let mut outputs = HashSet::new();
        match rhs {
            Expression::Select(rhs) if aliases.is_empty() => {
                let mut correlated = false;
                map_columns(&mut encode(rhs)?, &mut |node| {
                    correlated |= reference(&node).is_some_and(|(table, _)| {
                        table
                            .as_ref()
                            .is_some_and(|name| name.eq_ignore_ascii_case(alias))
                    });
                    Ok(node)
                })?;
                if correlated {
                    return Ok(None);
                }
                for projection in &rhs.expressions {
                    let name = match projection {
                        Expression::Alias(column) => &column.alias.name,
                        Expression::Column(column) => &column.name.name,
                        _ => return Ok(None),
                    };
                    if name == "*" || !outputs.insert(name.to_ascii_lowercase()) {
                        return Ok(None);
                    }
                }
            }
            Expression::Values(_) if !aliases.is_empty() => {
                if rhs
                    .dfs()
                    .any(|node| matches!(node, Expression::Column(_) | Expression::Select(_)))
                {
                    return Ok(None);
                }
                for column in aliases {
                    if !outputs.insert(column.name.to_ascii_lowercase()) {
                        return Ok(None);
                    }
                }
            }
            _ => return Ok(None),
        }
        for key in &join.using {
            if !outputs.remove(&key.name.to_ascii_lowercase()) {
                return Ok(None);
            }
        }
        Ok(Some(outputs))
    }

    fn joined_visibility(
        &self,
        select: &Select,
        model_name: &str,
        alias: &str,
        single: bool,
        imported: bool,
    ) -> Result<Option<JoinedVisibility>> {
        let model = self.rewriter.graph.get_model(model_name).unwrap();
        if imported
            || (self.source_dialect == DialectType::DuckDB
                && (!single || membership::projected(model))
                && model.metadata.as_ref().is_some_and(|metadata| {
                    metadata.get("yardstick").is_some()
                        && metadata.get("sqlctx_measure_view").is_none()
                }))
        {
            let mut probe = Select::new();
            probe.from = select.from.clone();
            probe.joins = select.joins.clone();
            return Ok(Some(JoinedVisibility::Imported(Box::new(probe))));
        }
        if single
            || !model
                .metadata
                .as_ref()
                .is_some_and(|metadata| metadata.get("sqlctx_measure_view").is_some())
        {
            return Ok(None);
        }
        // Test the original joined row context for each measure input row.
        // EXISTS preserves duplicate source rows without multiplying them by
        // join matches. The native AST hook preserves the measure source via
        // outer joins and applies the eventual AT dimension exclusions.
        let mut visible = Select::new();
        visible.expressions = vec![self.expression("1")?];
        visible.from = select.from.clone();
        visible.joins = select.joins.clone();
        let mut predicates = vec![select
            .where_clause
            .as_ref()
            .map(|predicate| self.sql(&predicate.this))
            .transpose()?
            .unwrap_or_else(|| "TRUE".into())];
        for dimension in &model.dimensions {
            let mut outer = Expression::qualified_column(alias, &dimension.name);
            if let Expression::Column(column) = &mut outer {
                column.table = Some(Identifier::quoted(alias));
                column.name = Identifier::quoted(&dimension.name);
            }
            let inner = self.remap(
                self.expression(dimension.sql_expr())?,
                &[model_name, alias],
                "_inner",
                true,
            )?;
            predicates.push(format!(
                "({}) IS NOT DISTINCT FROM ({})",
                self.sql(&outer)?,
                self.sql(&inner)?
            ));
        }
        visible.where_clause = Some(Where {
            this: self.expression(
                &predicates
                    .iter()
                    .map(|predicate| format!("({predicate})"))
                    .collect::<Vec<_>>()
                    .join(" AND "),
            )?,
        });
        if let Some(from) = &mut visible.from {
            for relation in &mut from.expressions {
                self.source(relation)?;
            }
        }
        for join in &mut visible.joins {
            self.source(&mut join.this)?;
        }
        self.sql(&Expression::Select(Box::new(visible)))
            .map(JoinedVisibility::Native)
            .map(Some)
    }

    fn source(&self, source: &mut Expression) -> Result<()> {
        match source {
            Expression::JoinedTable(joined) => {
                self.source(&mut joined.left)?;
                for join in &mut joined.joins {
                    self.source(&mut join.this)?;
                }
                return Ok(());
            }
            Expression::Paren(paren) => return self.source(&mut paren.this),
            _ => {}
        }
        let Some((name, alias)) = table_name_and_alias(source) else {
            return Ok(());
        };
        let Some(model) = self.rewriter.graph.get_model(&name) else {
            return Ok(());
        };
        let visible_source = model
            .metadata
            .as_ref()
            .and_then(|metadata| metadata.get("sqlctx_measure_view"))
            .and_then(|metadata| metadata.get("visible_source_sql"))
            .and_then(Value::as_str)
            .or_else(|| model.metadata.as_ref()?["yardstick"]["visible_source_sql"].as_str());
        let source_sql = visible_source
            .or(model.sql.as_deref())
            .map(|sql| format!("({sql})"))
            .unwrap_or_else(|| model.table_name().to_owned());
        let alias = Identifier::quoted(alias.unwrap_or(name));
        let alias_sql = self.sql(&Expression::Identifier(alias))?;
        let parsed = parse_sql_with_dialect(
            &format!("SELECT * FROM {source_sql} AS {alias_sql}"),
            DialectType::DuckDB,
        )?;
        let Expression::Select(select) = &parsed[0] else {
            unreachable!()
        };
        *source = select.from.as_ref().unwrap().expressions[0].clone();
        Ok(())
    }

    fn table_function(&mut self, source: &mut Expression) -> Result<()> {
        match source {
            Expression::JoinedTable(joined) => {
                self.table_function(&mut joined.left)?;
                for join in &mut joined.joins {
                    self.table_function(&mut join.this)?;
                }
                return Ok(());
            }
            Expression::Paren(paren) => return self.table_function(&mut paren.this),
            _ => {}
        }
        if let Expression::Alias(alias) = source {
            return self.table_function(&mut alias.this);
        }
        let Expression::Function(function) = source else {
            return Ok(());
        };
        if !MEASURE_TABLE_FUNCTIONS
            .iter()
            .any(|name| function.name.eq_ignore_ascii_case(name))
        {
            return Ok(());
        }
        if self.rewriter.security_controls {
            return Err(SqlctxError::Security(
                "yardstick() is not supported while semantic security controls are active".into(),
            ));
        }
        let argument = match function.args.as_slice() {
            [argument] => argument,
            [argument, warnings]
                if !function.name.to_ascii_lowercase().ends_with("_scoped")
                    && matches!(
                        crate::core::literal(warnings),
                        Some(polyglot_sql::expressions::Literal::String(text)) if text.is_empty()
                    ) =>
            {
                argument
            }
            _ => return Err(invalid("yardstick() requires one literal SQL query")),
        };
        let sql = match crate::core::literal(argument) {
            Some(polyglot_sql::expressions::Literal::String(sql)) => sql.clone(),
            Some(polyglot_sql::expressions::Literal::DollarString(sql)) => {
                polyglot_sql::tokens::parse_dollar_string_token(sql).1
            }
            _ => return Err(invalid("yardstick() requires one literal SQL query")),
        };
        let mut validator = Lowerer {
            rewriter: self.rewriter,
            source_dialect: self.source_dialect,
            calls: HashMap::new(),
            reserved: HashSet::new(),
            changed: false,
        };
        let (normalized, _) = validator.normalize(&sql)?;
        let normalized = dialects::query(&normalized, self.source_dialect)?;
        let statements = parse_sql_with_dialect(&normalized, DialectType::DuckDB)?;
        if statements.len() != 1
            || !matches!(
                statements[0],
                Expression::Select(_)
                    | Expression::Union(_)
                    | Expression::Intersect(_)
                    | Expression::Except(_)
            )
        {
            return Err(invalid(
                "yardstick() requires a single read-only SELECT query",
            ));
        }
        let value = encode(&statements[0])?;
        if [
            "insert",
            "update",
            "delete",
            "create",
            "select_into",
            "command",
        ]
        .iter()
        .any(|kind| contains_kind(&value, kind))
        {
            return Err(invalid(
                "yardstick() requires a single read-only SELECT query",
            ));
        }
        let rewritten = self.rewriter.rewrite_with_output_dialect(
            &sql,
            self.source_dialect,
            DialectType::DuckDB,
        )?;
        *source = self.expression(&format!("({rewritten})"))?;
        self.changed = true;
        Ok(())
    }

    #[allow(clippy::too_many_arguments)]
    fn measure(
        &self,
        model_name: &str,
        alias: &str,
        name: &str,
        call: &Call,
        groups: &[Expression],
        outer_where: Option<&Where>,
        joined_visibility: Option<&JoinedVisibility>,
        single: bool,
        context_aliases: &HashMap<String, String>,
        visiting: &mut HashSet<String>,
        correlated: &mut bool,
    ) -> Result<Expression> {
        let model = self.rewriter.graph.get_model(model_name).unwrap();
        let public_name = model
            .metadata
            .as_ref()
            .and_then(|metadata| metadata.get("sqlctx_measure_view"))
            .and_then(|metadata| metadata.get("public_name"))
            .and_then(Value::as_str)
            .unwrap_or(model_name);
        let metric = model
            .get_metric(name)
            .ok_or_else(|| invalid(format!("Unknown measure '{name}'")))?;
        if !visiting.insert(name.to_owned()) {
            if model
                .metadata
                .as_ref()
                .is_some_and(|metadata| metadata.get("sqlctx_measure_view").is_some())
            {
                return Err(invalid(format!(
                    "Cyclic AS MEASURE declaration reference '{model_name}.{name}'"
                )));
            }
            return Err(invalid(format!(
                "Circular derived measure reference '{model_name}.{name}'"
            )));
        }
        let raw = substitute_model_alias(metric.sql_expr(), alias)?;
        let mut nested = Lowerer {
            rewriter: self.rewriter,
            source_dialect: self.source_dialect,
            calls: HashMap::new(),
            reserved: self.reserved.clone(),
            changed: false,
        };
        let mut expression =
            if metric.r#type == MetricType::Derived && raw.to_ascii_uppercase().contains(" AT") {
                let (sql, _) = nested.normalize(&raw)?;
                self.expression(&sql)?
            } else {
                self.expression(&raw)?
            };
        // SemanticInput normalizes a metric without an explicit aggregation to
        // Derived. Preserve the distinction between a formula of measures and
        // complete aggregate/window SQL supplied by the Yardstick adapter.
        let derived = metric.r#type == MetricType::Derived;
        let raw_aggregate = !derived || has_scope_aggregate(&encode(&expression)?);
        if raw_aggregate {
            // Bind physical inputs before injecting nested measures. Rebinding
            // those subqueries would capture their correlations to the caller.
            expression = self.remap(
                expression,
                &[model_name, alias, &format!("{model_name}_cte")],
                "_inner",
                true,
            )?;
        }
        if derived {
            let mut value = encode(&expression)?;
            map_columns_with_bindings(
                &mut value,
                &mut |node| {
                    if let Some((table, dependency)) = reference(&node) {
                        if let Some(local) = nested.calls.get(&dependency) {
                            if let Some((_, target)) = reference(&local.argument) {
                                let mut combined = call.clone();
                                combined.modifiers.extend(local.modifiers.clone());
                                return self.measure(
                                    model_name,
                                    alias,
                                    &target,
                                    &combined,
                                    groups,
                                    outer_where,
                                    joined_visibility,
                                    single,
                                    context_aliases,
                                    visiting,
                                    correlated,
                                );
                            }
                        }
                        if table.as_ref().is_none_or(|table| {
                            table.eq_ignore_ascii_case(model_name)
                                || table.eq_ignore_ascii_case(alias)
                                || (raw_aggregate && table == "_inner")
                        }) && model.get_metric(&dependency).is_some()
                        {
                            return self.measure(
                                model_name,
                                alias,
                                &dependency,
                                call,
                                groups,
                                outer_where,
                                joined_visibility,
                                single,
                                context_aliases,
                                visiting,
                                correlated,
                            );
                        }
                    }
                    Ok(node)
                },
                &HashSet::new(),
                true,
            )?;
            if !raw_aggregate {
                visiting.remove(name);
                return decode(value);
            }
            // A mixed formula still needs a fact-grain aggregate around
            // its raw terms. Nested measures already own their row scopes.
            expression = decode(value)?;
        }
        let declaration = model
            .metadata
            .as_ref()
            .and_then(|metadata| metadata.get("sqlctx_measure_view"));
        let materialized_source =
            declaration.and_then(|declaration| declaration["visible_source_sql"].as_str());
        let materialized_window = call.visible
            && call.modifiers.is_empty()
            && materialized_source.is_some()
            && declaration
                .and_then(|declaration| declaration["materialized_measures"].as_array())
                .is_some_and(|fields| {
                    fields.iter().any(|field| {
                        field
                            .as_str()
                            .is_some_and(|field| field.eq_ignore_ascii_case(name))
                    })
                })
            && has_scope_window(&encode(&expression)?);
        if materialized_window {
            // Plain AGGREGATE sums the view's materialized window values. AT
            // instead recomputes the defining window in its evaluation context.
            expression =
                self.expression(&format!("SUM(_inner.\"{}\")", name.replace('"', "\"\"")))?;
        }
        let expression_sql = self.sql(&expression)?;
        let mut aggregate = match &metric.agg {
            Some(crate::core::Aggregation::Expression) | None => expression_sql,
            Some(crate::core::Aggregation::Count)
                if metric.sql.is_none() || metric.sql.as_deref() == Some("*") =>
            {
                "COUNT(*)".into()
            }
            Some(crate::core::Aggregation::CountDistinct) => {
                format!("COUNT(DISTINCT {expression_sql})")
            }
            Some(aggregation) => format!("{}({expression_sql})", aggregation.as_sql()),
        };
        if let Some(decoration) = &call.decoration {
            self.require_native_measure_helpers("Decorated AGGREGATE")?;
            let mut arguments = vec![
                aggregate,
                decoration.clone(),
                model_name.to_owned(),
                alias.to_owned(),
            ];
            for dimension in &model.dimensions {
                arguments.push(dimension.name.clone());
                arguments.push(dimension.sql_expr().replace("{model}", "_inner"));
            }
            aggregate = format!(
                "__sqlctx_decorated_measure({})",
                arguments
                    .into_iter()
                    .map(|value| format!("'{}'", value.replace('\'', "''")))
                    .collect::<Vec<_>>()
                    .join(", ")
            );
        }
        let wildcard_source = single
            && self.source_dialect == DialectType::DuckDB
            && self.has_wildcard_source(model_name)?;
        let mut context = Vec::new();
        let mut joined_groups = Vec::new();
        for group in groups {
            let mut expanded = Vec::new();
            expand_groups(group, false, &mut expanded)?;
            for (group, optional) in expanded {
                let mut columns = Vec::new();
                map_columns(&mut encode(&group)?, &mut |node| {
                    if let Some(reference) = reference(&node) {
                        columns.push(reference);
                    }
                    Ok(node)
                })?;
                if columns.is_empty() {
                    continue;
                }
                let foreign = columns.iter().any(|(table, _)| {
                    table
                        .as_ref()
                        .is_some_and(|table| table != alias && table != model_name)
                });
                if let Some(JoinedVisibility::Imported(probe)) = joined_visibility {
                    if foreign
                        || membership::projected(model)
                        || columns.iter().all(|(owner, _)| owner.is_none())
                    {
                        if let Some(group) =
                            self.membership_group(probe, model, alias, group, optional)?
                        {
                            joined_groups.push(group);
                        }
                        continue;
                    }
                }
                if foreign
                    && columns
                        .iter()
                        .any(|(_, name)| model.get_dimension(name).is_none())
                {
                    continue;
                }
                if !single && columns.iter().all(|(table, _)| table.is_none()) {
                    continue;
                }
                let signature = self.signature(group.clone())?;
                let aliases = columns
                    .iter()
                    .filter_map(|(table, _)| table.as_deref())
                    .collect::<Vec<_>>();
                let inner = self.remap(group.clone(), &aliases, "_inner", single)?;
                let mut outer = self.remap(group, &[model_name], alias, single)?;
                // A subtotal omits this expression, rather than grouping its NULL values.
                // GROUPING must refer to the group expression, not its output alias.
                let grouping = optional.then(|| self.sql(&outer)).transpose()?;
                if context.iter().any(|(key, _, _, existing_grouping)| {
                    key == &signature && existing_grouping == &grouping
                }) {
                    continue;
                }
                if optional || wildcard_source {
                    // Correlate on the qualified group key itself: an output
                    // alias may shadow a physical column or follow the measure.
                    if reference(&outer).is_none() {
                        outer = self.expression(&format!("ANY_VALUE({})", self.sql(&outer)?))?;
                    }
                } else if let Some(output_alias) =
                    context_aliases.get(&signature).filter(|_| !optional)
                {
                    // SELECT * imports can expose physical grouping columns
                    // without declaring dimensions. An unqualified output
                    // alias with that same name would bind to the inner source
                    // and turn correlation into a tautology.
                    let unsafe_alias = columns
                        .iter()
                        .any(|(_, name)| name.eq_ignore_ascii_case(output_alias))
                        || model.dimensions.iter().any(|dimension| {
                            dimension.name.eq_ignore_ascii_case(output_alias)
                                && self
                                    .expression(dimension.sql_expr())
                                    .ok()
                                    .and_then(|expression| reference(&expression))
                                    .is_some_and(|(_, name)| {
                                        name.eq_ignore_ascii_case(output_alias)
                                    })
                        });
                    if !unsafe_alias {
                        outer = Expression::Identifier(Identifier::quoted(output_alias));
                    }
                }
                context.push((signature, self.sql(&inner)?, self.sql(&outer)?, grouping));
            }
        }
        let mut active = context.clone();
        let implicit_visible = call.visible && call.modifiers.is_empty();
        let mut ambient = HashMap::new();
        if let Some(predicate) = outer_where {
            self.fixed_context(
                &predicate.this,
                &model.name,
                alias,
                &HashMap::new(),
                &mut ambient,
            )?;
        }
        let mut filters: Vec<ContextFilter> = Vec::new();
        let mut set_predicates = std::collections::BTreeMap::<String, String>::new();
        let mut ambient_predicate = outer_where.map(|clause| clause.this.clone());
        let mut set_bindings: HashMap<String, (usize, Expression)> = HashMap::new();
        let mut set_errors = std::collections::BTreeMap::new();
        let mut visible = implicit_visible;
        let mut has_all = false;
        let mut has_global_all = false;
        let mut has_set = false;
        if implicit_visible && (outer_where.is_some() || joined_visibility.is_some()) {
            filters.push(ContextFilter {
                joined_visibility: joined_visibility.is_some(),
                predicate: self.remap(
                    outer_where
                        .map(|predicate| predicate.this.clone())
                        .unwrap_or(self.expression("TRUE")?),
                    &[model_name, alias],
                    "_inner",
                    single,
                )?,
                removed: HashSet::new(),
                position: 0,
                current_bindings: HashMap::new(),
            });
        }
        for (position, modifier) in call.modifiers.iter().enumerate() {
            let stream = tokens(modifier, self.source_dialect)?;
            let Some(head) = stream.first() else { continue };
            let body = modifier[head.span.end..].trim();

            let current = || -> Result<HashMap<String, Expression>> {
                let mut effective = ambient.clone();
                // CURRENT reads the most recently applied binding, whether it
                // came from SET, WHERE, or a later VISIBLE predicate.
                let mut candidates = Vec::new();
                for filter in &filters {
                    let mut fixed = HashMap::new();
                    self.fixed_context(
                        &filter.predicate,
                        &model.name,
                        alias,
                        &filter.current_bindings,
                        &mut fixed,
                    )?;
                    for (key, expr) in fixed {
                        if !filter.removed.contains(&key) {
                            candidates.push((filter.position, key, expr));
                        }
                    }
                }
                for (key, (position, expression)) in &set_bindings {
                    candidates.push((*position, key.clone(), expression.clone()));
                }
                candidates.sort_by_key(|(position, _, _)| *position);
                for (_, key, expression) in candidates {
                    effective.insert(key, expression);
                }
                if self.source_dialect == DialectType::DuckDB
                    && body.to_ascii_lowercase().contains("current")
                {
                    let mut predicates = Vec::new();
                    if filters.is_empty() {
                        if let Some(predicate) = &ambient_predicate {
                            predicates.push((
                                predicate.clone(),
                                set_predicates.keys().cloned().collect(),
                            ));
                        }
                    }
                    for filter in &filters {
                        predicates.push((
                            self.replace_current(
                                filter.predicate.clone(),
                                &filter.current_bindings,
                            )?,
                            filter.removed.clone(),
                        ));
                    }
                    self.current_choices(
                        model,
                        alias,
                        &predicates,
                        &set_predicates,
                        &mut effective,
                    )?;
                }
                // A surviving group fixes its key even when the WHERE
                // predicate admits several values across the whole query.
                let grouped = |outer: &str, grouping: Option<&str>| match grouping {
                    Some(key) => {
                        self.expression(&format!("CASE WHEN GROUPING({key}) = 0 THEN {outer} END"))
                    }
                    None => self.expression(outer),
                };
                for (key, _, outer, grouping) in &active {
                    effective.insert(key.clone(), grouped(outer, grouping.as_deref())?);
                }
                for group in &joined_groups {
                    let key = self.sql(&group.outer)?;
                    let value = if reference(&group.outer).is_some() {
                        key.clone()
                    } else {
                        format!("ANY_VALUE({key})")
                    };
                    effective.insert(
                        group.signature.clone(),
                        grouped(&value, group.optional.then_some(key.as_str()))?,
                    );
                }
                Ok(effective)
            };

            match head.text.to_ascii_uppercase().as_str() {
                "ALL" if body.is_empty() => {
                    has_all = true;
                    has_global_all = true;
                    active.clear();
                    joined_groups.clear();
                    set_predicates.clear();
                    set_bindings.clear();
                    set_errors.clear();
                    filters.clear();
                    ambient.clear();
                    ambient_predicate = None;
                    visible = false;
                }
                "ALL" => {
                    has_all = true;
                    for target in self.all_targets(body)? {
                        let target = self.validate_all_dimension(
                            model_name,
                            alias,
                            target,
                            groups,
                            context_aliases,
                        )?;
                        let key = self.signature(target)?;
                        active.retain(|(signature, _, _, _)| signature != &key);
                        joined_groups.retain(|group| group.signature != key);
                        set_predicates.remove(&key);
                        set_bindings.remove(&key);
                        set_errors.remove(&key);
                        ambient.remove(&key);
                        if let Some(predicate) = ambient_predicate.take() {
                            ambient_predicate = self
                                .project_at_filter(
                                    predicate,
                                    &HashSet::from([key.clone()]),
                                    &HashMap::new(),
                                )
                                .unwrap_or(None);
                        }
                        for filter in &mut filters {
                            filter.removed.insert(key.clone());
                        }
                    }
                }
                "VISIBLE" => {
                    visible = true;
                    if outer_where.is_some() || joined_visibility.is_some() {
                        filters.push(ContextFilter {
                            joined_visibility: joined_visibility.is_some(),
                            predicate: self.remap(
                                outer_where
                                    .map(|predicate| predicate.this.clone())
                                    .unwrap_or(self.expression("TRUE")?),
                                &[model_name, alias],
                                "_inner",
                                single,
                            )?,
                            removed: HashSet::new(),
                            position,
                            current_bindings: HashMap::new(),
                        });
                    }
                }
                "WHERE" => {
                    let (expression, bindings) = self.current(body, &current()?)?;
                    active.clear();
                    joined_groups.clear();
                    set_predicates.clear();
                    set_bindings.clear();
                    set_errors.clear();
                    filters.clear();
                    ambient.clear();
                    ambient_predicate = None;
                    visible = false;
                    // An explicit query alias in authored WHERE is an outer
                    // correlation. Only the model name and unqualified columns
                    // bind to the inner measure source; VISIBLE maps both aliases.
                    let predicate =
                        self.remap(expression, &[model_name, public_name], "_inner", single)?;
                    // CURRENT is a captured context value, not another input
                    // dimension. Keep it opaque until filter projection finishes.
                    filters.push(ContextFilter {
                        joined_visibility: false,
                        predicate,
                        removed: HashSet::new(),
                        position,
                        current_bindings: bindings,
                    });
                }
                "SET" => {
                    has_set = true;
                    let (direct, empty) = self.current(body, &HashMap::new())?;
                    let direct = self.replace_current(direct, &empty)?;
                    let mut binding_error = None;
                    if let Expression::Eq(eq) = direct {
                        let key = self.signature(eq.left.clone())?;
                        if let Some((_, dimension)) = reference(&eq.left) {
                            let mut self_reference = false;
                            map_columns(&mut encode(eq.right)?, &mut |node| {
                                self_reference |= self.signature(node.clone())? == key;
                                Ok(node)
                            })?;
                            if self_reference
                                && !context.iter().any(|(signature, _, _, _)| signature == &key)
                                && !joined_groups.iter().any(|group| group.signature == key)
                            {
                                binding_error = Some(format!(
                                    "AT ({modifier}) references {dimension}, but the query does not group by {dimension}. Add {dimension} to SELECT/GROUP BY or use a constant SET value."
                                ));
                            }
                        }
                    }

                    let (expression, bindings) = self.current(body, &current()?)?;
                    let key = match &expression {
                        Expression::Eq(eq) => self.signature(eq.left.clone())?,
                        Expression::In(set) => self.signature(set.this.clone())?,
                        _ => return Err(invalid(format!("Unsupported SET modifier: {modifier}"))),
                    };
                    active.retain(|(signature, _, _, _)| signature != &key);
                    joined_groups.retain(|group| group.signature != key);
                    set_bindings.remove(&key);
                    set_errors.remove(&key);
                    ambient.remove(&key);
                    for filter in &mut filters {
                        filter.removed.insert(key.clone());
                    }
                    if let Some(error) = binding_error {
                        set_errors.insert(key.clone(), error);
                    }
                    match expression {
                        Expression::Eq(eq) => {
                            let left = self.remap(eq.left, &[model_name, alias], "_inner", true)?;
                            let mut right = encode(eq.right)?;
                            map_columns(&mut right, &mut |node| {
                                if let Some((table, name)) = reference(&node) {
                                    if table.as_deref().is_none_or(|table| {
                                        table.eq_ignore_ascii_case(alias)
                                            || table.eq_ignore_ascii_case(model_name)
                                    }) {
                                        if let Some(dimension) = model
                                            .get_dimension(&name)
                                            .filter(|_| !membership::projected(model))
                                        {
                                            let expression = self.expression(
                                                &substitute_model_alias(
                                                    dimension.sql_expr(),
                                                    alias,
                                                )?,
                                            )?;
                                            return self.remap(
                                                expression,
                                                &[model_name, alias],
                                                alias,
                                                true,
                                            );
                                        }
                                    }
                                }
                                Ok(node)
                            })?;
                            let right = self.remap(decode(right)?, &[model_name], alias, single)?;
                            let right = self.replace_current(right, &bindings)?;
                            set_bindings.insert(key.clone(), (position, right.clone()));
                            set_predicates.insert(
                                key,
                                format!(
                                    "({}) IS NOT DISTINCT FROM ({})",
                                    self.sql(&left)?,
                                    self.sql(&right)?
                                ),
                            );
                        }
                        Expression::In(mut in_expr) => {
                            in_expr.this =
                                self.remap(in_expr.this, &[model_name, alias], "_inner", true)?;
                            let expression = self.remap(
                                Expression::In(in_expr),
                                &[model_name, alias],
                                "_inner",
                                single,
                            )?;
                            let expression = self.replace_current(expression, &bindings)?;
                            set_predicates.insert(key, self.sql(&expression)?);
                        }
                        _ => unreachable!(),
                    }
                }
                _ => return Err(invalid(format!("Unsupported AT modifier: {modifier}"))),
            }
        }
        // A later ALL, WHERE, or SET can discard an invalid self-reference.
        // Only bindings that survive the complete modifier chain must validate.
        if let Some(error) = set_errors.into_values().next() {
            return Err(SqlctxError::YardstickBinding(error));
        }
        let mut base = Vec::new();
        let mut projected_filters = Vec::new();
        let mut replayed = false;
        for filter in filters {
            if let Some(JoinedVisibility::Native(probe)) =
                joined_visibility.filter(|_| filter.joined_visibility)
            {
                if !filter.removed.is_empty()
                    && declaration.is_some_and(|declaration| {
                        declaration["wildcard_projection"].as_bool() == Some(true)
                    })
                {
                    return Err(invalid("AT (VISIBLE SET ...) across a join needs the measure view to list its columns instead of SELECT *"));
                }
                self.require_native_measure_helpers("Joined visible measure contexts")?;
                let mut removed = filter.removed.into_iter().collect::<Vec<_>>();
                removed.sort();
                let args = [alias, probe.as_str()]
                    .into_iter()
                    .chain(removed.iter().map(String::as_str))
                    .map(|value| format!("'{}'", value.replace('\'', "''")))
                    .collect::<Vec<_>>()
                    .join(", ");
                base.push(format!("__sqlctx_visible_join({args})"));
                continue;
            }
            let projected = self.project_at_filter(
                filter.predicate,
                &filter.removed,
                &filter.current_bindings,
            )?;
            if let Some(JoinedVisibility::Imported(probe)) =
                joined_visibility.filter(|_| filter.joined_visibility)
            {
                let predicate = projected
                    .map(|predicate| self.replace_current(predicate, &filter.current_bindings))
                    .transpose()?;
                base.push(self.membership(
                    probe,
                    model,
                    alias,
                    predicate,
                    &filter.removed,
                    &joined_groups,
                )?);
                replayed = true;
            } else if let Some(predicate) = projected {
                let predicate = self.replace_current(predicate, &filter.current_bindings)?;
                if membership::projected(model) {
                    projected_filters.push(self.sql(&predicate)?);
                } else {
                    base.push(self.sql(&predicate)?);
                }
            }
        }
        if membership::projected(model) {
            // WHERE and SET name visible dimensions. An expression such as
            // MAX(y) AS z must filter the view's groups before recovering
            // their facts. Give the probe its own alias so captured CURRENT
            // values still refer to the caller.
            projected_filters.extend(set_predicates.values().cloned());
            if !projected_filters.is_empty() {
                let mut name = "__ys_projection".to_owned();
                while self.reserved.contains(&name) {
                    name.push('_');
                }
                let sql = format!("({})", projected_filters.join(") AND ("));
                base.push(self.projected_membership(
                    model,
                    &name,
                    &[],
                    Some(self.expression(&sql)?),
                )?);
            }
            if !replayed && (!joined_groups.is_empty() || projected_filters.is_empty()) {
                base.push(self.projected_membership(model, alias, &joined_groups, None)?);
            }
        } else if !replayed {
            // ALL <key> and SET drop the joined visibility predicate but
            // retain independent group constraints on the measure source.
            for group in &joined_groups {
                let inner = self.remap(group.local.clone(), &[alias], "_inner", true)?;
                let outer = self.sql(&group.outer)?;
                active.push((
                    group.signature.clone(),
                    self.sql(&inner)?,
                    format!("ANY_VALUE({outer})"),
                    group.optional.then_some(outer),
                ));
            }
        }
        let no_replacements = std::collections::BTreeMap::new();
        // Like upstream, a global ALL is a deliberate reset of the visible
        // filters, even if a later clause adds an explicit replacement.
        let warning_modifier = if visible {
            None
        } else if has_all {
            Some("ALL")
        } else if has_set {
            Some("SET")
        } else {
            None
        };
        self.warn_dropped_filters(
            model,
            alias,
            name,
            outer_where,
            &active,
            if has_global_all { &[] } else { &base },
            if has_global_all {
                &no_replacements
            } else {
                &set_predicates
            },
            warning_modifier,
        )?;
        for filter in &metric.filters {
            let expression = self.expression(&filter.replace("{model}", "_inner"))?;
            let expression = self.remap(expression, &[model_name, alias], "_inner", single)?;
            base.push(self.sql(&expression)?);
        }
        let mut post = if membership::projected(model) {
            Vec::new()
        } else {
            set_predicates.into_values().collect::<Vec<_>>()
        };
        post.extend(active.into_iter().map(|(_, inner, outer, grouping)| {
            let equality = format!("({inner}) IS NOT DISTINCT FROM ({outer})");
            match grouping {
                Some(group) => format!("GROUPING({group}) = 1 OR ({equality})"),
                None => equality,
            }
        }));
        let source = materialized_source
            .filter(|_| materialized_window)
            .or_else(|| model.metadata.as_ref()?["yardstick"]["fact_source_sql"].as_str())
            .or(model.sql.as_deref())
            .map(|sql| format!("({sql})"))
            .unwrap_or_else(|| model.table_name().to_owned());
        let mut predicates = base.clone();
        predicates.extend(post.clone());
        // Projected restrictions moved into a membership subquery. Include
        // their original scope when detecting a scalar outer correlation.
        for predicate in predicates.iter().chain(&projected_filters) {
            *correlated |= crate::core::outer_semantic_column_references(predicate)?
                .iter()
                .any(|column| {
                    column
                        .model
                        .as_deref()
                        .is_some_and(|table| table != "_inner")
                });
        }
        let sql = if has_scope_window(&encode(&expression)?) {
            let message = name.replace('\'', "''");
            format!(
                "(SELECT CASE WHEN COUNT(*) = 0 THEN NULL WHEN COUNT(DISTINCT __ys_window_value) + MAX(CASE WHEN __ys_window_value IS NULL THEN 1 ELSE 0 END) = 1 THEN MIN(__ys_window_value) ELSE error('Window measure {message} returned multiple values for the evaluation context') END FROM (SELECT _inner.*, {aggregate} AS __ys_window_value FROM {source} AS _inner{}) AS _inner{})",
                predicate_clause(&base),
                predicate_clause(&post)
            )
        } else {
            format!(
                "(SELECT {aggregate} FROM {source} AS _inner{})",
                predicate_clause(&predicates)
            )
        };
        visiting.remove(name);
        self.expression(&sql)
    }

    #[allow(clippy::too_many_arguments)]
    fn warn_dropped_filters(
        &self,
        model: &crate::core::Model,
        alias: &str,
        name: &str,
        outer_where: Option<&Where>,
        active: &[(String, String, String, Option<String>)],
        where_predicates: &[String],
        set_predicates: &std::collections::BTreeMap<String, String>,
        warning_modifier: Option<&str>,
    ) -> Result<()> {
        let (Some(outer_where), Some(warning_modifier)) = (outer_where, warning_modifier) else {
            return Ok(());
        };
        let mut source_names = model
            .dimensions
            .iter()
            .map(|dimension| dimension.name.to_lowercase())
            .collect::<HashSet<_>>();
        for dimension in &model.dimensions {
            let expression =
                self.expression(&substitute_model_alias(dimension.sql_expr(), alias)?)?;
            map_columns(&mut encode(expression)?, &mut |node| {
                if let Some((_, name)) = reference(&node) {
                    source_names.insert(name.to_lowercase());
                }
                Ok(node)
            })?;
        }
        let source_columns = |expression: &Expression| -> Result<HashSet<String>> {
            let mut columns = HashSet::new();
            map_columns(&mut encode(expression)?, &mut |node| {
                if let Some((table, name)) = reference(&node) {
                    if source_names.contains(&name.to_lowercase())
                        && table.as_ref().is_none_or(|table| {
                            table.eq_ignore_ascii_case(alias)
                                || table.eq_ignore_ascii_case(&model.name)
                                || table.eq_ignore_ascii_case("_inner")
                        })
                    {
                        columns.insert(name.to_lowercase());
                    }
                }
                Ok(node)
            })?;
            Ok(columns)
        };
        let outer_columns = source_columns(&outer_where.this)?;
        if outer_columns.is_empty() {
            return Ok(());
        }
        let mut encoded = HashSet::new();
        for (_, inner, _, _) in active {
            let expression = self.expression(inner)?;
            if reference(&expression).is_some() {
                encoded.extend(source_columns(&expression)?);
            }
        }
        for predicate in where_predicates {
            encoded.extend(source_columns(&self.expression(predicate)?)?);
        }
        let mut outer_signatures = HashSet::new();
        self.collect_signatures(&encode(&outer_where.this)?, &mut outer_signatures)?;
        for predicate in set_predicates.values() {
            let expression = self.expression(predicate)?;
            let mut target = match expression {
                Expression::NullSafeEq(eq) | Expression::Eq(eq) => eq.left,
                Expression::In(in_expr) => in_expr.this,
                _ => continue,
            };
            while let Expression::Paren(paren) = target {
                target = paren.this;
            }
            if reference(&target).is_some()
                || outer_signatures.contains(&self.signature(target.clone())?)
            {
                encoded.extend(source_columns(&target)?);
            }
        }
        let mut dropped = outer_columns
            .difference(&encoded)
            .cloned()
            .collect::<Vec<_>>();
        dropped.sort();
        if !dropped.is_empty() {
            self.rewriter.warnings.borrow_mut().push(format!(
                "AT ({warning_modifier} ...) on AGGREGATE({name}) does not preserve outer WHERE filter(s) on ungrouped dimension(s): {}. Add the filter dimension(s) to SELECT/GROUP BY or use an explicit AT modifier that encodes the intended denominator.", dropped.join(", ")
            ));
        }
        Ok(())
    }

    fn collect_signatures(&self, value: &Value, signatures: &mut HashSet<String>) -> Result<()> {
        match value {
            Value::Object(fields) => {
                if fields.len() == 1
                    && (fields.contains_key("select") || fields.contains_key("subquery"))
                {
                    return Ok(());
                }
                if fields.len() == 1 {
                    if let Ok(expression) = decode::<Expression>(value.clone()) {
                        signatures.insert(self.signature(expression)?);
                    }
                }
                for child in fields.values() {
                    self.collect_signatures(child, signatures)?;
                }
            }
            Value::Array(children) => {
                for child in children {
                    self.collect_signatures(child, signatures)?;
                }
            }
            _ => {}
        }
        Ok(())
    }

    fn fixed_value(expression: &Expression, bindings: &HashMap<String, Expression>) -> bool {
        match expression {
            Expression::Literal(_) | Expression::Null(_) | Expression::Boolean(_) => true,
            Expression::Paren(paren) => Self::fixed_value(&paren.this, bindings),
            Expression::Cast(cast) | Expression::TryCast(cast) | Expression::SafeCast(cast) => {
                Self::fixed_value(&cast.this, bindings)
            }
            Expression::Neg(neg) => Self::fixed_value(&neg.this, bindings),
            Expression::Add(binary)
            | Expression::Sub(binary)
            | Expression::Mul(binary)
            | Expression::Div(binary)
            | Expression::Mod(binary) => {
                Self::fixed_value(&binary.left, bindings)
                    && Self::fixed_value(&binary.right, bindings)
            }
            _ => reference(expression).is_some_and(|(_, name)| bindings.contains_key(&name)),
        }
    }

    fn fixed_context(
        &self,
        expression: &Expression,
        model_name: &str,
        alias: &str,
        bindings: &HashMap<String, Expression>,
        fixed: &mut HashMap<String, Expression>,
    ) -> Result<()> {
        let belongs_to_source = |expr: &Expression| {
            let mut foreign = false;
            for node in expr.dfs() {
                if let Some((Some(table), _)) = reference(node) {
                    if !table.eq_ignore_ascii_case(model_name)
                        && !table.eq_ignore_ascii_case(alias)
                        && !table.eq_ignore_ascii_case("_inner")
                    {
                        foreign = true;
                        break;
                    }
                }
            }
            !foreign
        };
        match expression {
            Expression::Paren(paren) => {
                self.fixed_context(&paren.this, model_name, alias, bindings, fixed)?
            }
            Expression::And(and) => {
                self.fixed_context(&and.left, model_name, alias, bindings, fixed)?;
                self.fixed_context(&and.right, model_name, alias, bindings, fixed)?;
            }
            Expression::Eq(eq) => {
                if Self::fixed_value(&eq.right, bindings) && belongs_to_source(&eq.left) {
                    fixed.insert(
                        self.signature(eq.left.clone())?,
                        self.replace_current(eq.right.clone(), bindings)?,
                    );
                }
                if Self::fixed_value(&eq.left, bindings) && belongs_to_source(&eq.right) {
                    fixed.insert(
                        self.signature(eq.right.clone())?,
                        self.replace_current(eq.left.clone(), bindings)?,
                    );
                }
            }
            _ => {}
        }
        Ok(())
    }

    fn current(
        &self,
        sql: &str,
        context: &HashMap<String, Expression>,
    ) -> Result<(Expression, HashMap<String, Expression>)> {
        let stream = tokens(sql, self.source_dialect)?;
        let mut output = String::new();
        let mut bindings = HashMap::new();
        let mut cursor = 0;
        let mut index = 0;
        while index + 1 < stream.len() {
            // A nested query owns its own CURRENT namespace, including a
            // caller-defined current() macro. Only the containing AT expression
            // can capture its evaluation context.
            if stream[index].token_type == TokenType::LParen
                && matches!(
                    stream[index + 1].token_type,
                    TokenType::Select | TokenType::From | TokenType::Values | TokenType::With
                )
            {
                index = matching(&stream, index)? + 1;
                continue;
            }
            if !(matches!(
                stream[index].token_type,
                TokenType::Current | TokenType::Var
            ) || (matches!(
                stream[index].token_type,
                TokenType::Identifier | TokenType::QuotedIdentifier
            ) && stream[index + 1].token_type == TokenType::LParen))
                || !stream[index].text.eq_ignore_ascii_case("CURRENT")
            {
                index += 1;
                continue;
            }
            let start = index + 1;
            let mut end = start;
            let parenthesized = stream[start].token_type == TokenType::LParen;
            if parenthesized {
                end = matching(&stream, start)?;
            } else if stream
                .get(start + 1)
                .is_some_and(|token| token.token_type == TokenType::LParen)
            {
                end = matching(&stream, start + 1)?;
            } else {
                while stream
                    .get(end + 1)
                    .is_some_and(|token| token.token_type == TokenType::Dot)
                    && end + 2 < stream.len()
                {
                    end += 2;
                }
            }
            let target = if parenthesized {
                &sql[stream[start].span.end..stream[end].span.start]
            } else {
                &sql[stream[start].span.start..stream[end].span.end]
            };
            output.push_str(&sql[cursor..stream[index].span.start]);
            let key = self.signature(self.authored_expression(target)?)?;
            let placeholder = (bindings.len()..)
                .map(|n| format!("__ys_at_current_{n}"))
                .find(|name| {
                    !bindings.contains_key(name)
                        && !stream
                            .iter()
                            .any(|token| token.text.eq_ignore_ascii_case(name))
                })
                .expect("unbounded placeholder iterator");
            output.push_str(&placeholder);
            let value = context
                .get(&key)
                .cloned()
                .map(Ok)
                .unwrap_or_else(|| self.expression("NULL"))?;
            bindings.insert(placeholder, value);
            cursor = stream[end].span.end;
            index = end + 1;
        }
        output.push_str(&sql[cursor..]);
        // Modifier text is outside the enclosing SELECT AST. Lower its own
        // subqueries before context remapping, otherwise decorated AGGREGATE
        // calls reach DuckDB as its unrelated scalar list function.
        let expression = if stream
            .iter()
            .any(|token| token.token_type == TokenType::Select)
        {
            let mut nested = Lowerer {
                rewriter: self.rewriter,
                source_dialect: self.source_dialect,
                calls: self.calls.clone(),
                reserved: self.reserved.clone(),
                changed: false,
            };
            let (normalized, _) = nested.normalize(&output)?;
            let mut value = encode(nested.authored_expression(&normalized)?)?;
            nested.scopes(&mut value)?;
            decode(value)?
        } else {
            self.authored_expression(&output)?
        };
        Ok((expression, bindings))
    }

    fn replace_current(
        &self,
        expression: Expression,
        bindings: &HashMap<String, Expression>,
    ) -> Result<Expression> {
        let mut value = encode(&expression)?;
        map_columns(&mut value, &mut |node| {
            if let Some((_, name)) = reference(&node) {
                if let Some(bound) = bindings.get(&name) {
                    return Ok(bound.clone());
                }
            }
            Ok(node)
        })?;
        decode(value)
    }

    fn repeatable_at_filter(expression: &Expression) -> bool {
        // The offline semantic graph cannot prove the stability of unknown
        // functions or subqueries. Normalize only known repeatable operators.
        match expression {
            Expression::Column(_)
            | Expression::Literal(_)
            | Expression::Null(_)
            | Expression::Boolean(_) => true,
            Expression::And(binary)
            | Expression::Or(binary)
            | Expression::Eq(binary)
            | Expression::Neq(binary)
            | Expression::Lt(binary)
            | Expression::Lte(binary)
            | Expression::Gt(binary)
            | Expression::Gte(binary)
            | Expression::NullSafeEq(binary)
            | Expression::NullSafeNeq(binary) => {
                Self::repeatable_at_filter(&binary.left)
                    && Self::repeatable_at_filter(&binary.right)
            }
            Expression::Paren(paren) => Self::repeatable_at_filter(&paren.this),
            Expression::Not(unary) => Self::repeatable_at_filter(&unary.this),
            Expression::IsNull(is_null) => Self::repeatable_at_filter(&is_null.this),
            _ => false,
        }
    }

    fn normalize_at_filter(expression: Expression) -> Result<Expression> {
        use polyglot_sql::expressions::{BinaryOp, UnaryOp};

        fn and(left: Expression, right: Expression) -> Expression {
            Expression::And(Box::new(BinaryOp::new(left, right)))
        }
        fn or(left: Expression, right: Expression) -> Expression {
            Expression::Or(Box::new(BinaryOp::new(left, right)))
        }
        fn not(inner: Expression) -> Expression {
            Expression::Not(Box::new(UnaryOp::new(inner)))
        }
        fn conjuncts(expression: Expression, output: &mut Vec<Expression>) {
            match expression {
                Expression::And(binary) => {
                    conjuncts(binary.left, output);
                    conjuncts(binary.right, output);
                }
                Expression::Paren(paren) => conjuncts(paren.this, output),
                expression => output.push(expression),
            }
        }
        Ok(match expression {
            Expression::Paren(paren) => Self::normalize_at_filter(paren.this)?,
            Expression::Not(unary) => match Self::normalize_at_filter(unary.this)? {
                Expression::Or(binary) => and(
                    Self::normalize_at_filter(not(binary.left))?,
                    Self::normalize_at_filter(not(binary.right))?,
                ),
                Expression::And(binary) => or(
                    Self::normalize_at_filter(not(binary.left))?,
                    Self::normalize_at_filter(not(binary.right))?,
                ),
                Expression::Not(inner) => inner.this,
                inner => not(inner),
            },
            Expression::And(binary) => and(
                Self::normalize_at_filter(binary.left)?,
                Self::normalize_at_filter(binary.right)?,
            ),
            Expression::Or(binary) => {
                let left = Self::normalize_at_filter(binary.left)?;
                let right = Self::normalize_at_filter(binary.right)?;
                let mut left_terms = Vec::new();
                let mut right_terms = Vec::new();
                conjuncts(left.clone(), &mut left_terms);
                conjuncts(right.clone(), &mut right_terms);
                let mut common = Vec::new();
                left_terms.retain(|candidate| {
                    if Self::repeatable_at_filter(candidate) {
                        if let Some(index) = right_terms.iter().position(|term| term == candidate) {
                            common.push(candidate.clone());
                            right_terms.remove(index);
                            return false;
                        }
                    }
                    true
                });
                let Some(shared) = common.into_iter().reduce(and) else {
                    return Ok(or(left, right));
                };
                match (
                    left_terms.into_iter().reduce(and),
                    right_terms.into_iter().reduce(and),
                ) {
                    (Some(left), Some(right)) => and(shared, or(left, right)),
                    // (C AND P) OR C = C in SQL's three-valued logic.
                    _ => shared,
                }
            }
            expression => expression,
        })
    }

    fn project_at_filter(
        &self,
        expression: Expression,
        removed: &HashSet<String>,
        bindings: &HashMap<String, Expression>,
    ) -> Result<Option<Expression>> {
        if removed.is_empty() {
            return Ok(Some(expression));
        }
        let dependencies = |expression: &Expression| -> Result<(bool, bool)> {
            fn visit(
                lowerer: &Lowerer<'_, '_>,
                value: &Value,
                removed: &HashSet<String>,
                bindings: &HashMap<String, Expression>,
                dropped: &mut bool,
                retained: &mut bool,
            ) -> Result<()> {
                match value {
                    Value::Object(fields) => {
                        if fields.contains_key("select") || fields.contains_key("subquery") {
                            *retained = true;
                            return Ok(());
                        }
                        if let Ok(expression) = decode::<Expression>(value.clone()) {
                            if reference(&expression)
                                .is_some_and(|(_, name)| bindings.contains_key(&name))
                            {
                                return Ok(());
                            }
                            // Match the complete target before descending into its
                            // inputs: replacing YEAR(date) does not replace date.
                            if removed.contains(&lowerer.signature(expression.clone())?) {
                                let mut has_columns = false;
                                let mut own = true;
                                map_columns(&mut value.clone(), &mut |column| {
                                    if let Some((table, _)) = reference(&column) {
                                        has_columns = true;
                                        own &=
                                            table.as_deref().is_none_or(|table| table == "_inner");
                                    }
                                    Ok(column)
                                })?;
                                if has_columns && own {
                                    *dropped = true;
                                    return Ok(());
                                }
                            }
                            if reference(&expression).is_some() {
                                *retained = true;
                                return Ok(());
                            }
                        }
                        for child in fields.values() {
                            visit(lowerer, child, removed, bindings, dropped, retained)?;
                        }
                    }
                    Value::Array(children) => {
                        for child in children {
                            visit(lowerer, child, removed, bindings, dropped, retained)?;
                        }
                    }
                    _ => {}
                }
                Ok(())
            }
            let mut retained = false;
            let mut dropped = false;
            visit(
                self,
                &encode(expression)?,
                removed,
                bindings,
                &mut dropped,
                &mut retained,
            )?;
            Ok((dropped, retained))
        };
        let (dropped, _) = dependencies(&expression)?;
        if !dropped {
            return Ok(Some(expression)); // Preserve unrelated predicate shape and evaluation.
        }
        let expression = match expression {
            Expression::Paren(paren) => {
                return self.project_at_filter(paren.this, removed, bindings)
            }
            Expression::And(mut and) => {
                return match (
                    self.project_at_filter(and.left.clone(), removed, bindings)?,
                    self.project_at_filter(and.right.clone(), removed, bindings)?,
                ) {
                    (Some(left), Some(right)) => {
                        and.left = left;
                        and.right = right;
                        Ok(Some(Expression::And(and)))
                    }
                    (left, right) => Ok(left.or(right)),
                };
            }
            expression => expression,
        };
        let value = encode(&expression)?;
        let boolean_complex = contains_kind(&value, "and") || contains_kind(&value, "or");
        if boolean_complex && !Self::repeatable_at_filter(&expression) {
            return Err(SqlctxError::YardstickBinding(
                "AT dimension replacement cannot safely normalize a volatile or unproven predicate; use an explicit AT WHERE predicate".into(),
            ));
        }
        let normalized = Self::normalize_at_filter(expression)?;
        if matches!(normalized, Expression::And(_)) {
            return self.project_at_filter(normalized, removed, bindings);
        }
        match dependencies(&normalized)? {
            (true, true) => Err(SqlctxError::YardstickBinding(
                "mixed VISIBLE predicate: use an explicit AT context".into(),
            )),
            (true, false) => Ok(None),
            _ => Ok(Some(normalized)),
        }
    }

    fn all_targets(&self, sql: &str) -> Result<Vec<Expression>> {
        let stream = tokens(sql, self.source_dialect)?;
        // Space-separated targets are an extension. Arithmetic remains a single
        // ordinary SQL expression and is parsed without splitting it.
        if stream.iter().any(|token| {
            ["+", "-", "*", "/", "=", "AND", "OR"]
                .contains(&token.text.to_ascii_uppercase().as_str())
        }) {
            return Ok(vec![self.authored_expression(sql)?]);
        }
        let mut targets = Vec::new();
        let mut index = 0;
        while index < stream.len() {
            if stream[index].token_type == TokenType::Comma {
                index += 1;
                continue;
            }
            let start = index;
            if stream[index].token_type == TokenType::LParen {
                index = matching(&stream, index)?;
            } else if stream
                .get(index + 1)
                .is_some_and(|token| token.token_type == TokenType::LParen)
            {
                index = matching(&stream, index + 1)?;
            } else {
                while stream
                    .get(index + 1)
                    .is_some_and(|token| token.token_type == TokenType::Dot)
                    && index + 2 < stream.len()
                {
                    index += 2;
                }
            }
            targets.push(
                self.authored_expression(&sql[stream[start].span.start..stream[index].span.end])?,
            );
            index += 1;
        }
        Ok(targets)
    }
}

fn predicate_clause(predicates: &[String]) -> String {
    if predicates.is_empty() {
        String::new()
    } else {
        format!(
            " WHERE {}",
            predicates
                .iter()
                .map(|predicate| format!("({predicate})"))
                .collect::<Vec<_>>()
                .join(" AND ")
        )
    }
}

fn contains_kind(value: &Value, kind: &str) -> bool {
    match value {
        Value::Object(fields) => {
            fields.contains_key(kind) || fields.values().any(|child| contains_kind(child, kind))
        }
        Value::Array(children) => children.iter().any(|child| contains_kind(child, kind)),
        _ => false,
    }
}

fn aggregate_context(value: &Value) -> bool {
    // In addition to the shared aggregate registry, ordered-set and
    // window expressions require independent measure evaluation.
    const CONTEXT_EXPRESSIONS: &[&str] = &[
        "percentile_cont",
        "percentile_disc",
        "quantile",
        "within_group",
        "window",
        "window_function",
    ];
    crate::core::is_aggregate_ast_node(value)
        || value.as_object().is_some_and(|fields| {
            fields.len() == 1
                && fields
                    .keys()
                    .any(|key| CONTEXT_EXPRESSIONS.contains(&key.as_str()))
        })
}

// A nested measure may contain its own window, including the generated
// ROW_NUMBER used for fact identity. That window belongs to its own SELECT.
fn scope_contains(value: &Value, matches: fn(&Value) -> bool) -> bool {
    match value {
        Value::Object(fields) => {
            !fields.contains_key("select")
                && (matches(value) || fields.values().any(|child| scope_contains(child, matches)))
        }
        Value::Array(children) => children.iter().any(|child| scope_contains(child, matches)),
        _ => false,
    }
}

fn has_scope_window(value: &Value) -> bool {
    scope_contains(value, |node| {
        node.get("window").is_some() || node.get("window_function").is_some()
    })
}

fn has_scope_aggregate(value: &Value) -> bool {
    scope_contains(value, aggregate_context)
}

fn map_group_items(
    mut expression: Expression,
    callback: &mut impl FnMut(Expression) -> Result<Expression>,
) -> Result<Expression> {
    if let Expression::Function(function) = &mut expression {
        if ["ROLLUP", "CUBE", "GROUPING SETS"]
            .iter()
            .any(|name| function.name.eq_ignore_ascii_case(name))
        {
            for argument in &mut function.args {
                *argument = map_group_items(argument.clone(), callback)?;
            }
            return Ok(expression);
        }
    }
    let mut value = encode(&expression)?;
    if let Some(fields) = value.as_object_mut() {
        for kind in ["rollup", "cube", "grouping_sets", "tuple"] {
            if let Some(children) = fields
                .get_mut(kind)
                .and_then(|group| group.get_mut("expressions"))
                .and_then(Value::as_array_mut)
            {
                for child in children {
                    *child = encode(map_group_items(decode(child.clone())?, callback)?)?;
                }
                return decode(value);
            }
        }
    }
    callback(expression)
}

fn expand_groups(
    expression: &Expression,
    optional: bool,
    output: &mut Vec<(Expression, bool)>,
) -> Result<()> {
    // The pinned parser represents inline ROLLUP/CUBE as ordinary functions,
    // but WITH ROLLUP/CUBE as the typed variants handled below.
    if let Expression::Function(function) = expression {
        if ["ROLLUP", "CUBE", "GROUPING SETS"]
            .iter()
            .any(|name| function.name.eq_ignore_ascii_case(name))
        {
            for child in &function.args {
                expand_groups(child, true, output)?;
            }
            return Ok(());
        }
    }
    let value = encode(expression)?;
    let Some(fields) = value.as_object() else {
        return Ok(());
    };
    if let Some((kind, group)) = ["rollup", "cube", "grouping_sets", "tuple"]
        .into_iter()
        .find_map(|kind| fields.get(kind).map(|group| (kind, group)))
    {
        if let Some(children) = group.get("expressions").and_then(Value::as_array) {
            for child in children {
                expand_groups(&decode(child.clone())?, optional || kind != "tuple", output)?;
            }
            return Ok(());
        }
    }
    output.push((expression.clone(), optional));
    Ok(())
}

fn split_modifiers(sql: &str, dialect: DialectType) -> Result<Vec<String>> {
    let stream = tokens(sql, dialect)?;
    let mut starts = vec![0];
    let mut depth = 0;
    let head = |token: &Token| {
        matches!(
            token.token_type,
            TokenType::All | TokenType::Set | TokenType::Where
        ) || (token.token_type == TokenType::Var && token.text.eq_ignore_ascii_case("VISIBLE"))
    };
    for (index, token) in stream.iter().enumerate() {
        match token.token_type {
            TokenType::LParen => depth += 1,
            TokenType::RParen => depth -= 1,
            _ => {}
        }
        if index == 0 || depth != 0 || !head(token) {
            continue;
        }
        // VISIBLE is also a valid unquoted column name; it can only start a
        // context modifier at the end or just before the next modifier.
        if token.text.eq_ignore_ascii_case("VISIBLE") {
            let preceding = &stream[index - 1];
            if (!matches!(
                preceding.token_type,
                TokenType::String
                    | TokenType::DollarString
                    | TokenType::RawString
                    | TokenType::NationalString
                    | TokenType::EscapeString
                    | TokenType::TripleDoubleQuotedString
                    | TokenType::TripleSingleQuotedString
            ) && [
                ".", "=", "!=", "<>", "<", ">", "<=", ">=", "+", "-", "*", "/", "%", "AND", "OR",
                "NOT", "IS", "LIKE", "ILIKE", "WHERE", "SET",
            ]
            .iter()
            .any(|word| preceding.text.eq_ignore_ascii_case(word)))
                || !stream
                    .get(index + 1)
                    .is_none_or(|next| head(next) || next.token_type == TokenType::Eof)
            {
                continue;
            }
        }
        starts.push(token.span.start);
    }
    starts.push(sql.len());
    Ok(starts
        .windows(2)
        .map(|range| sql[range[0]..range[1]].trim().to_owned())
        .filter(|part| !part.is_empty())
        .collect())
}

impl Lowerer<'_, '_> {
    /// Unwrap plain `AGGREGATE(metric)` calls targeting non-Yardstick MODELs so
    /// the structured MODEL planner can apply rollups, segments, grains, and
    /// implicit relationship joins.
    fn unwrap_plain_model_aggregates(&self, statement: &Expression) -> Result<Option<String>> {
        if self.calls.is_empty()
            || !matches!(
                statement,
                Expression::Select(_)
                    | Expression::Union(_)
                    | Expression::Intersect(_)
                    | Expression::Except(_)
            )
        {
            return Ok(None);
        }
        for call in self.calls.values() {
            if !call.visible
                || !call.modifiers.is_empty()
                || call.decoration.is_some()
                || call.window.is_some()
                || reference(&call.argument).is_none()
            {
                return Ok(None);
            }
        }
        // Reject if any placeholder appears inside an aggregate, window, or filter.
        fn placeholder_wrapped(
            value: &Value,
            calls: &HashMap<String, Call>,
            in_wrapper: bool,
        ) -> bool {
            match value {
                Value::Object(fields) => {
                    if let Some((None, name)) = fields
                        .get("column")
                        .and_then(|_| decode::<Expression>(value.clone()).ok())
                        .and_then(|expr| reference(&expr))
                    {
                        if calls.contains_key(&name) {
                            return in_wrapper;
                        }
                    }
                    let wraps = in_wrapper
                        || fields.contains_key("window")
                        || fields.contains_key("filter")
                        || [
                            "sum",
                            "avg",
                            "count",
                            "min",
                            "max",
                            "array_agg",
                            "string_agg",
                            "stddev",
                            "variance",
                            "median",
                            "quantile",
                            "percentile_cont",
                            "percentile_disc",
                            "any_value",
                            "arg_min",
                            "arg_max",
                            "bit_and",
                            "bit_or",
                            "bit_xor",
                            "bool_and",
                            "bool_or",
                            "product",
                            "list",
                            "mode",
                        ]
                        .iter()
                        .any(|kind| fields.contains_key(*kind));
                    fields
                        .values()
                        .any(|child| placeholder_wrapped(child, calls, wraps))
                }
                Value::Array(items) => items
                    .iter()
                    .any(|child| placeholder_wrapped(child, calls, in_wrapper)),
                _ => false,
            }
        }
        if placeholder_wrapped(&encode(statement)?, &self.calls, false) {
            return Ok(None);
        }
        let is_measure_model = |model: &crate::core::Model| {
            model.metadata.as_ref().is_some_and(|meta| {
                meta.get("yardstick").is_some() || meta.get("sqlctx_measure_view").is_some()
            })
        };
        let total_placeholders = statement
            .dfs()
            .filter(|node| {
                reference(node)
                    .is_some_and(|(table, name)| table.is_none() && self.calls.contains_key(&name))
            })
            .count();
        if total_placeholders == 0 {
            return Ok(None);
        }
        fn select_scope_placeholders(
            select: &Select,
            calls: &HashMap<String, Call>,
        ) -> Result<(Vec<String>, bool)> {
            let mut scope_placeholders = Vec::new();
            let mut outside_select_list = false;
            let mut collect_scope = |expr: &Expression, in_select_list: bool| -> Result<()> {
                let mut encoded = encode(expr)?;
                map_columns(&mut encoded, &mut |col| {
                    if let Some((None, name)) = reference(&col) {
                        if calls.contains_key(&name) {
                            scope_placeholders.push(name);
                            if !in_select_list {
                                outside_select_list = true;
                            }
                        }
                    }
                    Ok(col)
                })
            };
            for expr in &select.expressions {
                collect_scope(expr, true)?;
            }
            if let Some(where_clause) = &select.where_clause {
                collect_scope(&where_clause.this, false)?;
            }
            if let Some(having) = &select.having {
                collect_scope(&having.this, false)?;
            }
            if let Some(order) = &select.order_by {
                for item in &order.expressions {
                    collect_scope(&item.this, false)?;
                }
            }
            if let Some(group) = &select.group_by {
                for expr in &group.expressions {
                    collect_scope(expr, false)?;
                }
            }
            Ok((scope_placeholders, outside_select_list))
        }

        // Collect all CTE names lexically visible at each Select node.
        let mut eligible = true;
        let mut validated_placeholders = 0usize;
        let mut visited_selects: HashSet<*const Select> = HashSet::new();

        fn visit_node(
            lowerer: &Lowerer<'_, '_>,
            node: &Expression,
            ctes: &HashSet<String>,
            is_measure_model: &impl Fn(&crate::core::Model) -> bool,
            eligible: &mut bool,
            validated_placeholders: &mut usize,
            visited_selects: &mut HashSet<*const Select>,
        ) -> Result<()> {
            if !*eligible {
                return Ok(());
            }
            let with_clause = match node {
                Expression::Select(s) => s.with.as_ref(),
                Expression::Union(u) => u.with.as_ref(),
                Expression::Intersect(i) => i.with.as_ref(),
                Expression::Except(e) => e.with.as_ref(),
                _ => None,
            };
            let mut local_ctes = ctes.clone();
            if let Some(with) = with_clause {
                if with.recursive {
                    for cte in &with.ctes {
                        local_ctes.insert(cte.alias.name.to_ascii_lowercase());
                    }
                }
                for cte in &with.ctes {
                    visit_node(
                        lowerer,
                        &cte.this,
                        &local_ctes,
                        is_measure_model,
                        eligible,
                        validated_placeholders,
                        visited_selects,
                    )?;
                    local_ctes.insert(cte.alias.name.to_ascii_lowercase());
                }
            }
            match node {
                Expression::Union(u) => {
                    visit_node(
                        lowerer,
                        &u.left,
                        &local_ctes,
                        is_measure_model,
                        eligible,
                        validated_placeholders,
                        visited_selects,
                    )?;
                    visit_node(
                        lowerer,
                        &u.right,
                        &local_ctes,
                        is_measure_model,
                        eligible,
                        validated_placeholders,
                        visited_selects,
                    )?;
                    return Ok(());
                }
                Expression::Intersect(i) => {
                    visit_node(
                        lowerer,
                        &i.left,
                        &local_ctes,
                        is_measure_model,
                        eligible,
                        validated_placeholders,
                        visited_selects,
                    )?;
                    visit_node(
                        lowerer,
                        &i.right,
                        &local_ctes,
                        is_measure_model,
                        eligible,
                        validated_placeholders,
                        visited_selects,
                    )?;
                    return Ok(());
                }
                Expression::Except(e) => {
                    visit_node(
                        lowerer,
                        &e.left,
                        &local_ctes,
                        is_measure_model,
                        eligible,
                        validated_placeholders,
                        visited_selects,
                    )?;
                    visit_node(
                        lowerer,
                        &e.right,
                        &local_ctes,
                        is_measure_model,
                        eligible,
                        validated_placeholders,
                        visited_selects,
                    )?;
                    return Ok(());
                }
                Expression::Subquery(sub) => {
                    return visit_node(
                        lowerer,
                        &sub.this,
                        &local_ctes,
                        is_measure_model,
                        eligible,
                        validated_placeholders,
                        visited_selects,
                    );
                }
                Expression::Select(select) => {
                    if !visited_selects.insert(select.as_ref() as *const Select) {
                        return Ok(());
                    }
                    // Never unwrap if any Yardstick/measure view participates anywhere.
                    for leaf in lineage::relation_leaves(select) {
                        if let Expression::Table(table) = leaf {
                            let shadowed = table.schema.is_none()
                                && table.catalog.is_none()
                                && local_ctes.contains(&table.name.name.to_ascii_lowercase());
                            if !shadowed
                                && lowerer
                                    .rewriter
                                    .graph
                                    .get_model(&table.name.name)
                                    .is_some_and(is_measure_model)
                            {
                                *eligible = false;
                                return Ok(());
                            }
                        }
                    }
                    // Visit nested subqueries inside FROM/JOIN/expressions/clauses.
                    for leaf in lineage::relation_leaves(select) {
                        if let Expression::Subquery(sub) = leaf {
                            visit_node(
                                lowerer,
                                &sub.this,
                                &local_ctes,
                                is_measure_model,
                                eligible,
                                validated_placeholders,
                                visited_selects,
                            )?;
                        }
                    }
                    for expr in select
                        .expressions
                        .iter()
                        .chain(select.where_clause.iter().map(|w| &w.this))
                        .chain(select.having.iter().map(|h| &h.this))
                        .chain(select.qualify.iter().map(|q| &q.this))
                        .chain(
                            select
                                .order_by
                                .iter()
                                .flat_map(|o| o.expressions.iter().map(|item| &item.this)),
                        )
                        .chain(select.joins.iter().filter_map(|j| j.on.as_ref()))
                    {
                        for child in expr.dfs() {
                            if let Expression::Subquery(sub) = child {
                                visit_node(
                                    lowerer,
                                    &sub.this,
                                    &local_ctes,
                                    is_measure_model,
                                    eligible,
                                    validated_placeholders,
                                    visited_selects,
                                )?;
                            }
                        }
                    }
                    if !*eligible {
                        return Ok(());
                    }

                    let (scope_placeholders, outside_select_list) =
                        select_scope_placeholders(select, &lowerer.calls)?;
                    if scope_placeholders.is_empty() {
                        return Ok(());
                    }
                    if outside_select_list {
                        *eligible = false;
                        return Ok(());
                    }
                    // Verify SELECT shape is supported by compile_semantic_select.
                    let mut remainder = select.as_ref().clone();
                    remainder.with = None;
                    remainder.expressions.clear();
                    remainder.from = None;
                    remainder.joins.clear();
                    remainder.where_clause = None;
                    remainder.having = None;
                    remainder.group_by = None;
                    remainder.order_by = None;
                    remainder.limit = None;
                    remainder.offset = None;
                    remainder.distinct = false;
                    remainder.leading_comments.clear();
                    remainder.post_select_comments.clear();
                    if remainder != Select::new() || !select.joins.is_empty() {
                        *eligible = false;
                        return Ok(());
                    }
                    if let Some(group) = &select.group_by {
                        if group.all == Some(true) || group.totals {
                            *eligible = false;
                            return Ok(());
                        }
                        let encoded_group = encode(group)?;
                        if ["rollup", "cube", "grouping_sets"]
                            .iter()
                            .any(|kind| contains_kind(&encoded_group, kind))
                        {
                            *eligible = false;
                            return Ok(());
                        }
                    }
                    let Some([Expression::Table(table)]) =
                        select.from.as_ref().map(|from| from.expressions.as_slice())
                    else {
                        *eligible = false;
                        return Ok(());
                    };
                    let qualified_table = table.schema.is_some() || table.catalog.is_some();
                    if qualified_table && !lowerer.rewriter.names_model(table) {
                        *eligible = false;
                        return Ok(());
                    }
                    let from_name = table.name.name.clone();
                    if !qualified_table && local_ctes.contains(&from_name.to_ascii_lowercase()) {
                        *eligible = false;
                        return Ok(());
                    }
                    let virtual_metrics = from_name.eq_ignore_ascii_case("metrics");
                    if virtual_metrics && qualified_table {
                        *eligible = false;
                        return Ok(());
                    }
                    let from_alias = table
                        .alias
                        .as_ref()
                        .map(|a| a.name.clone())
                        .unwrap_or_else(|| from_name.clone());
                    let from_model = (!virtual_metrics)
                        .then(|| lowerer.rewriter.graph.get_model(&from_name))
                        .flatten();
                    if !virtual_metrics && from_model.is_none() {
                        *eligible = false;
                        return Ok(());
                    }
                    for placeholder in &scope_placeholders {
                        let Some((qualifier, metric_name)) =
                            reference(&lowerer.calls[placeholder].argument)
                        else {
                            *eligible = false;
                            return Ok(());
                        };
                        let resolved = match qualifier {
                            None => {
                                if let Some(model) = from_model {
                                    model.get_metric(&metric_name).is_some()
                                } else {
                                    lowerer.rewriter.graph.get_metric(&metric_name).is_some()
                                }
                            }
                            Some(q) => {
                                if let Some(model) = from_model.filter(|_| {
                                    q.eq_ignore_ascii_case(&from_alias)
                                        || q.eq_ignore_ascii_case(&from_name)
                                }) {
                                    model.get_metric(&metric_name).is_some()
                                } else {
                                    lowerer.rewriter.graph.get_model(&q).is_some_and(|model| {
                                        !is_measure_model(model)
                                            && model.get_metric(&metric_name).is_some()
                                    })
                                }
                            }
                        };
                        if !resolved {
                            *eligible = false;
                            return Ok(());
                        }
                    }
                    *validated_placeholders += scope_placeholders.len();
                }
                _ => {}
            }
            Ok(())
        }

        visit_node(
            self,
            statement,
            &HashSet::new(),
            &is_measure_model,
            &mut eligible,
            &mut validated_placeholders,
            &mut visited_selects,
        )?;
        if !eligible || validated_placeholders != total_placeholders {
            return Ok(None);
        }
        // First expand GROUP BY ordinals on scopes that directly contain placeholders,
        // before placeholders are replaced, so traversal order cannot affect detection.
        let with_expanded_ordinals =
            polyglot_sql::traversal::transform_all(statement.clone(), &|node| {
                if let Expression::Select(mut select) = node {
                    if !select_scope_placeholders(&select, &self.calls)
                        .map(|(items, _)| items)
                        .unwrap_or_default()
                        .is_empty()
                    {
                        if let Some(group) = &mut select.group_by {
                            for expr in &mut group.expressions {
                                if let Some(polyglot_sql::expressions::Literal::Number(raw)) =
                                    crate::core::literal(expr)
                                {
                                    if let Ok(ordinal) = raw.parse::<usize>() {
                                        let star_before =
                                            ordinal >= 1
                                                && select.expressions.iter().take(ordinal).any(
                                                    |item| matches!(item, Expression::Star(_)),
                                                );
                                        if !star_before {
                                            if let Some(target) = ordinal
                                                .checked_sub(1)
                                                .and_then(|i| select.expressions.get(i))
                                            {
                                                let inner = match target {
                                                    Expression::Alias(alias) => &alias.this,
                                                    other => other,
                                                };
                                                *expr = inner.clone();
                                            }
                                        }
                                    }
                                }
                            }
                        }
                    }
                    return Ok(Expression::Select(select));
                }
                Ok(node)
            })
            .map_err(|error| invalid(error.to_string()))?;
        let unwrapped = polyglot_sql::traversal::transform_all(with_expanded_ordinals, &|node| {
            if let Some((None, name)) = reference(&node) {
                if let Some(call) = self.calls.get(&name) {
                    return Ok(call.argument.clone());
                }
            }
            Ok(node)
        })
        .map_err(|error| invalid(error.to_string()))?;
        self.sql(&unwrapped).map(Some)
    }
}

impl QueryRewriter<'_> {
    pub(super) fn rewrite_yardstick(
        &self,
        sql: &str,
        input: DialectType,
        output: DialectType,
    ) -> Result<Option<String>> {
        let mut lowerer = Lowerer {
            rewriter: self,
            source_dialect: input,
            calls: HashMap::new(),
            reserved: HashSet::new(),
            changed: false,
        };
        let renamed = membership::protect_input_alias(sql, input)?;
        let (normalized, semantic) = lowerer.normalize(&renamed)?;
        let has_table_function = tokens(sql, input)?.iter().any(|token| {
            MEASURE_TABLE_FUNCTIONS
                .iter()
                .any(|name| token.text.eq_ignore_ascii_case(name))
        });
        if lowerer.calls.is_empty()
            && !has_table_function
            && !self.graph.models().any(|model| {
                model
                    .metadata
                    .as_ref()
                    .is_some_and(|metadata| metadata.get("yardstick").is_some())
            })
        {
            if semantic {
                return self
                    .rewrite_with_output_dialect(&normalized, input, output)
                    .map(Some);
            }
            return Ok(None);
        }
        let normalized = dialects::query(&normalized, input)?;
        let mut statements = parse_sql_with_dialect(&normalized, DialectType::DuckDB)?;
        if statements.len() != 1 {
            return Err(invalid("Yardstick requires a single statement"));
        }
        if !has_table_function {
            if let Some(unwrapped) = lowerer.unwrap_plain_model_aggregates(&statements[0])? {
                return self
                    .rewrite_with_output_dialect(&unwrapped, DialectType::DuckDB, output)
                    .map(Some);
            }
        }
        let statement = lowerer.rename_payload_ctes(statements.remove(0))?;
        let mut value = encode(statement)?;
        lowerer.inline_identity_ctes(&mut value, &HashMap::new())?;
        lowerer.scopes(&mut value)?;
        if !lowerer.changed {
            if semantic {
                return self
                    .rewrite_with_output_dialect(&normalized, DialectType::DuckDB, output)
                    .map(Some);
            }
            return Ok(None);
        }
        dialects::emit(decode(value)?, DialectType::DuckDB, output).map(Some)
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::core::{Metric, Model, SemanticGraph};

    #[test]
    fn measure_query_functions_compile_inner_sql_without_a_measure_catalog() {
        let graph = SemanticGraph::new();
        let rewriter = QueryRewriter::new(&graph);
        for function in [
            "yardstick",
            "YARDSTICK_SCOPED",
            "sqlctx_query",
            "sqlctx_query_scoped",
        ] {
            let rewrite = |query: &str| {
                rewriter.rewrite_with_dialect(
                    &format!("SELECT answer FROM {function}('{query}')"),
                    DialectType::DuckDB,
                )
            };
            let sql = rewrite("SELECT 42 AS answer").unwrap();
            assert!(sql.contains("(SELECT 42 AS answer)"), "{sql}");
            let error = rewrite("DELETE FROM orders").unwrap_err();
            assert!(error.to_string().contains("read-only SELECT"), "{error}");
        }
    }

    #[test]
    fn wildcard_import_grouping_retains_outer_column_qualification() {
        let mut model = Model::new("orders_v", "id")
            .with_table("raw_orders")
            .with_metric(Metric::sum("revenue", "amount"));
        model.metadata = Some(serde_json::json!({"yardstick": {}}));
        let mut graph = SemanticGraph::new();
        graph.add_model(model).unwrap();
        for grouping in [
            "o.product",
            "ROLLUP(o.product)",
            "CUBE(o.product)",
            "GROUPING SETS ((o.product), ())",
        ] {
            let sql = QueryRewriter::new(&graph).rewrite(&format!("SELECT o.product, AGGREGATE(o.revenue) AS total FROM orders_v AS o GROUP BY {grouping}")).unwrap();
            assert!(
                sql.contains("(_inner.product) IS NOT DISTINCT FROM (o.product)"),
                "{sql}"
            );
            assert!(!sql.contains("IS NOT DISTINCT FROM (product)"), "{sql}");
            assert_eq!(
                sql.contains("GROUPING(o.product) = 1"),
                grouping != "o.product",
                "{sql}"
            );
        }
    }

    #[test]
    fn grouping_sets_keep_visible_filters_outside_grouping_guard() {
        let mut model = Model::new("orders_v", "id")
            .with_table("raw_orders")
            .with_metric(Metric::sum("revenue", "amount"));
        model.metadata = Some(serde_json::json!({"yardstick": {}}));
        let mut graph = SemanticGraph::new();
        graph.add_model(model).unwrap();
        let rewriter = QueryRewriter::new(&graph);
        for grouping in [
            "ROLLUP(o.product, o.year)",
            "CUBE(o.product, o.year)",
            "GROUPING SETS ((o.product), (o.year), ())",
        ] {
            let sql = rewriter.rewrite(&format!(
                "SELECT o.product, o.year, COUNT(*) AS c, AGGREGATE(o.revenue) AS vis, o.revenue AS plain FROM orders_v o WHERE o.customer <> 'Bob' GROUP BY {grouping}"
            )).unwrap();
            assert_eq!(sql.matches("GROUPING(o.product) = 1").count(), 2, "{sql}");
            assert_eq!(sql.matches("GROUPING(o.year) = 1").count(), 2, "{sql}");
            assert_eq!(sql.matches("_inner.customer <> 'Bob'").count(), 1, "{sql}");
            assert!(
                sql.contains("(_inner.product) IS NOT DISTINCT FROM (o.product)"),
                "{sql}"
            );
        }
    }

    #[test]
    fn optional_grouping_retains_relation_identity_and_ignores_output_aliases() {
        let mut model = Model::new("orders_v", "id")
            .with_table("raw_orders")
            .with_dimension(crate::core::Dimension::categorical("year"))
            .with_metric(Metric::count("orders"));
        model.metadata = Some(serde_json::json!({"yardstick": {}}));
        let mut graph = SemanticGraph::new();
        graph.add_model(model).unwrap();
        let rewriter = QueryRewriter::new(&graph);
        let sql = rewriter.rewrite(
            "SELECT o.year AS order_year, y.year AS joined_year, AGGREGATE(o.orders) FROM orders_v o JOIN (SELECT DISTINCT year FROM raw_orders) y ON o.year = y.year GROUP BY GROUPING SETS ((o.year), (y.year), ())"
        ).unwrap();
        for qualifier in ["o", "y"] {
            assert!(sql.contains(&format!("GROUPING({qualifier}.year) = 1 OR ((_inner.year) IS NOT DISTINCT FROM ({qualifier}.year))")), "{sql}");
        }
    }
    fn at_graph() -> SemanticGraph {
        let mut model = Model::new("orders_v", "id")
            .with_table("raw_orders")
            .with_dimension(crate::core::Dimension::categorical("year"))
            .with_dimension(crate::core::Dimension::categorical("region"))
            .with_metric(Metric::sum("revenue", "amount"));
        model.metadata = Some(serde_json::json!({"yardstick": {}}));
        let mut graph = SemanticGraph::new();
        graph.add_model(model).unwrap();
        graph
    }

    #[test]
    fn at_clauses_apply_outer_inward_but_parts_apply_in_written_order() {
        let graph = at_graph();
        let rewriter = QueryRewriter::new(&graph);
        let query = |modifier| {
            rewriter
                .rewrite(&format!(
                    "SELECT AGGREGATE(revenue) {modifier} FROM orders_v WHERE year=2023"
                ))
                .unwrap()
        };
        let compound = query("AT (WHERE region='N' VISIBLE)");
        assert!(compound.contains("_inner.region = 'N'"), "{compound}");
        assert!(compound.contains("_inner.year = 2023"), "{compound}");
        let chained = query("AT (WHERE region='N') AT (VISIBLE)");
        assert!(chained.contains("_inner.region = 'N'"), "{chained}");
        assert!(!chained.contains("_inner.year = 2023"), "{chained}");
        let reset_then_set = query("AT (ALL SET year=2024)");
        assert!(
            reset_then_set.contains("IS NOT DISTINCT FROM (2024)"),
            "{reset_then_set}"
        );
        let set_then_reset = query("AT (SET year=2024 ALL)");
        assert!(!set_then_reset.contains("2024"), "{set_then_reset}");
    }

    #[test]
    fn parenthesized_at_operands_match_unwrapped_evaluation() {
        let graph = at_graph();
        let rewriter = QueryRewriter::new(&graph);
        for (plain, wrapped) in [
            (
                "AGGREGATE(revenue) AT (ALL)",
                "(AGGREGATE(revenue)) AT (ALL)",
            ),
            ("revenue AT (VISIBLE)", "((revenue)) AT (VISIBLE)"),
            (
                "AGGREGATE(revenue) AT (ALL) AT (SET year=2024)",
                "((AGGREGATE(revenue)) AT (ALL)) AT (SET year=2024)",
            ),
        ] {
            let query = |expression| {
                rewriter
                    .rewrite(&format!(
                        "SELECT {expression} AS result FROM orders_v WHERE year=2023"
                    ))
                    .unwrap()
            };
            assert_eq!(query(plain), query(wrapped));
        }
    }

    #[test]
    fn order_expressions_prefer_output_alias_but_group_and_having_prefer_input() {
        let mut model = Model::new("orders_v", "id")
            .with_table("raw_orders")
            .with_dimension(crate::core::Dimension::categorical("year"))
            .with_dimension(crate::core::Dimension::categorical("amount"))
            .with_metric(Metric::sum("revenue", "amount"));
        model.metadata = Some(serde_json::json!({"yardstick": {}}));
        let mut graph = SemanticGraph::new();
        graph.add_model(model).unwrap();
        let sql = QueryRewriter::new(&graph).rewrite(
            "SELECT year, AGGREGATE(revenue) AS amount FROM orders_v GROUP BY year, amount HAVING amount=15 ORDER BY amount+1"
        ).unwrap();
        let Expression::Select(select) =
            &parse_sql_with_dialect(&sql, DialectType::DuckDB).unwrap()[0]
        else {
            panic!("expected SELECT: {sql}");
        };
        let order = polyglot_generate(
            &select.order_by.as_ref().unwrap().expressions[0].this,
            DialectType::DuckDB,
        )
        .unwrap();
        assert!(order.contains("SELECT SUM("), "{sql}");
        assert!(
            sql.contains("GROUP BY orders_v.year, orders_v.amount"),
            "{sql}"
        );
        assert!(sql.contains("HAVING orders_v.amount = 15"), "{sql}");
    }

    #[test]
    fn at_current_uses_prior_binding_and_filter_projection_is_ordered() {
        let graph = at_graph();
        let rewriter = QueryRewriter::new(&graph);
        let sql = rewriter.rewrite(
            "SELECT AGGREGATE(revenue) AT (WHERE year=2024 AND region='N' SET year=CURRENT year-1) FROM orders_v",
        ).unwrap();
        assert!(sql.contains("2024") && sql.contains(" - 1"), "{sql}");
        assert!(sql.contains("_inner.region = 'N'"), "{sql}");
        assert!(!sql.contains("_inner.year = 2024"), "{sql}");
        let serialized = rewriter.rewrite(
            "SELECT (AGGREGATE(revenue)) AT (WHERE year=2024 SET year=(\"current\"(year)-1)) FROM orders_v",
        ).unwrap();
        assert!(
            serialized.contains("2024") && serialized.contains(" - 1"),
            "{serialized}"
        );
        let mixed = rewriter.rewrite(
            "SELECT AGGREGATE(revenue) AT (VISIBLE SET year=2024) FROM orders_v WHERE year=2023 OR region='N'",
        ).unwrap_err();
        assert!(
            mixed.to_string().contains("mixed VISIBLE predicate"),
            "{mixed}"
        );
        for word in ["ALL", "SET", "WHERE", "VISIBLE", "CURRENT"] {
            let sql = rewriter
                .rewrite(&format!(
                    "SELECT AGGREGATE(revenue) AT (WHERE region='{word}') FROM orders_v"
                ))
                .unwrap();
            assert!(sql.contains(&format!("_inner.region = '{word}'")), "{sql}");
        }
    }

    #[test]
    fn context_signatures_preserve_literal_case_and_grouping_uses_input() {
        let graph = at_graph();
        let rewriter = QueryRewriter::new(&graph);
        let sql = rewriter.rewrite(
            "SELECT CASE WHEN region='US' THEN 1 ELSE 2 END, AGGREGATE(revenue) AT (ALL CASE WHEN region='us' THEN 1 ELSE 2 END) FROM orders_v"
        ).unwrap();
        assert!(sql.contains("_inner.region = 'US'"), "{sql}");
        let sql = rewriter.rewrite(
            "SELECT upper(region) AS region, AGGREGATE(revenue), GROUPING(region) FROM orders_v GROUP BY ROLLUP(region) ORDER BY GROUPING(region), region"
        ).unwrap();
        assert!(!sql.contains("GROUPING(UPPER("), "{sql}");
        assert!(!sql.contains("GROUPING(upper("), "{sql}");
        assert!(sql.contains("ORDER BY GROUPING(orders_v.region)"), "{sql}");
    }

    #[test]
    fn duckdb_integer_division_survives_native_serialization() {
        let graph = at_graph();
        let sql = QueryRewriter::new(&graph)
            .rewrite_with_output_dialect(
                "SELECT AGGREGATE(revenue) FROM orders_v WHERE year=(4045 // 2)",
                DialectType::DuckDB,
                DialectType::DuckDB,
            )
            .unwrap();
        assert!(sql.contains("4045 // 2"), "{sql}");
        assert!(sql.contains("_inner.year"), "{sql}");
    }

    #[test]
    fn native_public_name_in_at_where_recomputes_but_query_alias_correlates() {
        let mut model = Model::new("internal_key", "id")
            .with_table("raw_orders")
            .with_dimension(crate::core::Dimension::categorical("region"))
            .with_metric(Metric::sum("revenue", "amount"));
        model.metadata = Some(
            serde_json::json!({"yardstick": {}, "sqlctx_measure_view": {"public_name": "sales_v"}}),
        );
        let mut graph = SemanticGraph::new();
        graph.add_model(model).unwrap();
        let rewriter = QueryRewriter::new(&graph);
        let sql = rewriter.rewrite("SELECT s.region, AGGREGATE(revenue) AT (WHERE sales_v.region='US') FROM internal_key s").unwrap();
        assert!(sql.contains("_inner.region = 'US'"), "{sql}");
        let sql = rewriter
            .rewrite(
                "SELECT s.region, AGGREGATE(revenue) AT (WHERE s.region='US') FROM internal_key s",
            )
            .unwrap();
        assert!(sql.contains("s.region = 'US'"), "{sql}");
        assert!(!sql.contains("_inner.region = 'US'"), "{sql}");
    }

    #[test]
    fn current_proves_cast_constants_and_joined_model_dimensions_set_grain() {
        let graph = at_graph();
        let rewriter = QueryRewriter::new(&graph);
        let sql = rewriter.rewrite("SELECT AGGREGATE(revenue) AT (SET year=CURRENT(year)-1) FROM orders_v WHERE CAST(2023 AS BIGINT)=year").unwrap();
        assert!(
            sql.contains("CAST(2023 AS BIGINT)") && sql.contains(" - 1"),
            "{sql}"
        );
        let sql = rewriter.rewrite("SELECT year, AGGREGATE(revenue) AT (VISIBLE SET year=year-1) FROM orders_v JOIN (VALUES ('N')) regions(region) USING(region) WHERE year=2024").unwrap();
        assert!(sql.contains("GROUP BY orders_v.year"), "{sql}");
        assert!(sql.contains("orders_v.year - 1"), "{sql}");
    }

    #[test]
    fn authored_inner_alias_is_distinct_from_recomputation_scope() {
        let graph = at_graph();
        let output = "SELECT AGGREGATE(revenue) AS _inner FROM orders_v";
        assert_eq!(
            membership::protect_input_alias(output, DialectType::DuckDB).unwrap(),
            output
        );
        let sql =
            "SELECT _inner.year, AGGREGATE(_inner.revenue) FROM main._inner GROUP BY _inner.year";
        assert_eq!(
            membership::protect_input_alias(sql, DialectType::DuckDB).unwrap(),
            "SELECT __ys_outer.year, AGGREGATE(__ys_outer.revenue) FROM main._inner AS __ys_outer GROUP BY __ys_outer.year"
        );
        for suffix in ["_inner", "AS _inner ORDER BY _inner.year"] {
            let sql = QueryRewriter::new(&graph)
                .rewrite(&format!(
                    "SELECT _inner.year, AGGREGATE(_inner.revenue) FROM orders_v {suffix}"
                ))
                .unwrap();
            assert!(
                sql.contains("(_inner.year) IS NOT DISTINCT FROM (__ys_outer.year)"),
                "{sql}"
            );
        }
    }

    #[test]
    fn inner_alias_keeps_catalog_paths_and_unrelated_scopes() {
        let protect = |sql| membership::protect_input_alias(sql, DialectType::DuckDB).unwrap();
        assert_eq!(
            protect("SELECT AGGREGATE(o.revenue) FROM _inner.orders_v o JOIN orders_v AS _inner ON o.year = _inner.year"),
            "SELECT AGGREGATE(o.revenue) FROM _inner.orders_v o JOIN orders_v AS __ys_outer ON o.year = __ys_outer.year"
        );
        assert_eq!(
            protect("SELECT _inner.year, (SELECT MAX(v.x) FROM db.\"_inner\".facts v WHERE v.y=_inner.year) FROM orders_v _inner"),
            "SELECT __ys_outer.year, (SELECT MAX(v.x) FROM db.\"_inner\".facts v WHERE v.y=__ys_outer.year) FROM orders_v __ys_outer"
        );
        assert_eq!(
            protect("SELECT _inner.x FROM structs UNION ALL SELECT _inner.x FROM facts AS _inner"),
            "SELECT _inner.x FROM structs UNION ALL SELECT __ys_outer.x FROM facts AS __ys_outer"
        );
        assert_eq!(
            protect("SELECT _inner.x, (SELECT MAX(_inner.x) FROM facts AS _inner) FROM orders_v AS _inner"),
            "SELECT __ys_outer.x, (SELECT MAX(__ys_outer_1.x) FROM facts AS __ys_outer_1) FROM orders_v AS __ys_outer"
        );
        assert_eq!(
            protect("WITH q AS (SELECT _inner.x FROM structs) SELECT _inner.x FROM q AS _inner"),
            "WITH q AS (SELECT _inner.x FROM structs) SELECT __ys_outer.x FROM q AS __ys_outer"
        );
        assert_eq!(
            protect("SELECT _inner.rates.x, _inner.payload.x, EXTRACT(YEAR FROM _inner.t) FROM _inner.rates JOIN orders_v _inner ON _inner.t IS DISTINCT FROM _inner.x"),
            "SELECT _inner.rates.x, __ys_outer.payload.x, EXTRACT(YEAR FROM __ys_outer.t) FROM _inner.rates JOIN orders_v __ys_outer ON __ys_outer.t IS DISTINCT FROM __ys_outer.x"
        );
    }

    #[test]
    fn imported_join_with_literal_values_preserves_grain_and_visible_rows() {
        let graph = at_graph();
        let sql = QueryRewriter::new(&graph)
            .rewrite_with_dialect(
                "SELECT year, AGGREGATE(revenue) FROM orders_v o \
                 JOIN (VALUES ('N',1), ('S',0)) regions(region,keep) USING(region) \
                 WHERE keep=1 GROUP BY year",
                DialectType::DuckDB,
            )
            .unwrap();
        assert!(
            sql.contains("(_inner.year) IS NOT DISTINCT FROM (o.year)"),
            "{sql}"
        );
        assert!(sql.contains(r#" IN (SELECT "o".__ys_fact FROM"#), "{sql}");
        assert!(
            sql.contains(r#"ROW(TRUE, *COLUMNS("o".*)) AS __ys_fact, * FROM raw_orders"#),
            "{sql}"
        );
    }

    #[test]
    fn nested_queries_keep_their_own_current_function_namespace() {
        let graph = at_graph();
        let rewriter = QueryRewriter::new(&graph);
        for nested in [
            "(VALUES (current(year)))",
            "(SELECT current(year))",
            "(FROM (SELECT 2023 AS current) SELECT \"current\"(current))",
        ] {
            let sql = rewriter
                .rewrite_with_output_dialect(
                    &format!(
                        "SELECT year, AGGREGATE(revenue) AT (SET year={nested}) FROM orders_v"
                    ),
                    DialectType::DuckDB,
                    DialectType::DuckDB,
                )
                .unwrap();
            assert!(!sql.contains("__ys_at_current_"), "{sql}");
            assert!(sql.to_ascii_lowercase().contains("current("), "{sql}");
        }
    }

    #[test]
    fn order_alias_namespace_expands_only_subquery_aliases_in_current_scope() {
        let graph = at_graph();
        let rewriter = QueryRewriter::new(&graph);
        for expression in ["alias.total + 1", "total IN (SELECT total FROM allowed)"] {
            let sql = rewriter.rewrite(&format!("SELECT o.year, o.region, AGGREGATE(revenue) AT (ALL region) AS total FROM orders_v o ORDER BY {expression}, o.region, o.year")).unwrap();
            let order = sql.rsplit_once("ORDER BY ").unwrap().1;
            assert!(order.contains("SELECT SUM("), "{sql}");
            assert!(!order.contains("alias.total"), "{sql}");
        }
        let sql = rewriter.rewrite("SELECT random() AS r, year, AGGREGATE(revenue) AT (ALL year) AS total FROM orders_v ORDER BY r / total").unwrap();
        let order = sql.rsplit_once("ORDER BY ").unwrap().1;
        assert!(order.starts_with("r / "), "{sql}");
        assert!(!order.contains("RANDOM()"), "{sql}");
        let sql = rewriter.rewrite("SELECT o.year, AGGREGATE(revenue) AS total FROM orders_v o ORDER BY (SELECT total FROM allowed a WHERE a.year=o.year), o.year").unwrap();
        let order = sql.rsplit_once("ORDER BY ").unwrap().1;
        assert!(order.contains("SELECT total FROM allowed"), "{sql}");
        assert!(!order.contains("SUM("), "{sql}");
        let sql = rewriter.rewrite("SELECT alias.year, AGGREGATE(revenue) AS year FROM orders_v alias GROUP BY alias.year ORDER BY ANY_VALUE(alias.year)+1").unwrap();
        assert!(
            sql.rsplit_once("ORDER BY ")
                .unwrap()
                .1
                .contains("ANY_VALUE(alias.year)"),
            "{sql}"
        );
    }

    #[test]
    fn wildcard_join_visibility_cannot_release_one_dimension() {
        let mut model = Model::new("orders_v", "id")
            .with_table("raw_orders")
            .with_dimension(crate::core::Dimension::categorical("year"))
            .with_dimension(crate::core::Dimension::categorical("region"))
            .with_metric(Metric::sum("revenue", "amount"));
        model.metadata = Some(
            serde_json::json!({"yardstick": {}, "sqlctx_measure_view": {"wildcard_projection": true}}),
        );
        let mut graph = SemanticGraph::new();
        graph.add_model(model).unwrap();
        let error = QueryRewriter::new(&graph).rewrite("SELECT year, AGGREGATE(revenue) AT (VISIBLE SET year=year-1) FROM orders_v JOIN (SELECT 'North' AS region) r ON r.region=orders_v.region GROUP BY year").unwrap_err();
        assert!(
            error
                .to_string()
                .contains("needs the measure view to list its columns"),
            "{error}"
        );
    }

    #[test]
    fn native_measures_require_explicit_evaluation_even_for_additive_sums() {
        let mut revenue = Metric::new("revenue");
        revenue.sql = Some("SUM(amount)".into());
        revenue.agg = None;
        let mut average = Metric::new("average");
        average.sql = Some("AVG(amount)".into());
        average.agg = None;
        let mut model = Model::new("sales", "id")
            .with_table("orders")
            .with_dimension(crate::core::Dimension::categorical("region"))
            .with_metric(revenue)
            .with_metric(average);
        model.metadata = Some(serde_json::json!({"yardstick": {}, "sqlctx_measure_view": {}}));
        let mut graph = SemanticGraph::new();
        graph.add_model(model).unwrap();
        let rewriter = QueryRewriter::new(&graph);
        let sql = rewriter
            .rewrite("SELECT region, AGGREGATE(revenue) AS total FROM sales GROUP BY region")
            .unwrap();
        assert!(sql.contains("SELECT SUM(_inner.amount)"), "{sql}");
        assert!(!sql.contains("SUM((SELECT"), "{sql}");
        for expression in [
            "SUM(revenue)",
            "\"sum\"(revenue)",
            "SUM(average)",
            "AVG(revenue)",
            "\"avg\"(revenue)",
            "COUNT(revenue)",
            "SUM(DISTINCT revenue)",
            "SUM(revenue + 1)",
            "SUM(AGGREGATE(revenue))",
            "SUM(revenue) OVER ()",
            "SUM(revenue) FILTER (WHERE region='west')",
        ] {
            let error = rewriter
                .rewrite(&format!("SELECT {expression} FROM sales"))
                .unwrap_err();
            assert!(
                error
                    .to_string()
                    .contains("Cannot safely reaggregate measure"),
                "{expression}: {error}"
            );
            assert!(error.to_string().contains("AGGREGATE("), "{error}");
        }
    }

    #[test]
    fn joined_visible_predicates_preserve_row_context_and_pass_at_exclusions() {
        let mut model = Model::new("orders_v", "id")
            .with_table("raw_orders")
            .with_dimension(crate::core::Dimension::categorical("year"))
            .with_dimension(crate::core::Dimension::categorical("region"))
            .with_dimension(crate::core::Dimension::categorical("amount"))
            .with_metric(Metric::sum("revenue", "amount"));
        model.metadata = Some(serde_json::json!({"yardstick": {}, "sqlctx_measure_view": {}}));
        let mut graph = SemanticGraph::new();
        graph.add_model(model).unwrap();
        let rewriter = QueryRewriter::new(&graph).with_native_measure_helpers();
        let sql = rewriter.rewrite("SELECT year, AGGREGATE(revenue) FROM orders_v JOIN (SELECT region, AVG(amount) AS avg_amount FROM raw_orders GROUP BY region) av USING(region) WHERE amount>avg_amount").unwrap();
        assert!(
            sql.contains("__SQLCTX_VISIBLE_JOIN('orders_v', 'SELECT 1 FROM"),
            "{sql}"
        );
        assert!(
            sql.contains("IS NOT DISTINCT FROM (_inner.amount)"),
            "{sql}"
        );
        let sql = rewriter.rewrite("SELECT year, AGGREGATE(revenue) AT (VISIBLE SET year=year-1) FROM orders_v JOIN (VALUES ('N',1),('S',0)) regions(region,keep) USING(region) WHERE year=2024 AND keep=1").unwrap();
        assert!(sql.contains("__SQLCTX_VISIBLE_JOIN("), "{sql}");
        assert!(sql.contains(", 'year')"), "{sql}");
    }
    #[test]
    fn at_projection_separates_deterministic_predicates_but_not_volatile_disjunctions() {
        let graph = at_graph();
        let rewriter = QueryRewriter::new(&graph);
        let query = |predicate| {
            rewriter.rewrite(&format!(
                "SELECT year, AGGREGATE(revenue) AT (VISIBLE SET year=year-1) FROM orders_v WHERE {predicate} GROUP BY year"
            ))
        };
        for predicate in [
            "NOT (year<>2024 OR region<>'N')",
            "(year=2024 AND region='N') OR (year=2025 AND region='N')",
            "NOT (year<>2024 OR region IS DISTINCT FROM NULL)",
        ] {
            let sql = query(predicate).unwrap();
            assert!(sql.contains("_inner.region"), "{sql}");
            assert!(!sql.contains("_inner.year = 2024"), "{sql}");
        }
        let volatile = query(
            "(year=2024 AND random() > 0.5 AND region='N') OR (year=2025 AND random() > 0.5 AND region='N')",
        ).unwrap_err();
        assert!(
            volatile
                .to_string()
                .contains("volatile or unproven predicate"),
            "{volatile}"
        );
    }

    #[test]
    fn yardstick_malformed_syntax_and_repeated_semantic_do_not_panic_or_overflow() {
        let graph = at_graph();
        let rewriter = QueryRewriter::new(&graph);

        // Trailing AGGREGATE(m) OVER must return an error, not panic OOB
        assert!(rewriter
            .rewrite("SELECT AGGREGATE(revenue) OVER FROM orders_v")
            .is_err());

        // Chained AGGREGATE(a).AGGREGATE(b) must not panic on inverted slice
        let _ = rewriter.rewrite("SELECT AGGREGATE(revenue).AGGREGATE(revenue) FROM orders_v");

        // Deeply repeated SEMANTIC prefix must not stack overflow
        let repeated = format!(
            "{}SELECT year, AGGREGATE(revenue) FROM orders_v",
            "SEMANTIC ".repeat(5000)
        );
        let _ = rewriter.rewrite(&repeated);
    }

    #[test]
    fn yardstick_quotes_output_alias_and_model_alias_safely() {
        let graph = at_graph();
        let rewriter = QueryRewriter::new(&graph);
        let sql = rewriter
            .rewrite(
                r#"SELECT "a; DROP TABLE x --".year, AGGREGATE("a; DROP TABLE x --".revenue) AS "evil; DROP TABLE y --" FROM orders_v AS "a; DROP TABLE x --""#,
            )
            .unwrap();
        assert!(
            sql.contains(r#""evil; DROP TABLE y --""#),
            "output_alias must remain quoted: {sql}"
        );
        assert!(
            sql.contains(r#""a; DROP TABLE x --""#),
            "table alias must remain quoted: {sql}"
        );
    }
}
