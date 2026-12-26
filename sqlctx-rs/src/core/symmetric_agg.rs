//! Symmetric aggregates for handling fan-out in joins
//!
//! Symmetric aggregates prevent double-counting when joins create multiple rows
//! for a single entity (fan-out). Uses the formula:
//!
//! ```sql
//! SUM(DISTINCT HASH(pk) * multiplier + value) - SUM(DISTINCT HASH(pk) * multiplier)
//! ```
//!
//! This ensures each row from the left side is counted exactly once.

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
/// assert!(sql.contains("SUM(DISTINCT"));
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

    // Dialect-specific exact-precision base hash term and cast measure term.
    // Casting the measure to an exact decimal type before adding to hash * multiplier
    // prevents IEEE-754 float64 promotion from obliterating measure values to 0.0.
    let (symmetric_base_expr, symmetric_measure_expr) = match dialect {
        SqlDialect::BigQuery => (
            format!(
                "(CAST(FARM_FINGERPRINT(CAST({pk_col} AS STRING)) AS BIGNUMERIC) * CAST(1000000000000 AS BIGNUMERIC))"
            ),
            format!("CAST(COALESCE({measure_col}, 0) AS BIGNUMERIC)"),
        ),
        SqlDialect::Postgres => (
            format!("(hashtextextended({pk_col}::text, 0)::numeric * 1000000000000::numeric)"),
            format!("CAST(COALESCE({measure_col}, 0) AS NUMERIC)"),
        ),
        SqlDialect::Snowflake => (
            format!("(HASH({pk_col})::NUMBER(38, 0) * 1000000000000::NUMBER(38, 0))"),
            format!("CAST(COALESCE({measure_col}, 0) AS NUMBER(38, 4))"),
        ),
        SqlDialect::ClickHouse => (
            format!(
                "toDecimal128((toInt128(halfMD5(CAST({pk_col} AS String))) - toInt128(9223372036854775808)) * toInt128(1000000000000), 4)"
            ),
            format!("toDecimal128(COALESCE({measure_col}, 0), 4)"),
        ),
        SqlDialect::Databricks | SqlDialect::Spark => (
            format!(
                "(CAST(xxhash64(CAST({pk_col} AS STRING)) AS DECIMAL(38, 0)) * CAST(1000000000000 AS DECIMAL(38, 0)))"
            ),
            format!("CAST(COALESCE({measure_col}, 0) AS DECIMAL(38, 4))"),
        ),
        SqlDialect::DuckDB => (
            format!(
                "(CASE WHEN {pk_col} IS NOT NULL THEN ((HASH({pk_col})::HUGEINT - (1::HUGEINT << 63)) * (1::HUGEINT << 40))::DECIMAL(38, 4) END)"
            ),
            format!("CAST(COALESCE({measure_col}, 0) AS DECIMAL(38, 4))"),
        ),
    };

    match agg_type {
        SymmetricAggType::Sum => {
            // Return NULL (not 0) when all measure inputs are NULL, matching SQL SUM semantics.
            format!(
                "CASE WHEN COUNT({measure_col}) = 0 THEN NULL ELSE (SUM(DISTINCT {symmetric_base_expr} + {symmetric_measure_expr}) - \
                 SUM(DISTINCT {symmetric_base_expr})) END"
            )
        }
        SymmetricAggType::Avg => {
            // Sum (NULL-coalesced for the hash trick) divided by the count of entities
            // that actually have a value. SQL AVG ignores NULLs, so NULL-measure rows
            // must be excluded from the denominator too, else the coalesced 0 in the
            // numerator would drag the average down ({10, NULL} -> 5 not 10).
            let sum_expr = format!(
                "(SUM(DISTINCT {symmetric_base_expr} + {symmetric_measure_expr}) - \
                 SUM(DISTINCT {symmetric_base_expr}))"
            );
            format!(
                "{sum_expr} / NULLIF(COUNT(DISTINCT CASE WHEN {measure_col} IS NOT NULL THEN {pk_col} END), 0)"
            )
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
        assert!(sql.contains("SUM(DISTINCT"));
        assert!(sql.contains("HASH(order_id)::HUGEINT"));
        assert!(sql.contains("CAST(COALESCE(amount, 0) AS DECIMAL(38, 4))"));
        assert!(sql.contains("(1::HUGEINT << 40)"));
        assert!(sql.contains("CASE WHEN COUNT(amount) = 0 THEN NULL"));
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
        assert!(sql.contains("NULLIF(COUNT(DISTINCT"));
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
        assert!(sql.contains("HASH(CONCAT("));
        assert!(sql.contains("CAST(COALESCE(o.amount, 0) AS DECIMAL(38, 4))"));
    }

    #[test]
    fn test_symmetric_sum_uses_exact_decimals_and_null_semantics() {
        let duck = build_symmetric_aggregate_sql(
            "amount",
            "order_id",
            SymmetricAggType::Sum,
            None,
            SqlDialect::DuckDB,
        );
        assert!(duck.contains("CASE WHEN COUNT(amount) = 0 THEN NULL"), "{duck}");
        assert!(duck.contains("order_id IS NOT NULL"), "{duck}");
        assert!(!duck.contains("CAST(COALESCE(amount, 0) AS DOUBLE)"), "{duck}");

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
        assert!(ch.contains("toDecimal128") || ch.contains("toInt128"), "{ch}");

        let spark = build_symmetric_aggregate_sql(
            "amount",
            "order_id",
            SymmetricAggType::Sum,
            None,
            SqlDialect::Spark,
        );
        assert!(spark.contains("DECIMAL(38, 0)"), "{spark}");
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
