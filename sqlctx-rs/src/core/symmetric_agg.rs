//! Aggregate each entity once even when a join repeats its row.

use serde::{Deserialize, Serialize};

/// SQL dialect for symmetric aggregate generation
#[derive(Debug, Clone, Copy, PartialEq, Eq, Default, Serialize, Deserialize)]
#[serde(rename_all = "lowercase")]
pub enum SqlDialect {
    #[default]
    DuckDB,
    BigQuery,
    Postgres,
    Snowflake,
    ClickHouse,
    Databricks,
    Spark,
}

impl SqlDialect {
    /// Parse dialect from string
    pub fn parse(s: &str) -> Option<Self> {
        match s.to_lowercase().as_str() {
            "duckdb" => Some(SqlDialect::DuckDB),
            "bigquery" => Some(SqlDialect::BigQuery),
            "postgres" | "postgresql" => Some(SqlDialect::Postgres),
            "snowflake" => Some(SqlDialect::Snowflake),
            "clickhouse" => Some(SqlDialect::ClickHouse),
            "databricks" => Some(SqlDialect::Databricks),
            "spark" => Some(SqlDialect::Spark),
            _ => None,
        }
    }
}

/// Aggregation types that support symmetric aggregates
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum SymmetricAggType {
    Sum,
    Avg,
    Count,
    CountDistinct,
    Min,
    Max,
}

/// Build SQL for symmetric aggregate to prevent double-counting in fan-out joins.
///
/// # Arguments
/// * `measure_expr` - The measure expression to aggregate (e.g., "amount")
/// * `primary_key` - The primary key field for deduplication
/// * `agg_type` - Type of aggregation
/// * `model_alias` - Optional table/CTE alias
/// * `dialect` - SQL dialect
///
/// # Examples
/// ```
/// use sqlctx::core::symmetric_agg::{build_symmetric_aggregate_sql, SymmetricAggType, SqlDialect};
///
/// let sql = build_symmetric_aggregate_sql("amount", "order_id", SymmetricAggType::Sum, None, SqlDialect::DuckDB);
/// assert!(sql.contains("LIST(DISTINCT ROW(order_id, amount)"));
/// ```
pub fn build_symmetric_aggregate_sql(
    measure_expr: &str,
    primary_key: &str,
    agg_type: SymmetricAggType,
    model_alias: Option<&str>,
    dialect: SqlDialect,
) -> String {
    let primary_key_expr = match model_alias {
        Some(alias) => format!("{alias}.{primary_key}"),
        None => primary_key.to_string(),
    };
    build_symmetric_aggregate_sql_with_key_expr(
        measure_expr,
        &primary_key_expr,
        agg_type,
        model_alias,
        dialect,
    )
}

/// Build SQL for symmetric aggregate when the deduplication key is already a SQL expression.
pub fn build_symmetric_aggregate_sql_with_key_expr(
    measure_expr: &str,
    primary_key_expr: &str,
    agg_type: SymmetricAggType,
    model_alias: Option<&str>,
    dialect: SqlDialect,
) -> String {
    let pk_col = primary_key_expr.to_string();
    let is_simple_column = !measure_expr.is_empty()
        && measure_expr != "*"
        && measure_expr
            .chars()
            .all(|c| c.is_ascii_alphanumeric() || c == '_');
    let measure_col = match model_alias {
        Some(alias) if is_simple_column => format!("{alias}.{measure_expr}"),
        _ => measure_expr.to_string(),
    };

    match agg_type {
        SymmetricAggType::Sum | SymmetricAggType::Avg => {
            symmetric_sum_or_avg(&pk_col, &measure_col, agg_type, dialect)
        }
        SymmetricAggType::Count => {
            // COUNT(*) has no per-row value to gate on, so count distinct PKs directly.
            // Otherwise honor any metric-level filter baked into the raw measure column
            // (NULL for non-matching rows).
            if measure_expr == "*" {
                format!("COUNT(DISTINCT {pk_col})")
            } else {
                format!("COUNT(DISTINCT CASE WHEN {measure_col} IS NOT NULL THEN {pk_col} END)")
            }
        }
        SymmetricAggType::CountDistinct => {
            // Count distinct on the measure itself - no symmetric aggregate needed
            format!("COUNT(DISTINCT {measure_col})")
        }
        SymmetricAggType::Min => format!("MIN({measure_col})"),
        SymmetricAggType::Max => format!("MAX({measure_col})"),
    }
}

