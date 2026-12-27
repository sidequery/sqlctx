"""Aggregate each entity once even when a join repeats its row."""

import re
from typing import Literal

# Aggregations that cannot be expressed as a symmetric aggregate under fan-out.
# They have no SUM(DISTINCT hash * M + value) decomposition that survives
# deduplication, so they raise an actionable error rather than emit fake SQL.
_NON_SYMMETRIC_AGGS = {"median", "stddev", "stddev_pop", "variance", "variance_pop"}

_SUPPORTED_SYMMETRIC_DIALECTS = frozenset(
    {"duckdb", "bigquery", "postgres", "snowflake", "clickhouse", "databricks", "spark"}
)

_APPROX_COUNT_DISTINCT_UNSUPPORTED = frozenset({"postgres", "mysql", "sqlite"})

_SIMPLE_IDENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


def _qualify_expression(expr: str, model_alias: str | None, dialect: str) -> str:
    """Prefix column references in ``expr`` with ``model_alias`` without corrupting expressions."""
    if not model_alias:
        return expr
    stripped = expr.strip()
    if stripped == "*":
        return "*"
    if _SIMPLE_IDENT_RE.fullmatch(stripped):
        return f"{model_alias}.{stripped}"
    try:
        import sqlglot
        from sqlglot import exp

        read_dialect = "postgres" if dialect == "postgres" else dialect
        parsed = sqlglot.parse_one(expr, read=read_dialect)
        for col in parsed.find_all(exp.Column):
            if not col.table:
                col.set("table", exp.to_identifier(model_alias))
        return parsed.sql(dialect=read_dialect)
    except Exception:
        return expr


def build_symmetric_aggregate_sql(
    measure_expr: str,
    primary_key: str,
    agg_type: Literal[
        "sum",
        "avg",
        "count",
        "count_distinct",
        "approx_count_distinct",
        "min",
        "max",
        "median",
        "stddev",
        "stddev_pop",
        "variance",
        "variance_pop",
    ],
    model_alias: str | None = None,
    dialect: str = "duckdb",
) -> str:
    """Build SQL for symmetric aggregate to prevent double-counting in fan-out joins.

    Args:
        measure_expr: The measure expression to aggregate (e.g., "amount")
        primary_key: The primary key field to use for deduplication
        agg_type: Type of aggregation (sum, avg, count, count_distinct, approx_count_distinct, min, max)
        model_alias: Optional table/CTE alias to prefix columns
        dialect: SQL dialect (duckdb, bigquery, postgres, snowflake, clickhouse, databricks, spark)

    Returns:
        SQL expression using symmetric aggregates
    """
    if agg_type in _NON_SYMMETRIC_AGGS:
        # median/stddev/variance genuinely cannot be expressed as a symmetric
        # aggregate: there is no SUM(DISTINCT hash * M + value) decomposition that
        # recovers the true result after deduplicating fan-out rows. Erroring is
        # correct; the message names the agg and the concrete workarounds.
        raise ValueError(
            f"{agg_type.upper()} cannot be computed as a symmetric aggregate under a fan-out "
            f"(one-to-many) join, because deduplicating fan-out rows would change the result. "
            f"Restructure the query so '{measure_expr}' is not aggregated across a fan-out join: "
            f"either pre-aggregate the measure to its entity grain (group by the model's primary "
            f"key) before joining, or query this metric without the fan-out dimension/join "
            f"(ungrouped or grouped only by the metric's own model)."
        )

    if agg_type not in {"sum", "avg", "count", "count_distinct", "approx_count_distinct", "min", "max"}:
        raise ValueError(f"Unsupported aggregation type for symmetric aggregates: {agg_type}")

    normalized_dialect = (dialect or "duckdb").strip().lower()
    if normalized_dialect == "postgresql":
        normalized_dialect = "postgres"

    if agg_type == "approx_count_distinct":
        if normalized_dialect in _APPROX_COUNT_DISTINCT_UNSUPPORTED:
            raise ValueError(
                f"APPROX_COUNT_DISTINCT is not natively supported in dialect '{dialect}' for symmetric aggregates"
            )
        if normalized_dialect not in _SUPPORTED_SYMMETRIC_DIALECTS:
            raise ValueError(f"Unsupported dialect for symmetric aggregates: {dialect}")
        measure_col = _qualify_expression(measure_expr, model_alias, normalized_dialect)
        if normalized_dialect == "clickhouse":
            return f"uniq({measure_col})"
        return f"APPROX_COUNT_DISTINCT({measure_col})"

    if normalized_dialect not in _SUPPORTED_SYMMETRIC_DIALECTS:
        raise ValueError(f"Unsupported dialect for symmetric aggregates: {dialect}")

    # Qualify column references if model_alias is provided (handles both plain
    # identifiers and compound expressions like CASE WHEN or arithmetic).
    pk_col = _qualify_expression(primary_key, model_alias, normalized_dialect)
    measure_col = _qualify_expression(measure_expr, model_alias, normalized_dialect)

    if agg_type == "count":
        # COUNT(*) has no per-row value to gate on, so count distinct PKs directly.
        if measure_expr.strip() == "*":
            return f"COUNT(DISTINCT {pk_col})"
        # Otherwise count distinct primary keys, honoring any metric-level filter
        # baked into the raw measure column (NULL for non-matching rows).
        return f"COUNT(DISTINCT CASE WHEN {measure_col} IS NOT NULL THEN {pk_col} END)"

    if agg_type == "count_distinct":
        # Count distinct on the measure itself - no symmetric aggregate needed
        return f"COUNT(DISTINCT {measure_col})"

    if agg_type in ("min", "max"):
        # MIN/MAX are idempotent to fan-out: duplicated rows don't change the result
        return f"{agg_type.upper()}({measure_col})"

    # The measure is functionally dependent on the key. Distinct typed pairs
    # preserve its scale and keep equal amounts from different entities.
    if normalized_dialect == "duckdb":
        return (
            f"LIST_{agg_type.upper()}(LIST_TRANSFORM(LIST(DISTINCT ROW({pk_col}, {measure_col})) "
            f"FILTER (WHERE {pk_col} IS NOT NULL), lambda entity: entity[2]))"
        )
    if normalized_dialect == "clickhouse":
        return (
            f"arrayReduce('{agg_type}OrNull', arrayMap(entity -> entity.2, "
            f"groupUniqArrayIf(tuple({pk_col}, {measure_col}), "
            f"isNotNull({pk_col}) AND isNotNull({measure_col}))))"
        )

    if normalized_dialect in ("spark", "databricks", "snowflake"):
        sum_expr = _sum_distinct_entities(pk_col, measure_col, normalized_dialect)
    else:
        # PostgreSQL numeric and BigQuery BIGNUMERIC have room for the
        # hash offset without trimming the fractional part of the input.
        if normalized_dialect == "bigquery":
            hash_term = (
                f"(CAST(FARM_FINGERPRINT(CAST({pk_col} AS STRING)) AS BIGNUMERIC) * CAST(1000000000000 AS BIGNUMERIC))"
            )
            numeric = "BIGNUMERIC"
        else:
            hash_term = f"(hashtextextended({pk_col}::text, 0)::numeric * 1000000000000)"
            numeric = "numeric"
        coalesced_measure = f"CAST(COALESCE({measure_col}, 0) AS {numeric})"
        sum_expr = (
            f"CASE WHEN COUNT(CASE WHEN {pk_col} IS NOT NULL THEN {measure_col} END) = 0 THEN NULL "
            f"ELSE (SUM(DISTINCT CASE WHEN {pk_col} IS NOT NULL THEN {hash_term} + {coalesced_measure} END) "
            f"- SUM(DISTINCT CASE WHEN {pk_col} IS NOT NULL THEN {hash_term} END)) END"
        )

    if agg_type == "sum":
        return sum_expr

    # agg_type == "avg"
    count_expr = f"COUNT(DISTINCT CASE WHEN {measure_col} IS NOT NULL THEN {pk_col} END)"
    return f"{sum_expr} / NULLIF({count_expr}, 0)"


