//! OSSIE_SQL_2026 source expressions and portable function normalization.
//!
//! Warehouse SQL alternatives do not use this module. Unknown function calls
//! remain extensions, as requested by the expression-language proposal.

use polyglot_sql::expressions::{DateTimeField, ExtractFunc, Function, IntervalUnit};
use polyglot_sql::tokens::TokenType;
use polyglot_sql::{Dialect, DialectType, Error, Expression};

fn invalid(message: impl Into<String>) -> Error {
    Error::Generate(message.into())
}

/// Parse the portable source grammar independently from the execution target.
pub fn parse_portable_expression(sql: &str) -> Result<Expression, String> {
    // Enter expression grammar before tokens such as TRUNCATE can be mistaken
    // for statement keywords. The wrapper also prevents trailing SQL clauses.
    let prepared = ansi_value_frames(&prepare_source_literals(sql)?)?;
    let mut expressions = crate::semantic_input::dialects::parse_many(
        &format!("({prepared})"),
        DialectType::Snowflake,
    )
    .map_err(|error| error.to_string())?;
    if expressions.len() != 1 {
        return Err("OSSIE_SQL_2026 requires exactly one expression".into());
    }
    let expression = match expressions.remove(0) {
        Expression::Paren(parentheses) => parentheses.this,
        // Polyglot classifies an extra parenthesized scalar prefix (such as
        // ((a > 0) AND (a < 100))) as a Subquery wrapper. Unwrap only the
        // wrapper introduced above; actual query nodes remain forbidden by
        // validate_tree, including nested SELECTs.
        Expression::Subquery(parentheses)
            if parentheses.alias.is_none()
                && parentheses.column_aliases.is_empty()
                && parentheses.order_by.is_none()
                && parentheses.limit.is_none()
                && parentheses.offset.is_none()
                && parentheses.distribute_by.is_none()
                && parentheses.sort_by.is_none()
                && parentheses.cluster_by.is_none()
                && !parentheses.lateral
                && !parentheses.modifiers_inside =>
        {
            parentheses.this
        }
        expression => expression,
    };
    if matches!(
        expression,
        Expression::Alias(_) | Expression::Star(_) | Expression::Tuple(_)
    ) {
        return Err("OSSIE_SQL_2026 requires a scalar expression without an alias".into());
    }
    fn validate_tree(value: &serde_json::Value) -> Result<(), String> {
        // Validate the same complete tree that the lowering pass transforms.
        if let Ok(node) = serde_json::from_value::<Expression>(value.clone()) {
            validate_node(&node)?;
        }
        match value {
            serde_json::Value::Object(fields) => {
                for child in fields.values() {
                    validate_tree(child)?;
                }
            }
            serde_json::Value::Array(values) => {
                for child in values {
                    validate_tree(child)?;
                }
            }
            _ => {}
        }
        Ok(())
    }
    let value = serde_json::to_value(&expression).map_err(|error| error.to_string())?;
    validate_tree(&value)?;
    Ok(expression)
}

fn prepare_source_literals(sql: &str) -> Result<String, String> {
    // Polyglot recognizes TIMESTAMP_NTZ in CAST but not as a typed literal.
    // Rewrite only the lexer-confirmed type/literal pair, never quoted text.
    let tokens = Dialect::get(DialectType::Snowflake)
        .tokenize(sql)
        .map_err(|error| error.to_string())?;
    let offsets = sql
        .char_indices()
        .map(|(offset, _)| offset)
        .chain([sql.len()])
        .collect::<Vec<_>>();
    let mut prepared = sql.to_owned();
    for pair in tokens.windows(2).rev() {
        if pair[0].text.eq_ignore_ascii_case("TIMESTAMP_NTZ")
            && !matches!(
                pair[0].token_type,
                TokenType::String | TokenType::QuotedIdentifier
            )
            && pair[1].token_type == TokenType::String
        {
            let start = offsets[pair[0].span.start];
            let literal_start = offsets[pair[1].span.start];
            let end = offsets[pair[1].span.end];
            prepared.replace_range(
                start..end,
                &format!("CAST({} AS TIMESTAMP_NTZ)", &sql[literal_start..end]),
            );
        }
    }
    Ok(prepared)
}