fn symmetric_sum_or_avg(
    key: &str,
    value: &str,
    agg_type: SymmetricAggType,
    dialect: SqlDialect,
) -> String {
    let avg = agg_type == SymmetricAggType::Avg;
    let valid = format!("{key} IS NOT NULL AND {value} IS NOT NULL");
    // The measure is functionally dependent on the key. Distinct typed pairs
    // keep equal values from different entities without sacrificing scale.
    let sum = match dialect {
        SqlDialect::DuckDB => {
            let agg = if avg { "AVG" } else { "SUM" };
            return format!(
                "LIST_{agg}(LIST_TRANSFORM(LIST(DISTINCT ROW({key}, {value})) \
                 FILTER (WHERE {key} IS NOT NULL), lambda entity: entity[2]))"
            );
        }
        SqlDialect::ClickHouse => {
            let agg = if avg { "avg" } else { "sum" };
            return format!(
                "arrayReduce('{agg}OrNull', arrayMap(entity -> entity.2, \
                 groupUniqArrayIf(tuple({key}, {value}), isNotNull({key}) AND isNotNull({value}))))"
            );
        }
        SqlDialect::Snowflake => {
            // A nonnumeric VARIANT makes the cast fail with a diagnostic if
            // the fixed-scale accumulator would round an input.
            format!(
                "REDUCE(ARRAY_AGG(DISTINCT CASE WHEN {valid} THEN ARRAY_CONSTRUCT({key}, \
                 IFF({value} <> ROUND({value}, 18), TO_VARIANT('Symmetric aggregate requires at most 18 fractional digits'), \
                 TO_VARIANT({value}))) END), 0::NUMBER(38, 18), (acc, entity) -> acc + entity[1]::NUMBER(38, 18))"
            )
        }
        SqlDialect::Databricks | SqlDialect::Spark => {
            // Reserve one digit for addition. Non-ANSI overflow returns NULL
            // instead of raising, so check that before reducing the next pair.
            format!(
                "AGGREGATE(COLLECT_SET(NAMED_STRUCT('k', {key}, 'v', {value})) FILTER (WHERE {valid}), \
                 CAST(0 AS DECIMAL(37, 18)), (acc, entity) -> CASE WHEN entity.v <> ROUND(entity.v, 18) \
                 THEN RAISE_ERROR('Symmetric aggregate requires at most 18 fractional digits') \
                 ELSE COALESCE(CAST(acc + CAST(entity.v AS DECIMAL(37, 18)) AS DECIMAL(37, 18)), \
                 RAISE_ERROR('Symmetric aggregate decimal overflow')) END)"
            )
        }
        SqlDialect::BigQuery | SqlDialect::Postgres => {
            let (hash, numeric) = if dialect == SqlDialect::BigQuery {
                (format!("(CAST(FARM_FINGERPRINT(CAST({key} AS STRING)) AS BIGNUMERIC) * CAST(1000000000000 AS BIGNUMERIC))"), "BIGNUMERIC")
            } else {
                (
                    format!("(hashtextextended({key}::text, 0)::numeric * 1000000000000::numeric)"),
                    "NUMERIC",
                )
            };
            format!(
                "(SUM(DISTINCT CASE WHEN {valid} THEN {hash} + CAST({value} AS {numeric}) END) \
                 - SUM(DISTINCT CASE WHEN {valid} THEN {hash} END))"
            )
        }
    };
    if avg {
        format!("{sum} / NULLIF(COUNT(DISTINCT CASE WHEN {value} IS NOT NULL THEN {key} END), 0)")
    } else {
        format!("CASE WHEN COUNT(CASE WHEN {valid} THEN 1 END) = 0 THEN NULL ELSE {sum} END")
    }
}