def _sum_distinct_entities(key: str, value: str, dialect: str) -> str:
    """Reduce distinct pairs with an explicit precision check before fixed-scale arithmetic."""
    valid = f"{key} IS NOT NULL AND {value} IS NOT NULL"
    error = "Symmetric aggregate requires at most 18 fractional digits"
    if dialect == "snowflake":
        # ARRAY_AGG skips SQL NULLs. A nonnumeric VARIANT makes the NUMBER
        # conversion fail with the diagnostic instead of rounding the input.
        total = (
            f"REDUCE(ARRAY_AGG(DISTINCT CASE WHEN {valid} THEN ARRAY_CONSTRUCT({key}, "
            f"IFF({value} <> ROUND({value}, 18), TO_VARIANT('{error}'), TO_VARIANT({value}))) END), "
            "0::NUMBER(38, 18), (acc, entity) -> acc + entity[1]::NUMBER(38, 18))"
        )
    else:
        # Spark needs one spare precision digit for decimal addition. In
        # non-ANSI mode an overflowing cast yields NULL, so check it explicitly.
        total = (
            f"AGGREGATE(COLLECT_SET(NAMED_STRUCT('k', {key}, 'v', {value})) FILTER (WHERE {valid}), "
            "CAST(0 AS DECIMAL(37, 18)), (acc, entity) -> "
            f"CASE WHEN entity.v <> ROUND(entity.v, 18) THEN RAISE_ERROR('{error}') "
            "ELSE COALESCE(CAST(acc + CAST(entity.v AS DECIMAL(37, 18)) AS DECIMAL(37, 18)), "
            "RAISE_ERROR('Symmetric aggregate decimal overflow')) END)"
        )
    return f"CASE WHEN COUNT(CASE WHEN {valid} THEN 1 END) = 0 THEN NULL ELSE {total} END"


def needs_symmetric_aggregate(
    relationship: str,
    is_base_model: bool,
) -> bool:
    """Determine if symmetric aggregates are needed for a join.

    Symmetric aggregates are needed when:
    1. The join creates a one-to-many relationship from the base model
    2. We're aggregating measures from the "one" side while joining the "many" side

    Args:
        relationship: Join relationship type (many_to_one, one_to_many, one_to_one)
        is_base_model: Whether this is the base model in the query

    Returns:
        True if symmetric aggregates should be used
    """
    # If this model is on the "one" side of a one-to-many relationship
    # and other models with one-to-many are also in the query,
    # we need symmetric aggregates
    if relationship == "one_to_many" and is_base_model:
        return True

    return False