/// Spell out ANSI default frames for FIRST_VALUE / LAST_VALUE / NTH_VALUE
/// before Snowflake's parser applies Snowflake's session defaults.
fn ansi_value_frames(sql: &str) -> Result<String, String> {
    let tokens = Dialect::get(DialectType::Snowflake)
        .tokenize(sql)
        .map_err(|error| error.to_string())?;
    let offsets = sql
        .char_indices()
        .map(|(offset, _)| offset)
        .chain([sql.len()])
        .collect::<Vec<_>>();
    let mut additions: Vec<(usize, &'static str)> = Vec::new();
    for (index, token) in tokens.iter().enumerate() {
        let upper = token.text.to_ascii_uppercase();
        if !matches!(upper.as_str(), "FIRST_VALUE" | "LAST_VALUE" | "NTH_VALUE")
            || matches!(
                token.token_type,
                TokenType::String | TokenType::QuotedIdentifier
            )
        {
            continue;
        }
        let mut cursor = index + 1;
        if cursor >= tokens.len() || tokens[cursor].token_type != TokenType::LParen {
            continue;
        }
        let mut depth: i32 = 0;
        while cursor < tokens.len() {
            if tokens[cursor].token_type == TokenType::LParen {
                depth += 1;
            } else if tokens[cursor].token_type == TokenType::RParen {
                depth -= 1;
            }
            cursor += 1;
            if depth == 0 {
                break;
            }
        }
        // Skip optional IGNORE NULLS / RESPECT NULLS modifier before OVER (...)
        if cursor + 1 < tokens.len()
            && (tokens[cursor].text.eq_ignore_ascii_case("IGNORE")
                || tokens[cursor].text.eq_ignore_ascii_case("RESPECT"))
            && tokens[cursor + 1].text.eq_ignore_ascii_case("NULLS")
        {
            cursor += 2;
        }
        if cursor + 1 >= tokens.len()
            || !tokens[cursor].text.eq_ignore_ascii_case("OVER")
            || tokens[cursor + 1].token_type != TokenType::LParen
        {
            continue;
        }
        cursor += 2;
        let mut depth: i32 = 1;
        let mut has_frame = false;
        let mut ordered = false;
        while cursor < tokens.len() && depth > 0 {
            let current = &tokens[cursor];
            if current.token_type == TokenType::LParen {
                depth += 1;
            } else if current.token_type == TokenType::RParen {
                depth -= 1;
            }
            if depth == 1 {
                let text_upper = current.text.to_ascii_uppercase();
                if matches!(text_upper.as_str(), "ROWS" | "RANGE" | "GROUPS") {
                    has_frame = true;
                }
                if current.token_type == TokenType::OrderBy
                    || text_upper == "ORDER"
                {
                    ordered = true;
                }
            }
            if depth == 0 && !has_frame {
                let frame = if ordered {
                    " RANGE BETWEEN UNBOUNDED PRECEDING AND CURRENT ROW"
                } else {
                    " ROWS BETWEEN UNBOUNDED PRECEDING AND UNBOUNDED FOLLOWING"
                };
                additions.push((offsets[current.span.start], frame));
            }
            cursor += 1;
        }
    }
    if additions.is_empty() {
        return Ok(sql.to_owned());
    }
    additions.sort_by(|a, b| b.0.cmp(&a.0));
    let mut out = sql.to_owned();
    for (position, frame) in additions {
        out.insert_str(position, frame);
    }
    Ok(out)
}

fn validate_filter_populations(
    arguments: &serde_json::Value,
    predicate: &serde_json::Value,
) -> Result<(), String> {
    fn datasets(value: &serde_json::Value, names: &mut std::collections::BTreeSet<String>) {
        if let Some(column) = value.get("column").filter(|node| node.is_object()) {
            if let Some(name) = column["table"]["name"].as_str() {
                names.insert(name.to_ascii_uppercase());
            }
        }
        match value {
            serde_json::Value::Object(fields) => {
                for child in fields.values() {
                    datasets(child, names);
                }
            }
            serde_json::Value::Array(values) => {
                for child in values {
                    datasets(child, names);
                }
            }
            _ => {}
        }
    }
    let mut inputs = std::collections::BTreeSet::new();
    let mut predicates = std::collections::BTreeSet::new();
    datasets(arguments, &mut inputs);
    datasets(predicate, &mut predicates);
    if predicates.len() > 1
        || (!inputs.is_empty() && !predicates.is_empty() && inputs != predicates)
    {
        return Err(
            "FILTER predicates must reference the same dataset as the aggregate inputs".into(),
        );
    }
    Ok(())
}

fn validate_node(node: &Expression) -> Result<(), String> {
    if let Expression::AggregateFunction(function) = node {
        if function.filter.is_some() {
            // The parser wraps any function followed by FILTER as an aggregate,
            // including known scalar functions. Recheck the unmodified call.
            let arguments = function
                .args
                .iter()
                .map(source_sql)
                .collect::<polyglot_sql::Result<Vec<_>>>()
                .map_err(|error| error.to_string())?
                .join(", ");
            let original = parse_source(&format!("{}({arguments})", function.name))
                .map_err(|error| error.to_string())?;
            if !crate::core::is_aggregate_ast_kind(&function.name.to_ascii_lowercase())
                && !matches!(
                    function.name.to_ascii_uppercase().as_str(),
                    "PERCENTILE_CONT" | "PERCENTILE_DISC" | "CORR" | "COVAR_POP" | "COVAR_SAMP"
                )
                && !crate::core::is_aggregate_ast_node(
                    &serde_json::to_value(original).map_err(|error| error.to_string())?,
                )
            {
                return Err("FILTER requires an aggregate expression".into());
            }
        }
    }
    if let Expression::Filter(filter) = node {
        let aggregate = serde_json::to_value(&filter.this).map_err(|error| error.to_string())?;
        let aggregate = aggregate
            .get("within_group")
            .and_then(|group| group.get("this"))
            .unwrap_or(&aggregate);
        if !crate::core::is_aggregate_ast_node(aggregate) {
            return Err("FILTER requires an aggregate expression".into());
        }
        validate_filter_populations(
            aggregate,
            &serde_json::to_value(&filter.expression).map_err(|error| error.to_string())?,
        )?;
    }
    let value = serde_json::to_value(node).map_err(|error| error.to_string())?;
    if crate::core::is_aggregate_ast_node(&value) {
        if let Some(aggregate) = value
            .as_object()
            .and_then(|fields| fields.values().next())
            .and_then(serde_json::Value::as_object)
        {
            if let Some(predicate) = aggregate.get("filter").filter(|value| !value.is_null()) {
                let mut inputs = aggregate.clone();
                inputs.remove("filter");
                validate_filter_populations(&serde_json::Value::Object(inputs), predicate)?;
            }
        }
    }

    if polyglot_sql::is_ddl(node)
        || matches!(
            node,
            Expression::Select(_)
                | Expression::Subquery(_)
                | Expression::Union(_)
                | Expression::Intersect(_)
                | Expression::Except(_)
                | Expression::Insert(_)
                | Expression::Update(_)
                | Expression::Delete(_)
                | Expression::Copy(_)
                | Expression::From(_)
                | Expression::Join(_)
                | Expression::Where(_)
                | Expression::GroupBy(_)
                | Expression::With(_)
                | Expression::Array(_)
                | Expression::ArrayFunc(_)
                | Expression::Subscript(_)
                | Expression::ArraySlice(_)
                | Expression::Command(_)
        )
    {
        return Err(
            "OSSIE_SQL_2026 expressions cannot contain queries, statements, or arrays".into(),
        );
    }
    if matches!(node, Expression::Dot(_)) {
        // Two-part field references are Column nodes with a table qualifier;
        // Dot is the parser's representation of additional path segments.
        return Err("OSSIE_SQL_2026 field references have at most two identifiers".into());
    }
    if let Expression::Identifier(identifier) = node {
        if identifier.name.chars().count() > 128 {
            return Err("OSSIE_SQL_2026 identifiers cannot exceed 128 characters".into());
        }
    }
    if let Expression::Column(column) = node {
        if column.name.name.chars().count() > 128
            || column
                .table
                .as_ref()
                .is_some_and(|name| name.name.chars().count() > 128)
        {
            return Err("OSSIE_SQL_2026 identifiers cannot exceed 128 characters".into());
        }
    }
    Ok(())
}

fn source_sql(expression: &Expression) -> polyglot_sql::Result<String> {
    Dialect::get(DialectType::Snowflake).generate(expression)
}

fn parse_one_guarded(sql: &str, dialect: DialectType) -> polyglot_sql::Result<Expression> {
    let mut expressions = crate::semantic_input::dialects::parse_many(sql, dialect)
        .map_err(|error| invalid(error.to_string()))?;
    if expressions.len() != 1 {
        return Err(invalid("Expected a single SQL expression"));
    }
    Ok(expressions.remove(0))
}

fn parse_source(sql: &str) -> polyglot_sql::Result<Expression> {
    parse_one_guarded(sql, DialectType::Snowflake)
}

fn extract(part: &str, value: Expression) -> polyglot_sql::Result<Expression> {
    let field = match part.to_uppercase().as_str() {
        "YEAR" => DateTimeField::Year,
        "QUARTER" => DateTimeField::Quarter,
        "MONTH" => DateTimeField::Month,
        "WEEK" => DateTimeField::Week,
        "DAY" => DateTimeField::Day,
        "DAYOFWEEK" => DateTimeField::DayOfWeek,
        "DAYOFYEAR" => DateTimeField::DayOfYear,
        "HOUR" => DateTimeField::Hour,
        "MINUTE" => DateTimeField::Minute,
        "SECOND" => DateTimeField::Second,
        "MILLISECOND" => DateTimeField::Millisecond,
        _ => {
            return Err(invalid(format!(
                "Unsupported OSSIE_SQL_2026 date part {part:?}"
            )))
        }
    };
    Ok(Expression::Extract(Box::new(ExtractFunc {
        this: value,
        field,
    })))
}

fn truncate_sql(value: &str, decimals: &str) -> String {
    // Preserve decimal literals instead of flooring an inexact POWER product.
    let quantum = match decimals.parse::<i32>() {
        Ok(places) if (1..=38).contains(&places) => {
            format!("0.{}1", "0".repeat((places - 1) as usize))
        }
        Ok(places) if (-38..=0).contains(&places) => format!("1{}", "0".repeat((-places) as usize)),
        _ => format!("POWER(10, -({decimals}))"),
    };
    format!("CASE WHEN ABS(ROUND({value}, {decimals})) > ABS({value}) THEN ROUND({value}, {decimals}) - SIGN({value}) * {quantum} ELSE ROUND({value}, {decimals}) END")
}

fn duckdb_date_add_ast(
    unit: &str,
    amount: Expression,
    value: Expression,
) -> polyglot_sql::Result<Expression> {
    use polyglot_sql::expressions::{BinaryOp, Paren};
    let unit = unit.trim_matches('\'').to_uppercase();
    if !matches!(
        unit.as_str(),
        "YEAR"
            | "QUARTER"
            | "MONTH"
            | "WEEK"
            | "DAY"
            | "HOUR"
            | "MINUTE"
            | "SECOND"
            | "MILLISECOND"
    ) {
        return Err(invalid(format!(
            "Unsupported OSSIE_SQL_2026 DATEADD unit {unit:?}"
        )));
    }
    // INTERVAL -1 MONTH is invalid DuckDB syntax. Multiplication handles
    // negative literals and arbitrary numeric expressions without ambiguity,
    // and direct AST construction avoids re-parsing child expressions.
    let interval_unit =
        polyglot_sql::parse_one(&format!("INTERVAL '1 {unit}'"), DialectType::DuckDB)?;
    let paren = |this: Expression| {
        Expression::Paren(Box::new(Paren {
            this,
            trailing_comments: vec![],
        }))
    };
    Ok(paren(Expression::Add(Box::new(BinaryOp::new(
        paren(value),
        Expression::Mul(Box::new(BinaryOp::new(paren(amount), interval_unit))),
    )))))
}

/// GoogleSQL has no aggregate FILTER clause. NULL-ignoring aggregates can
/// express the same row predicate inside their input without filtering the
/// relation or changing DISTINCT, window partitions, or empty-group behavior.
fn bigquery_filter(node: Expression) -> polyglot_sql::Result<Expression> {
    use serde_json::Value;
    let mut value = serde_json::to_value(&node).map_err(|error| invalid(error.to_string()))?;
    let predicate = if let Expression::Filter(filter) = &node {
        value = serde_json::to_value(&filter.this).map_err(|error| invalid(error.to_string()))?;
        Some(serde_json::to_value(&filter.expression).map_err(|error| invalid(error.to_string()))?)
    } else if crate::core::is_aggregate_ast_node(&value) {
        value
            .as_object_mut()
            .and_then(|fields| fields.values_mut().next())
            .and_then(Value::as_object_mut)
            .and_then(|aggregate| aggregate.remove("filter"))
            .filter(|predicate| !predicate.is_null())
    } else {
        None
    };
    let Some(predicate) = predicate else {
        return Ok(node);
    };
    let predicate = predicate
        .get("where")
        .and_then(|clause| clause.get("this"))
        .cloned()
        .unwrap_or(predicate);
    let (kind, aggregate) = value
        .as_object_mut()
        .and_then(|fields| fields.iter_mut().next())
        .ok_or_else(|| invalid("Invalid filtered aggregate"))?;
    let aggregate = aggregate
        .as_object_mut()
        .ok_or_else(|| invalid("Invalid aggregate arguments"))?;
    let name = if matches!(kind.as_str(), "aggregate_function" | "function") {
        aggregate
            .get("name")
            .and_then(Value::as_str)
            .unwrap_or("")
            .to_ascii_lowercase()
    } else {
        kind.to_string()
    };
    if !matches!(
        name.as_str(),
        "count"
            | "count_if"
            | "sum"
            | "avg"
            | "min"
            | "max"
            | "stddev"
            | "stddev_pop"
            | "stddev_samp"
            | "variance"
            | "var_pop"
            | "var_samp"
            | "logical_and"
            | "logical_or"
            | "bool_and"
            | "bool_or"
            | "corr"
            | "covar_pop"
            | "covar_samp"
            | "string_agg"
            | "any_value"
    ) {
        return Err(invalid(format!(
            "BigQuery FILTER on {name} requires query-level lowering"
        )));
    }
    aggregate.insert("filter".into(), Value::Null);
    if name == "count" && aggregate.get("star").and_then(Value::as_bool) == Some(true) {
        aggregate.insert("star".into(), Value::Bool(false));
        aggregate.insert(
            "this".into(),
            serde_json::to_value(Expression::number(1))
                .map_err(|error| invalid(error.to_string()))?,
        );
    }
    let condition: Expression =
        serde_json::from_value(predicate).map_err(|error| invalid(error.to_string()))?;
    let wrap_value = |slot: &mut Value| -> polyglot_sql::Result<()> {
        let input: Expression =
            serde_json::from_value(slot.clone()).map_err(|error| invalid(error.to_string()))?;
        *slot = serde_json::to_value(Expression::Case(Box::new(
            polyglot_sql::expressions::Case {
                operand: None,
                whens: vec![(condition.clone(), input)],
                else_: Some(Expression::null()),
                comments: vec![],
                inferred_type: None,
            },
        )))
        .map_err(|error| invalid(error.to_string()))?;
        Ok(())
    };
    let mut wrapped_any = false;
    if let Some(slot) = aggregate.get_mut("this").filter(|v| !v.is_null()) {
        wrap_value(slot)?;
        wrapped_any = true;
    }
    // Wrap secondary value input for binary statistical aggregates (CORR, COVAR_POP, COVAR_SAMP),
    // while leaving STRING_AGG's delimiter/separator expression untouched.
    if name != "string_agg" {
        if let Some(slot) = aggregate.get_mut("expression").filter(|v| !v.is_null()) {
            wrap_value(slot)?;
            wrapped_any = true;
        }
    }
    if let Some(args) = aggregate.get_mut("args").and_then(Value::as_array_mut) {
        let limit = if name == "string_agg" {
            args.len().min(1)
        } else {
            args.len()
        };
        for slot in args.iter_mut().take(limit) {
            if !slot.is_null() {
                wrap_value(slot)?;
                wrapped_any = true;
            }
        }
    }
    if !wrapped_any {
        return Err(invalid("Filtered aggregate has no value argument"));
    }
    serde_json::from_value(value).map_err(|error| invalid(error.to_string()))
}

// The converter revision defines an ISO week, independent of the warehouse's
// Sunday numbering and session settings. Earlier pins keep their own semantics.
fn iso_weekday(value: Expression, target: DialectType) -> polyglot_sql::Result<Expression> {
    match target {
        DialectType::DuckDB | DialectType::PostgreSQL => {
            Ok(Expression::Extract(Box::new(ExtractFunc {
                this: value,
                field: DateTimeField::Custom("ISODOW".into()),
            })))
        }
        DialectType::Snowflake | DialectType::ClickHouse => {
            Ok(Expression::Function(Box::new(Function::new(
                if target == DialectType::Snowflake {
                    "DAYOFWEEKISO"
                } else {
                    "toDayOfWeek"
                },
                vec![value],
            ))))
        }
        DialectType::Databricks => {
            let date = Dialect::get(target).generate(&value)?;
            parse_one_guarded(
                &format!(
                    "(UNIX_DATE(CAST({date} AS DATE)) - {} + 1)",
                    databricks_monday(&date)
                ),
                target,
            )
        }
        DialectType::BigQuery => {
            // Count from Monday. Unlike weekday numbers, this convention
            // also survives translation through the DuckDB intermediate.
            let date = Dialect::get(target).generate(&value)?;
            let sql = format!(
                "(DATE_DIFF(DATE({date}), DATE_TRUNC(DATE({date}), WEEK(MONDAY)), DAY) + 1)"
            );
            parse_one_guarded(&sql, target)
        }
        _ => Err(invalid("Unsupported ISO weekday target")),
    }
}

// Polyglot emits DATEDIFF(DAY, ...) and then binds DAY as a column.
// UNIX_DATE gives a calendar-day ordinal without that ambiguous argument.
fn databricks_monday(date: &str) -> String {
    format!("UNIX_DATE(CAST(DATE_TRUNC('week', {date}) AS DATE))")
}

fn iso_week_difference(
    start: &Expression,
    end: &Expression,
    target: DialectType,
) -> polyglot_sql::Result<Expression> {
    let dialect = Dialect::get(target);
    let date = |value: &Expression| -> polyglot_sql::Result<String> {
        let sql = dialect.generate(value)?;
        if matches!(value, Expression::Cast(cast) if cast.to == polyglot_sql::expressions::DataType::Date)
        {
            Ok(sql)
        } else {
            Ok(format!("CAST({sql} AS DATE)"))
        }
    };
    if target == DialectType::BigQuery {
        // Timestamp arguments select TIMESTAMP_DIFF, which has no WEEK
        // granularity. Convert both to dates before counting Mondays.
        return parse_one_guarded(
            &format!("DATE_DIFF({}, {}, WEEK(MONDAY))", date(end)?, date(start)?),
            target,
        );
    }
    let start = dialect.generate(start)?;
    let end = dialect.generate(end)?;
    let monday = |s: &str| format!("DATE_TRUNC('week', CAST({s} AS TIMESTAMP))");
    let sql = match target {
        DialectType::DuckDB => format!("DATE_DIFF('week', {}, {})", monday(&start), monday(&end)),
        DialectType::Databricks => format!("(({} - {}) / 7)", databricks_monday(&end), databricks_monday(&start)),
        DialectType::PostgreSQL => format!("(EXTRACT(DAY FROM ({} - {})) / 7)", monday(&end), monday(&start)),
        DialectType::Snowflake => format!("(DATEDIFF(day, DATEADD(day, 1 - DAYOFWEEKISO({start}), {start}), DATEADD(day, 1 - DAYOFWEEKISO({end}), {end})) / 7)"),
        DialectType::ClickHouse => format!("dateDiff('week', {start}, {end})"),
        _ => return Err(invalid("Unsupported ISO week target")),
    };
    parse_one_guarded(&sql, target)
}

// The query compilers use DuckDB as an intermediate dialect. Polyglot leaves
// DuckDB's quoted date units and ISODOW spelling in several other dialects.
// Apply the same calendar rules again at that last target boundary.
pub(crate) fn converter_output_dates(
    expression: Expression,
    target: DialectType,
) -> crate::Result<Expression> {
    use polyglot_sql::expressions::{DateDiffFunc, IntervalUnitSpec, Literal, Var};
    if !matches!(
        target,
        DialectType::BigQuery
            | DialectType::ClickHouse
            | DialectType::Databricks
            | DialectType::PostgreSQL
            | DialectType::Snowflake
    ) {
        return Ok(expression);
    }
    polyglot_sql::traversal::transform_all(expression, &|mut node| {
        // Native inputs and the shared importer both pass through DuckDB
        // fragments. Convert the resulting warehouse-specific operands too.
        if target == DialectType::Databricks {
            if let Expression::Cast(cast) | Expression::TryCast(cast) = &mut node {
                if matches!(cast.to, polyglot_sql::expressions::DataType::Timestamp { timezone: true, .. }) {
                    // DuckDB TIMESTAMPTZ represents a Databricks session-local TIMESTAMP.
                    cast.to = polyglot_sql::expressions::DataType::Custom { name: "TIMESTAMP".into() };
                }
            }
        }
        if target == DialectType::BigQuery {
            if let Some(date) = week_input(&node) {
                return Ok(Expression::Function(Box::new(Function::new(
                    "DATE_TRUNC",
                    vec![date, Expression::Var(Box::new(Var { this: "WEEK(MONDAY)".into() }))],
                ))));
            }
        }
        let f = match node {
            Expression::Add(add) if target == DialectType::Snowflake => {
                // DuckDB's computed INTERVAL (offset) DAY isn't Snowflake
                // syntax. Restore DATEADD for the Monday adjustment.
                if let Expression::Interval(interval) = &add.right {
                    if let (Some(amount), Some(IntervalUnitSpec::Simple { unit: IntervalUnit::Day, .. })) =
                        (&interval.this, &interval.unit)
                    {
                        return Ok(Expression::Function(Box::new(Function::new(
                            "DATEADD",
                            vec![Expression::Var(Box::new(Var { this: "DAY".into() })), amount.clone(), add.left],
                        ))));
                    }
                }
                return Ok(Expression::Add(add));
            }
            Expression::Mod(op) if target == DialectType::BigQuery => {
                return Ok(Expression::Function(Box::new(Function::new("MOD", vec![op.left, op.right]))));
            }
            Expression::Extract(mut f) if target == DialectType::BigQuery && f.field == DateTimeField::DayOfWeek => {
                // The Python importer has already adjusted this Sunday-based
                // extraction with MOD. Preserve BigQuery's input numbering.
                f.field = DateTimeField::Custom("DAYOFWEEK".into());
                return Ok(Expression::Extract(f));
            }
            Expression::Extract(f)
                if matches!(&f.field, DateTimeField::Custom(name) if name.eq_ignore_ascii_case("ISODOW")) =>
            {
                return iso_weekday(f.this, target);
            }
            Expression::Function(f) if !f.quoted && f.qualified_name.is_empty() => f,
            _ => return Ok(node),
        };
        if f.name.eq_ignore_ascii_case("ISODOW") && f.args.len() == 1 {
            return iso_weekday(f.args[0].clone(), target);
        }
        if f.args.len() != 3 || !(f.name.eq_ignore_ascii_case("DATE_DIFF") || f.name.eq_ignore_ascii_case("DATEDIFF")) {
            return Ok(Expression::Function(f));
        }
        let Some(Literal::String(unit)) = crate::core::literal(&f.args[0]) else {
            return Ok(Expression::Function(f));
        };
        let unit = match unit.to_ascii_lowercase().as_str() {
            "year" => IntervalUnit::Year,
            "quarter" => IntervalUnit::Quarter,
            "month" => IntervalUnit::Month,
            "week" => IntervalUnit::Week,
            "day" => IntervalUnit::Day,
            "hour" => IntervalUnit::Hour,
            "minute" => IntervalUnit::Minute,
            "second" => IntervalUnit::Second,
            "millisecond" => IntervalUnit::Millisecond,
            _ => return Ok(Expression::Function(f)),
        };
        let mut start = f.args[1].clone();
        let mut end = f.args[2].clone();
        if unit == IntervalUnit::Week {
            // Strip paired DuckDB week truncations before rendering the
            // warehouse equivalent, especially Snowflake's session-dependent WEEK.
            if let (Some(a), Some(b)) = (week_input(&start), week_input(&end)) {
                start = a;
                end = b;
            }
        }
        let diff = DateDiffFunc { this: end, expression: start, unit: Some(unit) };
        normalize(Expression::DateDiff(Box::new(diff)), target, true)
    }).map_err(|e| crate::error::SqlctxError::SqlGeneration(e.to_string()))
}

fn week_input(expr: &Expression) -> Option<Expression> {
    use polyglot_sql::expressions::Literal;
    match expr {
        Expression::DateTrunc(f) if f.unit == DateTimeField::Week => Some(f.this.clone()),
        Expression::Function(f)
            if f.name.eq_ignore_ascii_case("DATE_TRUNC")
                && f.args.len() == 2
                && matches!(&f.args[1], Expression::Var(unit) if unit.this == "WEEK(MONDAY)") =>
        {
            Some(f.args[0].clone())
        }
        Expression::Function(f)
            if f.name.eq_ignore_ascii_case("DATE_TRUNC")
                && f.args.len() == 2
                && matches!(crate::core::literal(&f.args[0]), Some(Literal::String(unit)) if unit.eq_ignore_ascii_case("week")) =>
        {
            Some(f.args[1].clone())
        }
        _ => None,
    }
}

fn week_trunc_ast(date: Expression, target: DialectType) -> Expression {
    use polyglot_sql::expressions::{BinaryOp, DateTruncFunc, Var};
    if target == DialectType::BigQuery {
        Expression::Function(Box::new(Function::new(
            "DATE_TRUNC",
            vec![
                date,
                Expression::Var(Box::new(Var {
                    this: "WEEK(MONDAY)".into(),
                })),
            ],
        )))
    } else {
        // Snowflake: DATEADD(day, 1 - DAYOFWEEKISO(date), DATE_TRUNC('day', date))
        Expression::Function(Box::new(Function::new(
            "DATEADD",
            vec![
                Expression::Var(Box::new(Var {
                    this: "day".into(),
                })),
                Expression::Sub(Box::new(BinaryOp::new(
                    Expression::number(1),
                    Expression::Function(Box::new(Function::new(
                        "DAYOFWEEKISO",
                        vec![date.clone()],
                    ))),
                ))),
                Expression::DateTrunc(Box::new(DateTruncFunc {
                    unit: DateTimeField::Day,
                    this: date,
                })),
            ],
        )))
    }
}

fn normalize(
    node: Expression,
    target: DialectType,
    converter: bool,
) -> polyglot_sql::Result<Expression> {
    use polyglot_sql::expressions::{BinaryOp, Cast, DataType, Paren};
    let node = if target == DialectType::BigQuery {
        bigquery_filter(node)?
    } else {
        node
    };
    if converter && matches!(target, DialectType::BigQuery | DialectType::Snowflake) {
        if let Some(date) = week_input(&node) {
            return Ok(week_trunc_ast(date, target));
        }
    }
    match node {
        Expression::DayOfWeek(function) if converter => iso_weekday(function.this, target),
        Expression::Extract(function)
            if converter && function.field == DateTimeField::DayOfWeek =>
        {
            iso_weekday(function.this, target)
        }
        Expression::DateDiff(function)
            if converter && function.unit == Some(IntervalUnit::Week) =>
        {
            iso_week_difference(&function.expression, &function.this, target)
        }
        Expression::DateDiff(function) if converter && target == DialectType::Databricks => {
            // Three-argument DATEDIFF counts elapsed units and its bare date
            // part is parsed as a graph input. Count calendar boundaries from
            // unit ordinals instead, also for partial months and quarters.
            let unit = function
                .unit
                .ok_or_else(|| invalid("DATEDIFF requires a unit"))?;
            let dialect = Dialect::get(target);
            let start = dialect.generate(&function.expression)?;
            let end = dialect.generate(&function.this)?;
            let years = format!("(YEAR({end}) - YEAR({start}))");
            let sql = match unit {
                IntervalUnit::Year => years,
                IntervalUnit::Quarter => {
                    format!("({years} * 4 + QUARTER({end}) - QUARTER({start}))")
                }
                IntervalUnit::Month => format!("({years} * 12 + MONTH({end}) - MONTH({start}))"),
                IntervalUnit::Day => {
                    format!("(UNIX_DATE(CAST({end} AS DATE)) - UNIX_DATE(CAST({start} AS DATE)))")
                }
                IntervalUnit::Hour
                | IntervalUnit::Minute
                | IntervalUnit::Second
                | IntervalUnit::Millisecond => {
                    let divisor = match unit {
                        IntervalUnit::Hour => 3_600_000,
                        IntervalUnit::Minute => 60_000,
                        IntervalUnit::Second => 1_000,
                        _ => 1,
                    };
                    let part = format!("{unit:?}").to_uppercase();
                    format!("((UNIX_MILLIS(DATE_TRUNC('{part}', {end})) - UNIX_MILLIS(DATE_TRUNC('{part}', {start}))) / {divisor})")
                }
                _ => {
                    return Err(invalid(format!(
                        "Unsupported Databricks DATEDIFF unit {unit:?}"
                    )))
                }
            };
            parse_one_guarded(&sql, target)
        }
        Expression::DateDiff(function) if converter && target == DialectType::ClickHouse => {
            let unit = function
                .unit
                .ok_or_else(|| invalid("DATEDIFF requires a unit"))?;
            Ok(Expression::Function(Box::new(Function::new(
                "dateDiff",
                vec![
                    Expression::string(format!("{unit:?}").to_ascii_lowercase()),
                    function.expression,
                    function.this,
                ],
            ))))
        }
        Expression::CurrentTime(_) if target == DialectType::DuckDB => {
            parse_one_guarded("LOCALTIME", target)
        }
        Expression::DateAdd(function) if target == DialectType::DuckDB => duckdb_date_add_ast(
            &format!("{:?}", function.unit),
            function.interval,
            function.this,
        ),
        Expression::DateDiff(ref function) if target == DialectType::DuckDB => {
            // The canonical node stores (end, start), while Polyglot's generic
            // DuckDB emitter leaves that order unchanged and the unit unquoted.
            let unit = format!(
                "{:?}",
                function
                    .unit
                    .as_ref()
                    .ok_or_else(|| invalid("DATEDIFF requires a unit"))?
            )
            .to_uppercase();
            Ok(Expression::Function(Box::new(Function::new(
                "DATE_DIFF",
                vec![
                    Expression::string(unit),
                    function.expression.clone(),
                    function.this.clone(),
                ],
            ))))
        }
        Expression::DateDiff(ref function) if target == DialectType::PostgreSQL => {
            let unit = format!(
                "{:?}",
                function
                    .unit
                    .as_ref()
                    .ok_or_else(|| invalid("DATEDIFF requires a unit"))?
            )
            .to_uppercase();
            let start = source_sql(&function.expression)?;
            let end = source_sql(&function.this)?;
            let years = format!("(EXTRACT(YEAR FROM {end}) - EXTRACT(YEAR FROM {start}))");
            let sql = match unit.as_str() {
                "YEAR" => years,
                "MONTH" => format!(
                    "({years} * 12 + EXTRACT(MONTH FROM {end}) - EXTRACT(MONTH FROM {start}))"
                ),
                "QUARTER" => format!(
                    "({years} * 4 + EXTRACT(QUARTER FROM {end}) - EXTRACT(QUARTER FROM {start}))"
                ),
                "DAY" | "HOUR" | "MINUTE" | "SECOND" | "MILLISECOND" => {
                    let divisor = match unit.as_str() {
                        "DAY" => "86400",
                        "HOUR" => "3600",
                        "MINUTE" => "60",
                        "MILLISECOND" => "0.001",
                        _ => "1",
                    };
                    format!("(EXTRACT(EPOCH FROM (DATE_TRUNC('{unit}', CAST({end} AS TIMESTAMP)) - DATE_TRUNC('{unit}', CAST({start} AS TIMESTAMP)))) / {divisor})")
                }
                _ => {
                    return Err(invalid(format!(
                        "Unsupported PostgreSQL DATEDIFF unit {unit}"
                    )))
                }
            };
            parse_one_guarded(&sql, target)
        }
        Expression::Log(function) if function.base.is_some() => {
            let base = function.base.unwrap();
            Ok(Expression::Paren(Box::new(Paren {
                this: Expression::Div(Box::new(BinaryOp::new(
                    Expression::Function(Box::new(Function::new("LN", vec![function.this]))),
                    Expression::Function(Box::new(Function::new("LN", vec![base]))),
                ))),
                trailing_comments: vec![],
            })))
        }
        Expression::ToTimestamp(function) if function.format.is_none() => {
            Ok(Expression::Cast(Box::new(Cast {
                this: function.this,
                to: DataType::Custom {
                    name: "TIMESTAMP_NTZ".into(),
                },
                trailing_comments: vec![],
                double_colon_syntax: false,
                format: None,
                default: None,
                inferred_type: None,
            })))
        }
        Expression::ToDate(function) if function.format.is_none() => {
            Ok(Expression::Cast(Box::new(Cast {
                this: function.this,
                to: DataType::Date,
                trailing_comments: vec![],
                double_colon_syntax: false,
                format: None,
                default: None,
                inferred_type: None,
            })))
        }
        Expression::RegexpLike(function) => match target {
            DialectType::DuckDB => Ok(Expression::Function(Box::new(Function::new(
                "REGEXP_MATCHES",
                vec![function.this, function.pattern],
            )))),
            DialectType::Snowflake => Ok(Expression::Gt(Box::new(BinaryOp::new(
                Expression::Function(Box::new(Function::new(
                    "REGEXP_INSTR",
                    vec![function.this, function.pattern],
                ))),
                Expression::number(0),
            )))),
            _ => Ok(Expression::RegexpLike(function)),
        },
        Expression::Extract(mut function) => {
            if target == DialectType::PostgreSQL {
                function.field = match function.field {
                    DateTimeField::DayOfYear => DateTimeField::Custom("DOY".into()),
                    DateTimeField::DayOfWeek => DateTimeField::Custom("DOW".into()),
                    part => part,
                };
            }
            Ok(Expression::Extract(function))
        }
        Expression::DateTrunc(function) => {
            match &function.unit {
                DateTimeField::Year
                | DateTimeField::Quarter
                | DateTimeField::Month
                | DateTimeField::Week
                | DateTimeField::Day
                | DateTimeField::Hour
                | DateTimeField::Minute
                | DateTimeField::Second => {}
                other => {
                    return Err(invalid(format!(
                        "Unsupported OSSIE_SQL_2026 truncation part {other:?}"
                    )));
                }
            }
            if function.unit == DateTimeField::Week
                && matches!(target, DialectType::BigQuery | DialectType::Snowflake)
            {
                Ok(week_trunc_ast(function.this, target))
            } else {
                Ok(Expression::DateTrunc(function))
            }
        }
        Expression::Median(_) if target == DialectType::BigQuery => Err(invalid(
            "BigQuery exact MEDIAN requires query-level lowering",
        )),
        Expression::WithinGroup(ref group) if target == DialectType::BigQuery => {
            let sql = source_sql(&group.this)?.to_uppercase();
            if sql.starts_with("PERCENTILE_CONT(") || sql.starts_with("PERCENTILE_DISC(") {
                Err(invalid(
                    "BigQuery exact ordered-set percentiles require query-level lowering",
                ))
            } else {
                Ok(node)
            }
        }
        Expression::Function(function) => {
            let name = function.name.to_uppercase();
            let args = &function.args;
            // Polyglot parses Snowflake REGEXP_LIKE and DATE_TRUNC as generic Function nodes.
            if name == "REGEXP_LIKE" && args.len() == 2 {
                return match target {
                    DialectType::DuckDB => Ok(Expression::Function(Box::new(Function::new(
                        "REGEXP_MATCHES",
                        vec![args[0].clone(), args[1].clone()],
                    )))),
                    DialectType::Snowflake => Ok(Expression::Gt(Box::new(BinaryOp::new(
                        Expression::Function(Box::new(Function::new(
                            "REGEXP_INSTR",
                            vec![args[0].clone(), args[1].clone()],
                        ))),
                        Expression::number(0),
                    )))),
                    _ => Ok(Expression::Function(function)),
                };
            }
            if name == "DATE_TRUNC" && args.len() == 2 {
                let unit_str = match crate::core::literal(&args[0]) {
                    Some(polyglot_sql::expressions::Literal::String(u)) => Some(u.to_uppercase()),
                    _ => match &args[0] {
                        Expression::Var(v) => Some(v.this.to_uppercase()),
                        Expression::Identifier(id) => Some(id.name.to_uppercase()),
                        Expression::Column(col) if col.table.is_none() => {
                            Some(col.name.name.to_uppercase())
                        }
                        _ => None,
                    },
                };
                if let Some(unit) = unit_str {
                    match unit.as_str() {
                        "YEAR" | "QUARTER" | "MONTH" | "WEEK" | "DAY" | "HOUR" | "MINUTE"
                        | "SECOND" => {
                            if unit == "WEEK"
                                && matches!(target, DialectType::BigQuery | DialectType::Snowflake)
                            {
                                return Ok(week_trunc_ast(args[1].clone(), target));
                            }
                        }
                        other => {
                            return Err(invalid(format!(
                                "Unsupported OSSIE_SQL_2026 truncation part {other:?}"
                            )));
                        }
                    }
                }
            }
            let rendered = args
                .iter()
                .map(source_sql)
                .collect::<polyglot_sql::Result<Vec<_>>>()?;
            if target == DialectType::DuckDB {
                match (name.as_str(), rendered.as_slice()) {
                    ("CURRENT_TIME", []) => return parse_one_guarded("LOCALTIME", target),
                    ("CURRENT_TIMESTAMP", []) => {
                        return parse_one_guarded("CURRENT_TIMESTAMP", target)
                    }
                    ("CURRENT_DATE", []) => return parse_one_guarded("CURRENT_DATE", target),
                    ("DATEADD", [unit, _, _]) => {
                        return duckdb_date_add_ast(unit, args[1].clone(), args[2].clone())
                    }
                    _ => {}
                }
            }
            let replacement = match (name.as_str(), rendered.as_slice()) {
                ("TO_TIMESTAMP", [value]) => Some(format!("CAST({value} AS TIMESTAMP_NTZ)")),
                ("TO_DATE", [value]) => Some(format!("CAST({value} AS DATE)")),
                ("LOG10", [value]) => Some(format!("(LN({value}) / LN(10))")),
                ("ZEROIFNULL", [value]) => Some(format!("COALESCE({value}, 0)")),
                ("NULLIFZERO", [value]) => Some(format!("NULLIF({value}, 0)")),
                ("TRUNC" | "TRUNCATE", [value, decimals]) => Some(truncate_sql(value, decimals)),
                ("TRUNC" | "TRUNCATE", [value]) => Some(truncate_sql(value, "0")),
                ("CONTAINS", [value, part]) => Some(format!("(POSITION({part} IN {value}) > 0)")),
                ("STARTSWITH", [value, part]) => {
                    Some(format!("(LEFT({value}, LENGTH({part})) = {part})"))
                }
                ("ENDSWITH", [value, part]) => {
                    Some(format!("(RIGHT({value}, LENGTH({part})) = {part})"))
                }
                ("CHARINDEX", [part, value]) => Some(format!("POSITION({part} IN {value})")),
                (
                    "YEAR" | "QUARTER" | "MONTH" | "DAY" | "DAYOFYEAR" | "HOUR" | "MINUTE"
                    | "SECOND",
                    [_],
                ) => {
                    return normalize(extract(&name, args[0].clone())?, target, converter);
                }
                ("DATE_PART", [part, _]) => {
                    return normalize(
                        extract(part.trim_matches('\''), args[1].clone())?,
                        target,
                        converter,
                    );
                }
                _ => None,
            };
            if let Some(sql) = replacement {
                parse_source(&sql)
            } else {
                Ok(Expression::Function(function))
            }
        }
        _ => Ok(node),
    }
}

/// Lower the portable expression, preserving exact rather than approximate SQL.
pub fn lower_ossie_sql(sql: &str, target: DialectType) -> Result<String, String> {
    lower_profile_sql(sql, target, false)
}

pub(crate) fn lower_profile_sql(
    sql: &str,
    target: DialectType,
    converter: bool,
) -> Result<String, String> {
    // Polyglot's recursive transformer has large stack frames. Reuse the
    // established native semantic boundary, including its WASM-safe fallback.
    crate::semantic_input::with_semantic_stack(|| {
        lower_ossie_sql_inner(sql, target, converter).map_err(crate::error::SqlctxError::Validation)
    })
    .map_err(|error| error.to_string())
}

fn lower_ossie_sql_inner(
    sql: &str,
    target: DialectType,
    converter: bool,
) -> Result<String, String> {
    let expression = parse_portable_expression(sql)?;
    let dialect = Dialect::get(target);
    // Lower child expressions first, including portable functions inside aggregates.
    fn rewrite(
        value: &mut serde_json::Value,
        target: DialectType,
        dialect: &Dialect,
        converter: bool,
    ) -> Result<(), String> {
        match value {
            serde_json::Value::Object(fields) => {
                for child in fields.values_mut() {
                    rewrite(child, target, dialect, converter)?;
                }
            }
            serde_json::Value::Array(values) => {
                for child in values {
                    rewrite(child, target, dialect, converter)?;
                }
            }
            _ => return Ok(()),
        }
        if let Ok(node) = serde_json::from_value::<Expression>(value.clone()) {
            let normalized =
                normalize(node, target, converter).map_err(|error| error.to_string())?;
            let transformed = dialect
                .transform(normalized)
                .map_err(|error| error.to_string())?;
            *value = serde_json::to_value(transformed).map_err(|error| error.to_string())?;
        }
        Ok(())
    }
    let mut value = serde_json::to_value(expression).map_err(|error| error.to_string())?;
    fn pin_portable_order(value: &mut serde_json::Value) {
        match value {
            serde_json::Value::Object(fields) => {
                if fields.contains_key("this")
                    && fields.contains_key("desc")
                    && fields
                        .get("nulls_first")
                        .is_some_and(serde_json::Value::is_null)
                {
                    fields.insert("nulls_first".into(), fields["desc"].clone());
                }
                for child in fields.values_mut() {
                    pin_portable_order(child);
                }
            }
            serde_json::Value::Array(values) => {
                for child in values {
                    pin_portable_order(child);
                }
            }
            _ => {}
        }
    }
    pin_portable_order(&mut value);
    rewrite(&mut value, target, &dialect, converter)?;
    let expression = serde_json::from_value(value).map_err(|error| error.to_string())?;
    crate::semantic_input::dialects::generate_preserving_null_order(
        &expression,
        target,
        DialectType::Snowflake,
    )
    .map_err(|error| error.to_string())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn bigquery_filters_preserve_distinct_and_window_structure() {
        for source in [
            "SUM(amount) FILTER (WHERE amount > 5)",
            "COUNT(*) FILTER (WHERE amount > 5)",
            "COUNT(DISTINCT amount) FILTER (WHERE amount > 5)",
            "COUNT(DISTINCT NULL) FILTER (WHERE amount > 5)",
            "AVG(amount) FILTER (WHERE amount > 5)",
            "SUM(amount) FILTER (WHERE amount > 5) OVER ()",
        ] {
            let sql = lower_ossie_sql(source, DialectType::BigQuery).unwrap();
            assert!(!sql.contains("FILTER"), "{sql}");
            assert!(sql.contains("CASE") || sql.contains("IF("), "{sql}");
            assert_eq!(
                sql.contains("DISTINCT"),
                source.contains("DISTINCT"),
                "{sql}"
            );
            assert_eq!(sql.contains("OVER"), source.contains("OVER"), "{sql}");
            polyglot_sql::parse_one(&sql, DialectType::BigQuery).unwrap();
            assert!(lower_ossie_sql(source, DialectType::DuckDB)
                .unwrap()
                .contains("FILTER"));
        }
    }

    #[test]
    fn rejects_queries_and_multiple_expressions() {
        for sql in [
            "SELECT x",
            "x IN (SELECT x FROM t)",
            "x; y",
            "x AS y",
            "DROP TABLE t",
        ] {
            assert!(lower_ossie_sql(sql, DialectType::DuckDB).is_err(), "{sql}");
        }
    }

    #[test]
    fn rejects_forbidden_nodes_inside_typed_aggregate_arguments() {
        let mut failures = Vec::new();
        for (sql, reason) in [
            ("SUM((SELECT 1))".to_string(), "cannot contain queries"),
            (
                "AVG(COALESCE((SELECT 1), 0))".to_string(),
                "cannot contain queries",
            ),
            ("SUM([1, 2])".to_string(), "cannot contain queries"),
            (
                "AVG(COALESCE([], [1]))".to_string(),
                "cannot contain queries",
            ),
            ("SUM(values_array[1])".to_string(), "cannot contain queries"),
            ("SUM(a.b.c)".to_string(), "at most two identifiers"),
            ("AVG(ABS(a.b.c))".to_string(), "at most two identifiers"),
            (format!("SUM(\"{}\")", "x".repeat(129)), "cannot exceed 128"),
            (
                format!("AVG(\"{}\".x)", "t".repeat(129)),
                "cannot exceed 128",
            ),
        ] {
            match lower_ossie_sql(&sql, DialectType::DuckDB) {
                Err(error) if error.contains(reason) => {}
                outcome => {
                    failures.push(format!("{sql}: expected {reason:?}, received {outcome:?}"))
                }
            }
        }
        assert!(failures.is_empty(), "{}", failures.join("\n"));
    }

    #[test]
    fn preserves_valid_qualified_and_quoted_aggregate_arguments() {
        for sql in ["SUM(ABS(t.x))", "AVG(COALESCE(t.x, 0))", "SUM(t.\"a.b\")"] {
            let lowered = lower_ossie_sql(sql, DialectType::DuckDB).unwrap();
            assert!(lowered.contains("t."), "{sql}: {lowered}");
        }
    }

    #[test]
    fn required_portable_forms_produce_parseable_sql() {
        for sql in [
            "LOG(2, 8)",
            "LOG10(100)",
            "TRUNC(-12.345, 2)",
            "TRUNCATE(123.45, -1)",
            "ZEROIFNULL(x)",
            "NULLIFZERO(x)",
            "DATEADD(day, 7, d)",
            "DATEDIFF(day, a, b)",
            "DAYOFYEAR(d)",
            "DATE_PART('year', d)",
            "TO_TIMESTAMP('2024-01-15 10:30:00')",
            "TO_DATE('2024-01-15')",
            "CONTAINS(s, 'x')",
            "STARTSWITH(s, 'x')",
            "ENDSWITH(s, 'x')",
            "PERCENTILE_CONT(.5) WITHIN GROUP (ORDER BY x)",
            "LAG(x, 1, 0) OVER (ORDER BY d)",
            "CAST(x AS VARCHAR)",
        ] {
            for target in [
                DialectType::DuckDB,
                DialectType::PostgreSQL,
                DialectType::Snowflake,
                DialectType::Databricks,
            ] {
                let lowered =
                    lower_ossie_sql(sql, target).unwrap_or_else(|error| panic!("{sql}: {error}"));
                crate::semantic_input::with_semantic_stack(|| {
                    crate::semantic_input::dialects::parse(&lowered, target)?;
                    Ok(())
                })
                .unwrap_or_else(|error| panic!("{lowered}: {error}"));
                assert!(!lowered.contains("APPROX"), "{sql}: {lowered}");
            }
        }
    }

    #[test]
    fn keeps_logarithm_order_and_truncation_precision() {
        let log = lower_ossie_sql("LOG(2, 8)", DialectType::DuckDB).unwrap();
        assert!(log.contains("LN(8) / LN(2)"), "{log}");
        let trunc = lower_ossie_sql("TRUNC(-12.345, 2)", DialectType::DuckDB).unwrap();
        assert!(
            trunc.contains("ROUND(-12.345, 2)") && trunc.contains("0.01"),
            "{trunc}"
        );
        let timestamp =
            lower_ossie_sql("TO_TIMESTAMP('2024-01-15 10:30:00')", DialectType::DuckDB).unwrap();
        assert!(
            timestamp.contains("CAST(") && timestamp.contains("AS TIMESTAMP"),
            "{timestamp}"
        );
    }

    #[test]
    fn normalizes_functions_inside_typed_aggregates() {
        let sql = lower_ossie_sql(
            "SUM(LOG(2, x)) + AVG(DATEDIFF(day, a, b))",
            DialectType::DuckDB,
        )
        .unwrap();
        assert!(sql.contains("LN(x) / LN(2)"), "{sql}");
        assert!(sql.contains("DATE_DIFF('DAY', a, b)"), "{sql}");
    }

    #[test]
    fn normalizes_portable_time_and_timestamp_source_forms() {
        for source in ["CURRENT_TIME", "CURRENT_TIME()"] {
            assert_eq!(
                lower_ossie_sql(source, DialectType::DuckDB).unwrap(),
                "LOCALTIME"
            );
        }
        for source in ["CURRENT_TIMESTAMP", "CURRENT_TIMESTAMP()"] {
            assert_eq!(
                lower_ossie_sql(source, DialectType::DuckDB).unwrap(),
                "CURRENT_TIMESTAMP"
            );
        }
        for part in ["HOUR", "MINUTE", "SECOND"] {
            let source = format!("{part}(TIMESTAMP_NTZ '2024-03-01 12:34:56')");
            let lowered = lower_ossie_sql(&source, DialectType::DuckDB).unwrap();
            let explicit_cast = format!("{part}(CAST('2024-03-01 12:34:56' AS TIMESTAMP_NTZ))");
            assert_eq!(
                lowered,
                lower_ossie_sql(&explicit_cast, DialectType::DuckDB).unwrap()
            );
        }
    }

    #[test]
    fn typed_timestamp_rewriting_preserves_literals_and_unicode_offsets() {
        let source =
            "CONCAT('é TIMESTAMP_NTZ', CAST(TIMESTAMP_NTZ '2024-03-01 12:34:56' AS VARCHAR))";
        assert_eq!(prepare_source_literals(source).unwrap(), "CONCAT('é TIMESTAMP_NTZ', CAST(CAST('2024-03-01 12:34:56' AS TIMESTAMP_NTZ) AS VARCHAR))");
    }

    #[test]
    fn dateadd_negative_amount_uses_multiplication_not_an_unquoted_interval() {
        let lowered = lower_ossie_sql(
            "CAST(DATEADD(month, -1, DATE '2024-03-15') AS DATE)",
            DialectType::DuckDB,
        )
        .unwrap();
        assert!(
            lowered.contains("-1") && lowered.contains("* INTERVAL"),
            "{lowered}"
        );
        assert!(!lowered.contains("INTERVAL -1 MONTH"), "{lowered}");
    }
    #[test]
    fn parenthesized_boolean_filters_do_not_admit_queries_or_modifiers() {
        for source in ["(a > 0) AND (a < 100)", "(a = 1 OR a = 2) AND (a > 1)"] {
            let lowered = lower_ossie_sql(source, DialectType::DuckDB)
                .unwrap_or_else(|error| panic!("{source}: {error}"));
            assert!(
                crate::core::parse_semantic_expression(&lowered).is_ok(),
                "{lowered}"
            );
        }
        for source in [
            "SELECT 1",
            "(SELECT 1)",
            "1 + (SELECT 1)",
            "(a > 0) ORDER BY 1",
            "(a > 0) LIMIT 1",
            "(a > 0) OFFSET 1",
        ] {
            assert!(parse_portable_expression(source).is_err(), "{source}");
        }
    }

    #[test]
    fn bigquery_week_trunc_preserves_quoted_column_as_identifier_not_string_literal() {
        let lowered =
            lower_ossie_sql("DATE_TRUNC('week', \"Order Date\")", DialectType::BigQuery).unwrap();
        assert!(
            lowered.contains("`Order Date`"),
            "expected backtick-quoted identifier in BigQuery SQL, got: {lowered}"
        );
        assert!(
            !lowered.contains("'Order Date'"),
            "column identifier was corrupted into a string literal: {lowered}"
        );
    }

    #[test]
    fn regexp_like_preserves_backslashes_without_double_parse_corruption() {
        let duck = lower_ossie_sql(r"REGEXP_LIKE(code, '^a\\d+$')", DialectType::DuckDB).unwrap();
        assert!(duck.contains("REGEXP_MATCHES"), "{duck}");
        assert!(duck.contains(r"\d"), "{duck}");

        let snow =
            lower_ossie_sql(r"REGEXP_LIKE(code, '^a\\d+$')", DialectType::Snowflake).unwrap();
        assert!(snow.contains("REGEXP_INSTR"), "{snow}");
        assert!(snow.contains(r"\d"), "{snow}");
    }

    #[test]
    fn bigquery_filter_wraps_all_arguments_of_multi_arg_aggregates() {
        let lowered = lower_ossie_sql(
            "CORR(x, 1 / y) FILTER (WHERE y != 0)",
            DialectType::BigQuery,
        )
        .unwrap();
        assert!(!lowered.contains("FILTER"), "{lowered}");
        assert!(
            lowered.matches("CASE").count() >= 2 || lowered.matches("IF(").count() >= 2,
            "expected both CORR arguments wrapped in conditional, got: {lowered}"
        );
    }

    #[test]
    fn ansi_value_frames_attached_to_ordered_last_value() {
        let lowered = lower_ossie_sql(
            "LAST_VALUE(amount) OVER (PARTITION BY region ORDER BY order_date)",
            DialectType::Snowflake,
        )
        .unwrap();
        assert!(
            lowered.contains("RANGE BETWEEN UNBOUNDED PRECEDING AND CURRENT ROW"),
            "{lowered}"
        );
    }

    #[test]
    fn date_trunc_rejects_unsupported_truncation_units() {
        assert!(lower_ossie_sql("DATE_TRUNC('millisecond', ts)", DialectType::DuckDB).is_err());
    }
}
