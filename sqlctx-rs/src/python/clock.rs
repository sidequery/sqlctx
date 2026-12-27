//! Freeze calls by source span so routing comments, quoting and whitespace
//! survive. The host supplies a single instant and the connection's local date.

use chrono::{DateTime, NaiveDate, NaiveDateTime, TimeDelta};
use polyglot_sql::tokens::{Token, TokenType as T};
use polyglot_sql::{traversal::ExpressionWalk, DialectType, Expression};
use pyo3::exceptions::PyValueError;
use pyo3::prelude::*;

use crate::semantic_input::{dialects, with_semantic_stack};

pub(super) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(freeze_current_time, m)?)
}

#[pyfunction]
#[pyo3(signature = (sql, dialect, instant, local_date, *, timestamp_only=false))]
fn freeze_current_time(
    py: Python<'_>,
    sql: &str,
    dialect: &str,
    instant: &str,
    local_date: Option<&str>,
    timestamp_only: bool,
) -> PyResult<String> {
    let dialect =
        dialects::parse_dialect(dialect).map_err(|e| PyValueError::new_err(e.to_string()))?;
    let now = DateTime::parse_from_rfc3339(instant)
        .map_err(|e| PyValueError::new_err(e.to_string()))?
        .naive_utc();
    let today = local_date
        .map(|value| value.parse::<NaiveDate>())
        .transpose()
        .map_err(|e| PyValueError::new_err(e.to_string()))?;
    py.detach(|| {
        with_semantic_stack(|| {
            Ok(rewrite(sql, dialect, now, today, timestamp_only).unwrap_or_else(|| sql.to_owned()))
        })
    })
    .map_err(|e| PyValueError::new_err(e.to_string()))
}

#[derive(Clone, Copy)]
enum Value {
    Date(NaiveDate),
    Timestamp(NaiveDateTime),
    Instant(NaiveDateTime),
}

impl Value {
    fn shift(self, count: i64, unit: Option<&str>) -> Option<Self> {
        // Integer date arithmetic stays a DATE. Intervals promote to TIMESTAMP.
        let Some(unit) = unit else {
            let Self::Date(date) = self else {
                return None;
            };
            return Some(Self::Date(
                date.checked_add_signed(TimeDelta::try_days(count)?)?,
            ));
        };
        let delta = match unit {
            "SECOND" => TimeDelta::try_seconds(count),
            "MINUTE" => TimeDelta::try_minutes(count),
            "HOUR" => TimeDelta::try_hours(count),
            // Calendar days on a zoned instant may span DST transitions.
            "DAY" if !matches!(self, Self::Instant(_)) => TimeDelta::try_days(count),
            "WEEK" if !matches!(self, Self::Instant(_)) => TimeDelta::try_weeks(count),
            _ => None,
        }?;
        match self {
            Self::Date(date) => Some(Self::Timestamp(
                date.and_hms_opt(0, 0, 0)?.checked_add_signed(delta)?,
            )),
            Self::Timestamp(time) => Some(Self::Timestamp(time.checked_add_signed(delta)?)),
            Self::Instant(time) => Some(Self::Instant(time.checked_add_signed(delta)?)),
        }
    }