/// Check if symmetric aggregates are needed based on relationship type.
///
/// Symmetric aggregates are needed when the join creates a one-to-many
/// relationship from the base model's perspective.
pub fn needs_symmetric_aggregate(relationship_type: &str, is_base_model: bool) -> bool {
    // If this model is on the "one" side of a one-to-many relationship
    // and we're querying from the "many" side, we need symmetric aggregates
    relationship_type == "one_to_many" && is_base_model
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn test_symmetric_sum_duckdb() {
        let sql = build_symmetric_aggregate_sql(
            "amount",
            "order_id",
            SymmetricAggType::Sum,
            None,
            SqlDialect::DuckDB,
        );
        assert!(sql.contains("LIST_SUM(LIST_TRANSFORM(LIST(DISTINCT ROW(order_id, amount))"));
        assert!(sql.contains("FILTER (WHERE order_id IS NOT NULL)"));
        assert!(!sql.contains("CAST("));
    }

    #[test]
    fn test_symmetric_avg_with_alias() {
        let sql = build_symmetric_aggregate_sql(
            "amount",
            "order_id",
            SymmetricAggType::Avg,
            Some("o"),
            SqlDialect::DuckDB,
        );
        assert!(sql.contains("o.order_id"));
        assert!(sql.contains("o.amount"));
        assert!(sql.contains("LIST_AVG(LIST_TRANSFORM(LIST(DISTINCT ROW(o.order_id, o.amount))"));
    }

    #[test]
    fn test_symmetric_count() {
        let sql = build_symmetric_aggregate_sql(
            "amount",
            "order_id",
            SymmetricAggType::Count,
            None,
            SqlDialect::DuckDB,
        );
        assert_eq!(
            sql,
            "COUNT(DISTINCT CASE WHEN amount IS NOT NULL THEN order_id END)"
        );
    }

    #[test]
    fn test_symmetric_count_star_is_unfiltered() {
        let sql = build_symmetric_aggregate_sql(
            "*",
            "order_id",
            SymmetricAggType::Count,
            None,
            SqlDialect::DuckDB,
        );
        assert_eq!(sql, "COUNT(DISTINCT order_id)");
    }

    #[test]
    fn test_bigquery_dialect() {
        let sql = build_symmetric_aggregate_sql(
            "amount",
            "order_id",
            SymmetricAggType::Sum,
            None,
            SqlDialect::BigQuery,
        );
        assert!(sql.contains("FARM_FINGERPRINT"));
    }

    #[test]
    fn test_postgres_dialect() {
        let sql = build_symmetric_aggregate_sql(
            "amount",
            "order_id",
            SymmetricAggType::Sum,
            None,
            SqlDialect::Postgres,
        );
        assert!(sql.contains("hashtext"));
    }

    #[test]
    fn test_min_passthrough() {
        let sql = build_symmetric_aggregate_sql(
            "amount",
            "order_id",
            SymmetricAggType::Min,
            None,
            SqlDialect::DuckDB,
        );
        assert_eq!(sql, "MIN(amount)");
    }

    #[test]
    fn test_max_passthrough_with_alias() {
        let sql = build_symmetric_aggregate_sql(
            "amount",
            "order_id",
            SymmetricAggType::Max,
            Some("orders_cte"),
            SqlDialect::DuckDB,
        );
        assert_eq!(sql, "MAX(orders_cte.amount)");
    }

    #[test]
    fn test_symmetric_sum_with_key_expression() {
        let sql = build_symmetric_aggregate_sql_with_key_expr(
            "amount",
            "CONCAT(CAST(o.order_id AS VARCHAR), '|', CAST(o.item_id AS VARCHAR))",
            SymmetricAggType::Sum,
            Some("o"),
            SqlDialect::DuckDB,
        );
        assert!(sql.contains("LIST(DISTINCT ROW(CONCAT("));
        assert!(sql.contains("), o.amount)) FILTER"));
    }

    #[test]
    fn test_symmetric_sum_uses_exact_decimals_and_null_semantics() {
        let pg = build_symmetric_aggregate_sql(
            "amount",
            "order_id",
            SymmetricAggType::Sum,
            None,
            SqlDialect::Postgres,
        );
        assert!(pg.contains("hashtextextended"), "{pg}");
        assert!(pg.contains("AS NUMERIC"), "{pg}");

        let ch = build_symmetric_aggregate_sql(
            "amount",
            "order_id",
            SymmetricAggType::Sum,
            None,
            SqlDialect::ClickHouse,
        );
        assert!(
            ch.contains("groupUniqArrayIf(tuple(order_id, amount)"),
            "{ch}"
        );
        assert!(ch.contains("sumOrNull"), "{ch}");

        for dialect in [
            SqlDialect::Spark,
            SqlDialect::Databricks,
            SqlDialect::Snowflake,
        ] {
            for agg in [SymmetricAggType::Sum, SymmetricAggType::Avg] {
                let sql = build_symmetric_aggregate_sql("amount", "order_id", agg, None, dialect);
                assert!(sql.contains("at most 18 fractional digits"), "{sql}");
                assert!(
                    sql.contains("order_id IS NOT NULL AND amount IS NOT NULL"),
                    "{sql}"
                );
                if dialect == SqlDialect::Snowflake {
                    assert!(
                        sql.contains("ARRAY_CONSTRUCT(order_id, IFF(amount <> ROUND(amount, 18)"),
                        "{sql}"
                    );
                } else {
                    assert!(
                        sql.contains("COLLECT_SET(NAMED_STRUCT('k', order_id, 'v', amount))"),
                        "{sql}"
                    );
                    assert!(sql.contains("entity.v <> ROUND(entity.v, 18)"), "{sql}");
                }
            }
        }
    }

    #[cfg(feature = "adbc-exec")]
    #[test]
    fn symmetric_decimal_fanout_matches_source_in_duckdb() {
        use crate::{execute_with_adbc, AdbcExecutionRequest, AdbcValue};

        let Ok(driver) = std::env::var("SQLCTX_TEST_ADBC_DUCKDB_DRIVER") else {
            return;
        };
        let aggregate = |agg| {
            build_symmetric_aggregate_sql("amount", "order_id", agg, Some("o"), SqlDialect::DuckDB)
        };
        let sum = aggregate(SymmetricAggType::Sum);
        let avg = aggregate(SymmetricAggType::Avg);
        let sql = format!(
            "with orders as (
                select order_id, cast(amount as decimal(12, 6)) as amount
                from (values (1, 0.00001), (2, 0.00001), (3, -0.000003), (4, null)) t(order_id, amount)
            ), actual as (
                select {sum} as total, {avg} as mean from orders o
                join (values (1), (1), (2), (3), (3), (3), (4)) items(order_id) using (order_id)
            ), expected as (
                select sum(amount) as total, avg(amount) as mean from orders
            ), missing as (
                select {sum} as total, {avg} as mean from orders o where amount is null
            )
            select actual.total = expected.total, actual.mean = expected.mean,
                   missing.total is null, missing.mean is null
            from actual, expected, missing"
        );
        let result = execute_with_adbc(AdbcExecutionRequest {
            driver,
            sql,
            uri: None,
            entrypoint: Some("duckdb_adbc_init".to_string()),
            database_options: vec![],
            connection_options: vec![],
        })
        .unwrap();
        assert_eq!(result.rows, vec![vec![AdbcValue::Bool(true); 4]]);
    }

    #[test]
    fn test_symmetric_sum_expression_not_prefixed_with_alias() {
        let sql = build_symmetric_aggregate_sql(
            "price * quantity",
            "order_id",
            SymmetricAggType::Sum,
            Some("o"),
            SqlDialect::DuckDB,
        );
        assert!(!sql.contains("o.price * quantity"), "{sql}");
        assert!(sql.contains("price * quantity"), "{sql}");
    }
}