    fn literal(self, dialect: DialectType) -> String {
        use DialectType::*;
        let (text, data_type) = match self {
            Self::Date(date) => (
                date.to_string(),
                match dialect {
                    SQLite => return format!("DATE('{date}')"),
                    ClickHouse => "Nullable(DATE)",
                    _ => "DATE",
                },
            ),
            Self::Timestamp(time) => (
                time.to_string(),
                match dialect {
                    BigQuery | MySQL | StarRocks | Doris => "DATETIME",
                    TSQL => "DATETIME2",
                    Fabric => "DATETIME2(6)",
                    ClickHouse => "Nullable(DateTime)",
                    _ => "TIMESTAMP",
                },
            ),
            Self::Instant(time) => {
                let text = time.format("%Y-%m-%d %H:%M:%S%.6f+00:00").to_string();
                let data_type = match dialect {
                    MySQL | StarRocks => return format!("TIMESTAMP('{text}')"),
                    BigQuery | Spark | Databricks | Hive | Drill | Exasol => "TIMESTAMP",
                    Doris => "DATETIME",
                    Fabric => "DATETIME2(6)",
                    TSQL => "DATETIMEOFFSET",
                    ClickHouse => "Nullable(DateTime)",
                    Trino | Presto | Redshift | Oracle | Athena | Teradata => {
                        "TIMESTAMP WITH TIME ZONE"
                    }
                    _ => "TIMESTAMPTZ",
                };
                (text, data_type)
            }
        };
        format!("CAST('{text}' AS {data_type})")
    }
}

fn query(expression: &Expression) -> bool {
    match expression {
        Expression::Select(_)
        | Expression::Union(_)
        | Expression::Intersect(_)
        | Expression::Except(_)
        | Expression::Values(_) => true,
        Expression::Paren(paren) => query(&paren.this),
        Expression::Subquery(subquery) => query(&subquery.this),
        Expression::Annotated(annotation) => query(&annotation.this),
        _ => false,
    }
}

fn rewrite(
    sql: &str,
    dialect: DialectType,
    now: NaiveDateTime,
    today: Option<NaiveDate>,
    timestamp_only: bool,
) -> Option<String> {
    // CTE-prefixed writes, DDL and multi-statement inputs must not acquire
    // permanent literals. A syntax outside the parser's grammar is left alone.
    let mut tokens = dialects::tokenize(sql, dialect).ok()?;
    if tokens.last()?.token_type == T::Eof {
        tokens.pop();
    }
    if tokens.last()?.token_type == T::Semicolon {
        tokens.pop();
    }
    if !matches!(
        tokens.first()?.token_type,
        T::Select | T::From | T::With | T::LParen
    ) || tokens.iter().any(|t| t.token_type == T::Semicolon)
    {
        return None;
    }
    let statement = dialects::parse(sql, dialect).ok()?;
    if !query(&statement)
        || statement.dfs().any(|node| {
            (node.is_statement() && !query(node))
                || matches!(node, Expression::Select(s) if s.into.is_some())
        })
    {
        return None;
    }
    // Polyglot spans count Unicode characters. Avoid an offset table on
    // the common ASCII path, including large generated CTEs.
    let offsets = (!sql.is_ascii()).then(|| {
        sql.char_indices()
            .map(|(i, _)| i)
            .chain([sql.len()])
            .collect::<Vec<_>>()
    });
    let byte = |index: usize| {
        offsets
            .as_ref()
            .map_or(Some(index), |v| v.get(index).copied())
    };
    let mut result = String::with_capacity(sql.len());
    let mut cursor = 0;
    let mut index = 0;
    while index < tokens.len() {
        let Some((value, end)) = match_call(&tokens, index, now, today) else {
            index += 1;
            continue;
        };
        let (value, end) = if timestamp_only {
            // MCP freezes the stable timestamp before compiling the filter.
            // Its interval belongs to the downstream partition predicate.
            if !matches!(
                tokens[index].text.to_ascii_uppercase().as_str(),
                "CURRENT_TIMESTAMP" | "NOW"
            ) {
                index += 1;
                continue;
            }
            (value, end)
        } else {
            fold(&tokens, index, end, value)
        };
        let start = byte(tokens[index].span.start)?;
        result.push_str(sql.get(cursor..start)?);
        result.push_str(&value.literal(dialect));
        cursor = byte(tokens[end].span.end)?;
        index = end + 1;
    }
    result.push_str(sql.get(cursor..)?);
    Some(result)
}

fn match_call(
    tokens: &[Token],
    index: usize,
    now: NaiveDateTime,
    today: Option<NaiveDate>,
) -> Option<(Value, usize)> {
    let token = &tokens[index];
    if !matches!(
        token.token_type,
        T::Var | T::CurrentDate | T::CurrentTimestamp
    ) || (index > 0 && matches!(tokens[index - 1].token_type, T::Dot | T::As))
    {
        return None;
    }
    let (value, bare) = match token.text.to_ascii_uppercase().as_str() {
        "CURRENT_DATE" => (Value::Date(today?), true),
        "TODAY" => (Value::Date(today?), false),
        "CURRENT_TIMESTAMP" => (Value::Instant(now), true),
        "NOW" | "GET_CURRENT_TIMESTAMP" | "TRANSACTION_TIMESTAMP" => (Value::Instant(now), false),
        _ => return None,
    };
    if tokens
        .get(index + 1)
        .is_some_and(|t| t.token_type == T::LParen)
    {
        return (tokens.get(index + 2)?.token_type == T::RParen).then_some((value, index + 2));
    }
    bare.then_some((value, index))
}

fn boundary(kind: T) -> bool {
    matches!(
        kind,
        T::Comma
            | T::And
            | T::Or
            | T::Not
            | T::Eq
            | T::Neq
            | T::Gt
            | T::Gte
            | T::Lt
            | T::Lte
            | T::NullsafeEq
            | T::Between
            | T::In
            | T::Is
            | T::When
            | T::Then
            | T::Else
            | T::Where
            | T::Having
            | T::Qualify
            | T::From
    )
}

fn fold(tokens: &[Token], start: usize, end: usize, mut value: Value) -> (Value, usize) {
    // Do not regroup x - CURRENT_DATE - 1, or CURRENT_DATE - 1 * 2.
    if start > 0 {
        let before = tokens[start - 1].token_type;
        if !boundary(before) && !matches!(before, T::LParen | T::Select | T::On) {
            return (value, end);
        }
    }
    let mut best = (value, end);
    let mut pos = end;
    while let Some(op) = tokens.get(pos + 1) {
        let sign = match op.token_type {
            T::Plus => 1,
            T::Dash => -1,
            _ => break,
        };
        let Some((count, unit, last)) = operand(tokens, pos + 2) else {
            break;
        };
        let Some(next) = count
            .checked_mul(sign)
            .and_then(|n| value.shift(n, unit.as_deref()))
        else {
            break;
        };
        value = next;
        pos = last;
        if tokens.get(pos + 1).is_none_or(|t| {
            boundary(t.token_type)
                || matches!(
                    t.token_type,
                    T::RParen
                        | T::Plus
                        | T::Dash
                        | T::End
                        | T::As
                        | T::OrderBy
                        | T::GroupBy
                        | T::Limit
                        | T::Window
                        | T::Union
                        | T::Except
                        | T::Intersect
                )
        }) {
            best = (value, pos);
        }
    }
    best
}

fn operand(tokens: &[Token], index: usize) -> Option<(i64, Option<String>, usize)> {
    match tokens.get(index)?.token_type {
        T::Number => return Some((tokens[index].text.parse().ok()?, None, index)),
        T::Interval => {}
        _ => return None,
    }
    let amount = tokens.get(index + 1)?;
    if !matches!(amount.token_type, T::Number | T::String) {
        return None;
    }
    let text = amount.text.trim();
    let split = text
        .find(|c: char| c.is_ascii_alphabetic())
        .unwrap_or(text.len());
    let count = text[..split].trim().parse().ok()?;
    let inline = text[split..].trim();
    let (unit, last) = if inline.is_empty() {
        let unit = tokens.get(index + 2)?;
        if matches!(
            unit.token_type,
            T::Identifier | T::QuotedIdentifier | T::String
        ) {
            return None;
        }
        (unit.text.as_str(), index + 2)
    } else {
        (inline, index + 1)
    };
    let unit = unit.to_ascii_uppercase();
    Some((
        count,
        Some(unit.strip_suffix('S').unwrap_or(&unit).to_owned()),
        last,
    ))
}
