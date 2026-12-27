"""Pre-aggregation definitions for query optimization."""

import re
import time
from dataclasses import dataclass
from datetime import date, datetime
from typing import Any, Literal

from pydantic import BaseModel, Field, PrivateAttr

from sqlctx.core.refresh_transaction import DuckDBTarget, refresh_transaction
from sqlctx.runtime import native_authoring

# Dialects with standard CREATE INDEX support for pre-aggregation tables.
# Snowflake/BigQuery/ClickHouse manage data layout via clustering/sort keys
# instead, so index DDL is skipped for them.
_INDEX_DDL_DIALECTS = {"duckdb", "postgres"}
_BACKSLASH_ESCAPE_DIALECTS = frozenset({"bigquery", "snowflake", "clickhouse", "databricks", "spark", "mysql", "hive"})
_BACKTICK_IDENT_DIALECTS = frozenset({"bigquery", "clickhouse", "databricks", "spark", "mysql"})
_SIMPLE_IDENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_INTERVAL_RE = re.compile(
    r"^\s*\d+(?:\.\d+)?\s+(?:second|minute|hour|day|week|month|quarter|year)s?"
    r"(?:\s+\d+(?:\.\d+)?\s+(?:second|minute|hour|day|week|month|quarter|year)s?)*\s*$",
    re.IGNORECASE,
)


def _parse_table_identifier_parts(table_name: str) -> list[tuple[str, bool]]:
    """Strictly parse 1-3 dot-separated SQL identifier parts, rejecting SQL injection."""
    if not isinstance(table_name, str) or not table_name.strip() or "\x00" in table_name:
        raise ValueError(f"Invalid SQL table identifier: {table_name!r}")
    text = table_name.strip()
    n = len(text)
    i = 0
    parts: list[tuple[str, bool]] = []
    while i < n:
        ch = text[i]
        if ch in ('"', "`"):
            quote = ch
            i += 1
            buf: list[str] = []
            closed = False
            while i < n:
                if text[i] == quote:
                    if i + 1 < n and text[i + 1] == quote:
                        buf.append(quote)
                        i += 2
                        continue
                    closed = True
                    i += 1
                    break
                buf.append(text[i])
                i += 1
            if not closed or not buf:
                raise ValueError(f"Invalid quoted SQL identifier: {table_name!r}")
            parts.append(("".join(buf), True))
        else:
            start = i
            while i < n and text[i] != ".":
                i += 1
            raw_part = text[start:i]
            if not _SIMPLE_IDENT_RE.fullmatch(raw_part):
                raise ValueError(f"Invalid SQL identifier segment {raw_part!r} in {table_name!r}")
            parts.append((raw_part, False))
        if i < n:
            if text[i] != "." or i + 1 >= n:
                raise ValueError(f"Invalid SQL table identifier: {table_name!r}")
            i += 1
    if not (1 <= len(parts) <= 3):
        raise ValueError(f"SQL table identifier must have 1 to 3 parts: {table_name!r}")
    return parts


def _quote_ident(name: str, dialect: str | None = None, *, always_quote: bool = True) -> str:
    if not isinstance(name, str) or not name or "\x00" in name:
        raise ValueError(f"Invalid SQL identifier: {name!r}")
    if not always_quote and _SIMPLE_IDENT_RE.fullmatch(name):
        return name
    d = (dialect or "").strip().lower()
    if d in _BACKTICK_IDENT_DIALECTS:
        if d == "bigquery":
            escaped = name.replace("\\", "\\\\").replace("`", "\\`")
        else:
            escaped = name.replace("`", "``")
        return f"`{escaped}`"
    escaped = name.replace('"', '""')
    return f'"{escaped}"'


def _quote_table_name(table_name: str, dialect: str | None = None, *, suffix: str = "") -> str:
    parts = _parse_table_identifier_parts(table_name)
    rendered: list[str] = []
    for idx, (part_name, was_quoted) in enumerate(parts):
        if idx == len(parts) - 1 and suffix:
            part_name = f"{part_name}{suffix}"
        rendered.append(
            _quote_ident(part_name, dialect, always_quote=was_quoted or not _SIMPLE_IDENT_RE.fullmatch(part_name))
        )
    return ".".join(rendered)


def _quote_column_name(column: str, dialect: str | None = None) -> str:
    parts = _parse_table_identifier_parts(column)
    if len(parts) != 1:
        raise ValueError(f"Invalid SQL column identifier: {column!r}")
    name, quoted = parts[0]
    if not quoted:
        if dialect in ("postgres", "postgresql"):
            name = name.lower()
        elif dialect == "snowflake":
            name = name.upper()
    return _quote_ident(name, dialect)


def _sql_string_literal(value: Any, dialect: str | None = None) -> str:
    """Escape a value as a SQL single-quoted string literal unconditionally."""
    text = str(value)
    d = (dialect or "").strip().lower()
    if d in _BACKSLASH_ESCAPE_DIALECTS:
        text = text.replace("\\", "\\\\")
    return "'" + text.replace("'", "''") + "'"


def _validate_interval(value: str, label: str) -> str:
    if not isinstance(value, str) or not _INTERVAL_RE.fullmatch(value):
        raise ValueError(f"Invalid {label} interval: {value!r}")
    return " ".join(value.split())


def _validate_timestamp_literal(value: Any, label: str) -> str:
    if isinstance(value, datetime):
        return value.isoformat(sep=" ")
    if isinstance(value, date):
        return value.isoformat()
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"Invalid {label} timestamp: {value!r}")
    stripped = value.strip()
    try:
        datetime.fromisoformat(stripped)
    except ValueError as exc:
        raise ValueError(f"Invalid {label} timestamp: {value!r}") from exc
    return stripped


def _postgres_target(connection: Any, table_name: str) -> str | None:
    """Resolve search_path and quoted names exactly as PostgreSQL resolves the DML."""
    name = _sql_string_literal(_quote_table_name(table_name, "postgres"), "postgres")
    row = connection.execute(
        "SELECT n.nspname, c.relname FROM pg_catalog.pg_class AS c "
        "JOIN pg_catalog.pg_namespace AS n ON n.oid = c.relnamespace "
        f"WHERE c.oid = pg_catalog.to_regclass({name})"
    ).fetchone()
    if row is None:
        return None
    return f"{_quote_ident(row[0])}.{_quote_ident(row[1])}"


def _table_exists_non_duckdb(connection: Any, quoted_table: str) -> bool:
    """Check relation existence without aborting active transactions."""
    savepoint = "sqlctx_exists_probe"
    used_savepoint = False
    try:
        connection.execute(f"SAVEPOINT {savepoint}")
        used_savepoint = True
    except Exception:
        used_savepoint = False

    try:
        connection.execute(f"SELECT 1 FROM {quoted_table} LIMIT 1")
        if used_savepoint:
            try:
                connection.execute(f"RELEASE SAVEPOINT {savepoint}")
            except Exception:
                pass
        return True
    except Exception:
        if used_savepoint:
            try:
                connection.execute(f"ROLLBACK TO SAVEPOINT {savepoint}")
                connection.execute(f"RELEASE SAVEPOINT {savepoint}")
            except Exception:
                pass
        return False


class RefreshKey(BaseModel):
    """Refresh strategy configuration for pre-aggregations."""

    every: str | None = Field(None, description="Refresh interval (e.g., '1 hour', '1 day', '30 minutes')")
    sql: str | None = Field(None, description="SQL query that returns a value to trigger refresh when changed")
    incremental: bool = Field(False, description="Whether to use incremental refresh (only update changed partitions)")
    update_window: str | None = Field(
        None, description="Time window to refresh incrementally (e.g., '7 day', '1 month')"
    )


class Index(BaseModel):
    """Index definition for pre-aggregation performance."""

    name: str = Field(..., description="Index name")
    columns: list[str] = Field(..., description="Columns to index")
    type: Literal["regular", "aggregate"] = Field("regular", description="Index type")


class PreAggregation(BaseModel):
    """Pre-aggregation definition for automatic query optimization.

    Pre-aggregations are materialized rollup tables that store pre-computed
    aggregations. The query engine automatically routes queries to matching
    pre-aggregations for significant performance improvements.

    Example:
        >>> PreAggregation(
        ...     name="daily_rollup",
        ...     measures=["count", "revenue"],
        ...     dimensions=["status", "region"],
        ...     time_dimension="created_at",
        ...     granularity="day",
        ...     partition_granularity="month",
        ...     refresh_key=RefreshKey(every="1 hour", incremental=True)
        ... )
    """

    name: str = Field(..., description="Unique pre-aggregation name")

    type: Literal["rollup", "original_sql", "rollup_join", "lambda"] = Field(
        "rollup", description="Pre-aggregation type"
    )
    sql: str | None = Field(None, description="SQL for original_sql or custom pre-aggregation definitions")

    # Rollup configuration
    measures: list[str] | None = Field(None, description="Measures to pre-aggregate (e.g., ['count', 'revenue'])")
    dimensions: list[str] | None = Field(None, description="Dimensions to group by (e.g., ['status', 'region'])")
    time_dimension: str | None = Field(None, description="Time dimension for temporal grouping")
    granularity: Literal["second", "minute", "hour", "day", "week", "month", "quarter", "year"] | None = Field(
        None, description="Time granularity for aggregation"
    )

    # Lambda (rollupLambda) configuration: union of a batch rollup with fresher data.
    rollups: list[str] | None = Field(
        None,
        description=(
            "For type='lambda' (Cube rollupLambda): the constituent rollups this lambda unions. Stored for "
            "round-trip; query routing matches this lambda directly on its own measures/dimensions/granularity."
        ),
    )
    union_with_source_data: bool = Field(
        False,
        description=(
            "For type='lambda': when True (and build_range_end is set), serve a query as a UNION of the batch "
            "rollup table (buckets before build_range_end) with a fresh aggregation of source rows at/after "
            "build_range_end, re-aggregated at the query grain."
        ),
    )

    # Partitioning
    partition_granularity: Literal["day", "week", "month", "quarter", "year"] | None = Field(
        None, description="Partition size for incremental refresh"
    )

    # Refresh strategy
    refresh_key: RefreshKey | None = Field(None, description="Refresh strategy configuration")
    scheduled_refresh: bool = Field(True, description="Whether to enable scheduled refresh")

    # Performance
    indexes: list[Index] | None = Field(None, description="Index definitions for query performance")

    # Build range (for historical data)
    build_range_start: str | None = Field(None, description="SQL expression for start of data range to aggregate")
    build_range_end: str | None = Field(None, description="SQL expression for end of data range to aggregate")
    # A declared build range is metadata. Explicit build_partitions arguments
    # can restrict the image produced by this instance.
    _partial_build: bool = PrivateAttr(default=False)
    meta: dict[str, Any] | None = Field(None, description="Adapter-specific metadata payload")

    def get_table_name(self, model_name: str, database: str | None = None, schema: str | None = None) -> str:
        """Generate the physical table name for this pre-aggregation.

        Args:
            model_name: Name of the base model
            database: Optional database name (for cross-database queries)
            schema: Optional schema name (for schema-qualified tables)

        Returns:
            Qualified table name in format: [database.][schema.]{model_name}_preagg_{preagg_name}
        """
        import re

        # Validate identifiers to prevent SQL injection
        for name, label in [(model_name, "model"), (self.name, "preagg")]:
            if not re.match(r"^[a-zA-Z_][a-zA-Z0-9_]*$", name):
                raise ValueError(f"Invalid {label} name for table generation: {name}")
        if schema and not re.match(r"^[a-zA-Z_][a-zA-Z0-9_.]*$", schema):
            raise ValueError(f"Invalid schema name: {schema}")
        if database and not re.match(r"^[a-zA-Z_][a-zA-Z0-9_.]*$", database):
            raise ValueError(f"Invalid database name: {database}")

        table_name = f"{model_name}_preagg_{self.name}"

        # Build fully qualified name if database/schema provided
        if schema:
            table_name = f"{schema}.{table_name}"
        if database:
            table_name = f"{database}.{table_name}"

        return table_name

    @staticmethod
    def _bind_source_expression(model: Any, expression: str) -> str:
        """Resolve model placeholders without rewriting SQL literals or comments."""
        if native_authoring():
            from sqlctx_rs import rollup_bind_source

            return rollup_bind_source(expression, "t" if model.sql else model.table, not model.sql)

        from sqlctx.sql.fragment import replace_outside_sql_protected

        # Placeholders are protected tokens, so resolve the token before removing
        # its qualifier for table sources (the normal query compiler's convention).
        marker = "__sqlctx_source"
        while marker in expression:
            marker += "_"
        expression = replace_outside_sql_protected(expression, "{model}", marker)
        expression = replace_outside_sql_protected(expression, marker + ".", "t." if model.sql else "")
        return replace_outside_sql_protected(expression, marker, "t" if model.sql else model.table)

    def generate_materialization_sql(self, model: Any, partition_filter: str | None = None) -> str:
        """Generate SQL to materialize this pre-aggregation.

        Args:
            model: The Model object that owns this pre-aggregation

        Returns:
            SQL query to create/populate the pre-aggregation table

        Example:
            >>> preagg = PreAggregation(
            ...     name="daily",
            ...     measures=["count", "revenue"],
            ...     dimensions=["status"],
            ...     time_dimension="created_at",
            ...     granularity="day"
            ... )
            >>> sql = preagg.generate_materialization_sql(model)
            # Returns:
            # SELECT
            #   DATE_TRUNC('day', created_at) as created_at_day,
            #   status,
            #   COUNT(*) as count_raw,
            #   SUM(amount) as revenue_raw
            # FROM orders
            # GROUP BY 1, 2
        """
        invariant_filters = [
            self._bind_source_expression(model, predicate).strip()
            for predicate in getattr(model, "invariant_filters", [])
            if predicate.strip()
        ]

        # original_sql pre-aggregations stage the cube's base query verbatim (no
        # GROUP BY) so heavier rollups or ad-hoc queries can build on a
        # materialized base instead of re-running it. They are not aggregation
        # rollups, so the matcher never routes metric queries to them directly.
        if self.type == "original_sql":
            if self.sql and "{model}" not in self.sql and not invariant_filters:
                return self.sql
            base_sql = getattr(model, "sql", None)
            scoped = bool(base_sql or invariant_filters)
            if not base_sql or invariant_filters:
                source = f"({base_sql}) AS t" if base_sql else model.table
                where = " AND ".join(f"({predicate})" for predicate in invariant_filters)
                base_sql = f"SELECT * FROM {source}" + (f"\nWHERE {where}" if where else "")
            if not self.sql:
                return base_sql

            # Cube's {model} can be both a source and a qualifier. A quoted
            # literal or comment is neither and cannot establish filter scope.
            owner = f"{model.name}__base" if scoped else model.table or ""
            if native_authoring():
                from sqlctx_rs import rollup_bind_source

                bound = rollup_bind_source(self.sql, owner, False)
            else:
                from sqlctx.sql.fragment import replace_outside_sql_protected

                bound = replace_outside_sql_protected(self.sql, "{model}", owner)
            if bound != self.sql and not owner:
                raise ValueError(f"Pre-aggregation '{self.name}' needs a table or SQL source for {{model}}")
            if bound == self.sql and invariant_filters:
                raise ValueError(
                    f"Pre-aggregation '{self.name}' has custom original_sql without a {{model}} "
                    "source placeholder, so model invariant filters cannot be proven to apply"
                )
            if scoped and bound != self.sql:
                return f"WITH {owner} AS (\n{base_sql}\n)\n{bound}"
            return bound

        output_columns = list(self.dimensions or [])
        if self.time_dimension and self.granularity:
            output_columns.append(f"{self.time_dimension}_{self.granularity}")
        output_columns.extend(f"{measure}_raw" for measure in self.measures or [])
        if len({column.lower() for column in output_columns}) != len(output_columns):
            raise ValueError(f"Pre-aggregation '{self.name}' has colliding dimension and aggregate state columns")

        select_exprs = []
        group_by_positions = []
        pos = 1

        # Add time dimension with granularity
        if self.time_dimension and self.granularity:
            time_dim = model.get_dimension(self.time_dimension)
            if time_dim:
                if time_dim.window:
                    raise ValueError(
                        f"Cannot use window dimension '{self.time_dimension}' as time_dimension "
                        f"in pre-aggregation '{self.name}': window functions are incompatible "
                        f"with GROUP BY in rollup materialization"
                    )
                col_name = f"{self.time_dimension}_{self.granularity}"
                time_expr = self._bind_source_expression(model, time_dim.sql_expr)
                select_exprs.append(f"DATE_TRUNC('{self.granularity}', {time_expr}) as {col_name}")
                group_by_positions.append(str(pos))
                pos += 1

        # Add dimensions (reject window dimensions - incompatible with GROUP BY)
        if self.dimensions:
            for dim_name in self.dimensions:
                dim = model.get_dimension(dim_name)
                if dim:
                    if dim.window:
                        raise ValueError(
                            f"Cannot use window dimension '{dim_name}' in pre-aggregation "
                            f"'{self.name}': window functions are incompatible with "
                            f"GROUP BY in rollup materialization"
                        )
                    dim_expr = self._bind_source_expression(model, dim.sql_expr)
                    select_exprs.append(f"{dim_expr} as {dim_name}")
                    group_by_positions.append(str(pos))
                    pos += 1

        # Add measures (aggregations)
        if self.measures:
            for measure_name in self.measures:
                measure = model.get_metric(measure_name)
                if measure:
                    if measure.agg is None:
                        # Measures without a plain aggregation are not materializable rollup
                        # columns: derived measures are computed at query time from their
                        # dependencies, and complete-expression measures (number_agg /
                        # PERCENTILE) are not re-aggregatable. Skip them (the matcher likewise
                        # never routes complete-expression measures to a rollup).
                        continue
                    # Generate aggregation expression. Metric filters belong inside
                    # the aggregate input, exactly as they do for live queries; a
                    # rollup must never materialize an unfiltered value for a
                    # filtered semantic metric.
                    agg_type = {"variance_pop": "VAR_POP"}.get(measure.agg, measure.agg.upper())
                    filter_sql = " AND ".join(
                        f"({self._bind_source_expression(model, condition)})"
                        for condition in (measure.filters or [])
                        if condition and condition.strip()
                    )
                    measure_input = self._bind_source_expression(model, measure.sql_expr)
                    is_count_star = agg_type == "COUNT" and (not measure.sql or measure.sql.strip() == "*")
                    if filter_sql:
                        if is_count_star:
                            measure_input = f"CASE WHEN {filter_sql} THEN 1 ELSE NULL END"
                        else:
                            measure_input = f"CASE WHEN {filter_sql} THEN {measure_input} ELSE NULL END"

                    if is_count_star and not filter_sql:
                        # COUNT(*) case
                        select_exprs.append(f"COUNT(*) as {measure_name}_raw")
                    elif is_count_star:
                        select_exprs.append(f"COUNT({measure_input}) as {measure_name}_raw")
                    elif agg_type == "AVG":
                        # Store AVG as additive sum state. A compatible count
                        # measure must also be present before query planning can
                        # roll this up safely.
                        select_exprs.append(f"SUM({measure_input}) as {measure_name}_raw")
                    elif agg_type == "COUNT_DISTINCT":
                        select_exprs.append(f"COUNT(DISTINCT {measure_input}) as {measure_name}_raw")
                    else:
                        select_exprs.append(f"{agg_type}({measure_input}) as {measure_name}_raw")

        # A rollup that projects nothing would render "SELECT  FROM ... GROUP BY " (invalid
        # SQL). This happens when its measures are all non-materializable (agg=None: derived or
        # complete-expression like number_agg/PERCENTILE) and it declares no dimensions or time
        # dimension. Reject it explicitly so the refresh command surfaces a clear error instead
        # of a database parse failure.
        if not select_exprs:
            raise ValueError(
                f"Pre-aggregation '{self.name}' has no materializable columns: its measures are all "
                f"non-aggregatable (derived or complete-expression) and it declares no dimensions or "
                f"time dimension. Add a plain aggregate measure or a dimension, or drop this rollup."
            )

        # Build FROM clause
        if model.sql:
            from_clause = f"({model.sql}) AS t"
        else:
            from_clause = model.table

        # Build SQL. partition_filter constrains the source rows to a single time
        # bucket so partitioned builds materialize one table per partition.
        select_str = ",\n  ".join(select_exprs)
        group_by_str = ", ".join(group_by_positions)
        source_filters = [*invariant_filters]
        if partition_filter:
            source_filters.append(self._bind_source_expression(model, partition_filter))
        where_clause = (
            "\nWHERE " + " AND ".join(f"({predicate})" for predicate in source_filters) if source_filters else ""
        )

        sql = f"""SELECT
  {select_str}
FROM {from_clause}{where_clause}"""
        if group_by_str:
            sql += f"\nGROUP BY {group_by_str}"

        return sql

    def build_partitions(
        self,
        connection: Any,
        model: Any,
        *,
        database: str | None = None,
        schema: str | None = None,
        lookback: str | None = None,
        build_range_start: Any | None = None,
        build_range_end: Any | None = None,
        full_rebuild: bool = False,
    ) -> list[str]:
        """Materialize a partitioned pre-aggregation as one table per time bucket.

        Builds (or rebuilds) a physical table for each ``partition_granularity``
        time bucket present in the source data, then (re)creates a covering view
        named like the non-partitioned table so query routing reads all partitions
        transparently and the engine prunes by the query's time filter.

        When ``full_rebuild`` is True, every bucket in range is rebuilt and any
        partition table whose bucket is no longer in the source is dropped, so the
        covering view never returns stale data. Otherwise only partitions inside the
        ``lookback`` (or a declared ``refresh_key.update_window``) are rebuilt and
        older partitions are preserved as immutable history. Build-range bounds
        select whole overlapping partitions, including partial boundary buckets.

        On DuckDB the partition tables and covering view publish in one
        transaction. An existing transaction remains under caller control.
        The view's name and timestamped partition names are reserved in
        its destination schema, even if a temporary object has the same name.

        Returns the list of partition table names that were (re)built.
        """
        view_name = self.get_table_name(model.name, database=database, schema=schema)
        with refresh_transaction(connection, view_name) as target:
            published = self._build_partitions(
                connection,
                model,
                view_name,
                target=target,
                database=database,
                schema=schema,
                lookback=lookback,
                build_range_start=build_range_start,
                build_range_end=build_range_end,
                full_rebuild=full_rebuild,
            )
        if build_range_start is not None or build_range_end is not None:
            self._partial_build = True
        elif full_rebuild or not (lookback or (self.refresh_key and self.refresh_key.update_window)):
            self._partial_build = False
        return published

    def _build_partitions(
        self,
        connection: Any,
        model: Any,
        view_name: str,
        *,
        target: DuckDBTarget | None,
        database: str | None,
        schema: str | None,
        lookback: str | None,
        build_range_start: Any | None,
        build_range_end: Any | None,
        full_rebuild: bool,
    ) -> list[str]:
        if not self.partition_granularity:
            raise ValueError(f"Pre-aggregation '{self.name}' has no partition_granularity to build")
        if not (self.time_dimension and self.granularity):
            raise ValueError(f"Partitioned pre-aggregation '{self.name}' requires time_dimension and granularity")

        time_dim = model.get_dimension(self.time_dimension)
        if not time_dim:
            raise ValueError(f"Unknown time_dimension '{self.time_dimension}' on model '{model.name}'")
        time_expr = self._bind_source_expression(model, time_dim.sql_expr)
        from_clause = f"({model.sql}) AS t" if model.sql else model.table
        pg = self.partition_granularity

        # A declared update_window is the default reprocessing window for incremental
        # builds; a full rebuild ignores it and rebuilds every bucket in range.
        if full_rebuild:
            lookback = None
        elif lookback is None and self.refresh_key and self.refresh_key.update_window:
            lookback = self.refresh_key.update_window

        start_literal = (
            _sql_string_literal(_validate_timestamp_literal(build_range_start, "build_range_start"))
            if build_range_start is not None
            else None
        )
        end_literal = (
            _sql_string_literal(_validate_timestamp_literal(build_range_end, "build_range_end"))
            if build_range_end is not None
            else None
        )
        lookback_literal = (
            _sql_string_literal(_validate_interval(lookback, "lookback")) if lookback is not None else None
        )

        # Compare and name complete buckets in the connection's local timestamp
        # domain. This also gives TIMESTAMPTZ buckets stable suffixes without
        # timezone-offset digits and keeps lookback comparisons type-compatible.
        bucket_expr = f"CAST(DATE_TRUNC('{pg}', {time_expr}) AS TIMESTAMP)"
        range_preds = [
            f"({self._bind_source_expression(model, predicate).strip()})"
            for predicate in getattr(model, "invariant_filters", [])
            if predicate.strip()
        ]
        if start_literal is not None:
            range_preds.append(f"({bucket_expr} >= DATE_TRUNC('{pg}', TIMESTAMP {start_literal}))")
        if end_literal is not None:
            range_preds.append(f"({bucket_expr} < TIMESTAMP {end_literal})")
        range_where = (" WHERE " + " AND ".join(range_preds)) if range_preds else ""

        # Discover the buckets present in the source data (including NULL timestamps).
        bucket_rows = connection.execute(
            f"SELECT DISTINCT {bucket_expr} AS bucket FROM {from_clause}{range_where} ORDER BY 1"
        ).fetchall()
        buckets = [row[0] for row in bucket_rows if row[0] is not None]
        has_null_bucket = any(row[0] is None for row in bucket_rows)

        # With a lookback, only rebuild buckets at/after the cutoff (immutable history).
        cutoff = None
        if lookback_literal is not None:
            cutoff_row = connection.execute(
                f"SELECT DATE_TRUNC('{pg}', CAST(CURRENT_TIMESTAMP AS TIMESTAMP) - INTERVAL {lookback_literal})"
            ).fetchone()
            cutoff = cutoff_row[0] if cutoff_row else None

        quoted_view_name = target.sql() if target else _quote_table_name(view_name)

        def partition_name(key: str) -> str:
            return target.sql(f"_p{key}") if target else _quote_table_name(view_name, suffix=f"_p{key}")

        built: list[str] = []
        published_names = []
        for bucket in buckets:
            if cutoff is not None and bucket < cutoff:
                continue
            key = re.sub(r"[^0-9]", "", str(bucket)) or "0"
            part_name = partition_name(key)
            bucket_literal = _sql_string_literal(bucket)
            partition_filter = f"{bucket_expr} = TIMESTAMP {bucket_literal}"
            source_sql = self.generate_materialization_sql(model, partition_filter=partition_filter)
            connection.execute(f"DROP TABLE IF EXISTS {part_name}")
            connection.execute(f"CREATE TABLE {part_name} AS {source_sql}")
            built.append(part_name)
            published_names.append(f"{view_name}_p{key}")

        # A plain "_pnull" suffix collides with the public rollup name
        # "<name>_pnull". Reserve a suffix outside the rollup identifier grammar.
        null_suffix = "$_pnull"
        null_table = target.sql(null_suffix) if target else _quote_table_name(view_name, suffix=null_suffix)
        if has_null_bucket:
            part_name = null_table
            source_sql = self.generate_materialization_sql(model, partition_filter=f"{time_expr} IS NULL")
            connection.execute(f"DROP TABLE IF EXISTS {part_name}")
            connection.execute(f"CREATE TABLE {part_name} AS {source_sql}")
            built.append(part_name)
            published_names.append(f"{view_name}{null_suffix}")

        # Limit discovery to this catalog and schema. An unrelated table such
        # as <name>_preview must never enter the union or be dropped as stale.
        if target:
            database, schema = target.catalog, target.schema
        elif schema and "." in schema:
            database, schema = schema.rsplit(".", 1)
        catalog_sql = _sql_string_literal(database) if database else "current_database()"
        schema_sql = _sql_string_literal(schema) if schema else "current_schema()"
        relations = connection.execute(
            "SELECT table_name, table_type FROM information_schema.tables "
            f"WHERE lower(table_catalog) = lower({catalog_sql}) AND lower(table_schema) = lower({schema_sql})"
        ).fetchall()
        unqualified = (target.name if target else _parse_table_identifier_parts(view_name)[-1][0]).lower()
        prefix = f"{unqualified}_p"
        existing: dict[str, datetime | None] = {}
        prior_type = None
        for name, kind in relations:
            if name.lower() == unqualified:
                prior_type = kind
            if kind == "BASE TABLE" and name.lower() == unqualified + null_suffix:
                existing[null_table] = None
                continue
            if kind != "BASE TABLE" or not name.lower().startswith(prefix):
                continue
            key = name[len(prefix) :]
            # Legacy suffixes may include a timezone offset after the local timestamp.
            if not re.fullmatch(r"[0-9]{8}|[0-9]{14}|[0-9]{18}|[0-9]{20}", key):
                continue
            try:
                existing[partition_name(key)] = datetime.strptime(key[:14].ljust(14, "0"), "%Y%m%d%H%M%S")
            except ValueError:
                continue

        if full_rebuild:
            # A full rebuild reflects exactly the current source buckets: drop partitions
            # whose bucket is no longer present so the covering view returns no stale data.
            for stale_table in sorted(existing.keys() - set(built)):
                connection.execute(f"DROP TABLE IF EXISTS {stale_table}")
            partition_tables = sorted(built)
        else:
            # Buckets absent from source inside the refreshed window must disappear.
            # The suffix encodes the bucket, including for empty physical partitions.
            # Preserve only history outside the requested window/range.
            stale = set()
            for table in existing.keys() - set(built):
                bucket = existing[table]
                if bucket is None:
                    # _pnull is not bounded by timestamp cutoffs; drop it if unbounded
                    # discovery showed no NULL rows remain in source.
                    if start_literal is None and end_literal is None:
                        connection.execute(f"DROP TABLE IF EXISTS {table}")
                        stale.add(table)
                    continue
                bucket_literal = _sql_string_literal(bucket)
                bounds = []
                if cutoff is not None:
                    cutoff_literal = _sql_string_literal(cutoff)
                    bounds.append(f"TIMESTAMP {bucket_literal} >= TIMESTAMP {cutoff_literal}")
                if start_literal is not None:
                    bounds.append(f"TIMESTAMP {bucket_literal} >= DATE_TRUNC('{pg}', TIMESTAMP {start_literal})")
                if end_literal is not None:
                    bounds.append(f"TIMESTAMP {bucket_literal} < TIMESTAMP {end_literal}")
                in_window = not bounds or connection.execute("SELECT " + " AND ".join(bounds)).fetchone()[0]
                if in_window:
                    connection.execute(f"DROP TABLE IF EXISTS {table}")
                    stale.add(table)
            partition_tables = sorted((existing.keys() - stale) | set(built))

        # Even an empty rebuild must retire the old view or non-partitioned
        # table. Drop its actual type so a failed DDL statement aborts publication.
        if prior_type is not None:
            relation = "VIEW" if prior_type == "VIEW" else "TABLE"
            connection.execute(f"DROP {relation} {quoted_view_name}")
        if partition_tables:
            union_sql = "\nUNION ALL\n".join(f"SELECT * FROM {table}" for table in partition_tables)
            connection.execute(f"CREATE VIEW {quoted_view_name} AS {union_sql}")

        return published_names

    def refresh(
        self,
        connection: Any,
        source_sql: str,
        table_name: str,
        mode: Literal["auto", "full", "incremental", "merge", "engine"] | None = None,
        watermark_column: str | None = None,
        lookback: str | None = None,
        from_watermark: Any | None = None,
        to_watermark: Any | None = None,
        dialect: str | None = None,
        model: Any | None = None,
        database: str | None = None,
        schema: str | None = None,
        align_watermark_to_grain: bool = False,
        bootstrap_source_sql: str | None = None,
    ) -> "RefreshResult":
        """Refresh pre-aggregation (STATELESS).

        This method is designed to be called by external orchestrators (Airflow, Dagster, cron).
        sqlctx provides HOW to refresh, not WHEN - scheduling is handled externally.

        Manual DuckDB refreshes publish atomically. An existing transaction
        remains caller-owned and must be rolled back on failure. On a writer
        conflict retry in a fresh transaction to read the current watermark.

        Args:
            connection: Database connection to execute SQL
            source_sql: SQL query to populate the pre-aggregation
            table_name: Physical table name for the pre-aggregation
            mode: Refresh mode - 'full', 'incremental', or 'merge'. If None, infers from config
            watermark_column: Column to use for incremental refresh (required for incremental/merge)
            lookback: Time interval to reprocess (e.g., '7 days', '2 hours') for late-arriving data.
                Defaults to refresh_key.update_window when omitted.
            from_watermark: Starting watermark (optional, derived from table if None).
                With an explicit append start the caller controls the source
                predicate and must advance the bound after a successful write.
                Use merge for replayable backfills.
            to_watermark: Inclusive upper bound for incremental and merge
                refreshes. No upper bound is added when omitted.
            align_watermark_to_grain: Round lookback boundaries down to this
                rollup's granularity for both source selection and replacement.
                Enable when watermark_column stores complete rollup buckets.
            bootstrap_source_sql: Unbounded source used for incremental/merge
                initialization when no target watermark exists. Explicit
                from_watermark values still take precedence.

        Returns:
            RefreshResult with refresh statistics

        Examples:
            # Full refresh (truncate and reload)
            >>> result = preagg.refresh(
            ...     connection=conn,
            ...     source_sql="SELECT date, SUM(revenue) as revenue FROM orders GROUP BY date",
            ...     table_name="orders_preagg_daily",
            ...     mode="full"
            ... )

            # Incremental append (stateless - derives watermark from table)
            >>> result = preagg.refresh(
            ...     connection=conn,
            ...     source_sql="SELECT date, SUM(revenue) as revenue FROM orders WHERE date > {WATERMARK} GROUP BY date",
            ...     table_name="orders_preagg_daily",
            ...     mode="incremental",
            ...     watermark_column="date"
            ... )

            # Incremental with lookback (reprocess last 7 days)
            >>> result = preagg.refresh(
            ...     connection=conn,
            ...     source_sql="SELECT date, SUM(revenue) as revenue FROM orders WHERE date >= {WATERMARK} GROUP BY date",
            ...     table_name="orders_preagg_daily",
            ...     mode="incremental",
            ...     watermark_column="date",
            ...     lookback="7 days"
            ... )

            # Merge/upsert strategy (idempotent)
            >>> result = preagg.refresh(
            ...     connection=conn,
            ...     source_sql="SELECT date, region, SUM(revenue) as revenue FROM orders WHERE date >= {WATERMARK} GROUP BY date, region",
            ...     table_name="orders_preagg_daily",
            ...     mode="merge",
            ...     watermark_column="date",
            ...     lookback="7 days"
            ... )

            # Airflow DAG example
            >>> from airflow import DAG
            >>> from airflow.operators.python import PythonOperator
            >>>
            >>> def refresh_preagg():
            ...     # Stateless - watermark stored in XCom or derived from table
            ...     result = preagg.refresh(
            ...         connection=get_connection(),
            ...         source_sql=sql,
            ...         table_name=table,
            ...         mode="incremental",
            ...         watermark_column="created_at"
            ...     )
            ...     return result.new_watermark  # Store for next run
            >>>
            >>> with DAG("refresh_preaggs", schedule="0 * * * *") as dag:
            ...     refresh_task = PythonOperator(
            ...         task_id="refresh_daily_rollup",
            ...         python_callable=refresh_preagg
            ...     )

            # Dagster asset example
            >>> from dagster import asset, OpExecutionContext
            >>>
            >>> @asset
            >>> def daily_orders_rollup(context: OpExecutionContext):
            ...     last_watermark = context.resources.watermark_store.get("daily_orders")
            ...     result = preagg.refresh(
            ...         connection=context.resources.db,
            ...         source_sql=sql,
            ...         table_name="orders_preagg_daily",
            ...         mode="incremental",
            ...         watermark_column="created_at",
            ...         from_watermark=last_watermark
            ...     )
            ...     context.resources.watermark_store.set("daily_orders", result.new_watermark)
            ...     return result

            # Cron script example
            >>> #!/usr/bin/env python
            >>> # Run every hour via cron: 0 * * * * /path/to/refresh_preaggs.py
            >>> import duckdb
            >>> from sqlctx.core.pre_aggregation import PreAggregation
            >>>
            >>> conn = duckdb.connect("data.db")
            >>> preagg = PreAggregation(name="daily_rollup", ...)
            >>> result = preagg.refresh(
            ...     connection=conn,
            ...     source_sql=sql,
            ...     table_name="orders_preagg_daily",
            ...     mode="incremental",
            ...     watermark_column="created_at"
            ... )
            >>> print(f"Refreshed {result.rows_inserted} rows in {result.duration_seconds}s")
        """
        start_time = time.time()

        # Partitioned pre-aggregations are materialized as one table per time bucket
        # ``auto`` is the public spelling of definition-driven mode selection;
        # keep ``None`` supported for backwards-compatible Python callers.
        if mode == "auto":
            mode = None

        # plus a covering view; delegate to build_partitions (needs the model).
        if self.partition_granularity:
            if model is None:
                raise ValueError(
                    f"Pre-aggregation '{self.name}' is partitioned (partition_granularity="
                    f"'{self.partition_granularity}'); pass model= to refresh() or call build_partitions() directly."
                )
            # Honor the requested mode: a full refresh rebuilds every partition, while
            # incremental/merge only refresh recent buckets (lookback / update_window).
            effective_mode = mode
            if effective_mode is None:
                effective_mode = "incremental" if (self.refresh_key and self.refresh_key.incremental) else "full"
            self.build_partitions(
                connection,
                model,
                database=database,
                schema=schema,
                lookback=lookback,
                full_rebuild=(effective_mode == "full"),
            )
            return RefreshResult(
                mode="partitioned",
                rows_inserted=-1,
                rows_updated=-1,
                new_watermark=None,
                duration_seconds=time.time() - start_time,
                timestamp=datetime.now(),
            )

        # Infer mode from config if not specified
        if mode is None:
            if self.refresh_key and self.refresh_key.incremental:
                mode = "incremental"
            else:
                mode = "full"

        # A declared refresh_key.update_window is the window to reprocess for
        # late-arriving data. Honor it as the default lookback when the caller did
        # not pass one explicitly (an explicit lookback argument always wins).
        if lookback is None and self.refresh_key and self.refresh_key.update_window:
            lookback = self.refresh_key.update_window

        if mode == "engine":
            if not dialect:
                raise ValueError("dialect required for engine refresh mode")
            rows_inserted, rows_updated, new_watermark = self._refresh_engine(
                connection, source_sql, table_name, dialect
            )
            from sqlctx.core.semantic_layer import notify_connection_mutated

            notify_connection_mutated(connection)
        elif mode in ("full", "incremental", "merge"):
            dialect = (dialect or getattr(connection, "dialect", None) or "").strip().lower()
            # Include bootstrap detection, watermark reads and index creation
            # in the same transaction as the replacement.
            with refresh_transaction(connection, table_name) as target:
                effective_table = target.sql() if target else table_name
                resolved_exists = None
                if target is None and dialect in ("postgres", "postgresql"):
                    resolved = _postgres_target(connection, table_name)
                    resolved_exists = resolved is not None
                    effective_table = resolved or table_name
                if mode == "full":
                    rows_inserted, rows_updated, new_watermark = self._refresh_full(
                        connection, source_sql, effective_table, dialect=dialect
                    )
                elif not watermark_column:
                    raise ValueError(f"watermark_column required for {mode} refresh")
                else:
                    rows_inserted, rows_updated, new_watermark = self._refresh_window(
                        connection,
                        source_sql,
                        effective_table,
                        watermark_column,
                        lookback,
                        from_watermark,
                        to_watermark,
                        merge=mode == "merge",
                        resolved_exists=resolved_exists,
                        target=target,
                        bootstrap_source_sql=bootstrap_source_sql,
                        align_watermark_to_grain=align_watermark_to_grain,
                        dialect=dialect,
                    )
                self._create_indexes(connection, effective_table, dialect)
        else:
            raise ValueError(f"Invalid refresh mode: {mode}")

        duration_seconds = time.time() - start_time

        return RefreshResult(
            mode=mode,
            rows_inserted=rows_inserted,
            rows_updated=rows_updated,
            new_watermark=new_watermark,
            duration_seconds=duration_seconds,
            timestamp=datetime.now(),
        )

    def _create_indexes(self, connection: Any, table_name: str, dialect: str | None) -> None:
        """Emit CREATE INDEX statements for declared indexes (dialect-gated, idempotent).

        Indexes are created only for dialects that support standard secondary
        indexes ({duckdb, postgres}); other engines are skipped silently. Index
        names are namespaced to the table to avoid collisions, and identifiers are
        validated to prevent SQL injection. Uses IF NOT EXISTS so repeated
        incremental/merge refreshes do not error.
        """
        if not self.indexes or dialect not in _INDEX_DDL_DIALECTS:
            return

        parts = _parse_table_identifier_parts(table_name)
        table_base = parts[-1][0]
        quoted_table = _quote_table_name(table_name, dialect)
        for index in self.indexes:
            if not re.fullmatch(r"[a-zA-Z_][a-zA-Z0-9_]*", index.name):
                raise ValueError(f"Invalid index name for DDL generation: {index.name}")
            if not index.columns:
                raise ValueError(f"Index '{index.name}' must specify at least one column")
            index_name = _quote_ident(f"{table_base}_{index.name}", dialect, always_quote=True)
            try:
                columns = ", ".join(_quote_column_name(col, dialect) for col in index.columns)
            except ValueError as exc:
                raise ValueError(f"Invalid index column for DDL generation: {exc}") from exc
            connection.execute(f"CREATE INDEX IF NOT EXISTS {index_name} ON {quoted_table} ({columns})")

    def _get_current_watermark(
        self,
        connection: Any,
        table_name: str,
        watermark_column: str,
        *,
        dialect: str | None = None,
    ) -> Any | None:
        """Get current watermark from table (STATELESS - no metadata table).

        Args:
            connection: Database connection
            table_name: Table to get watermark from
            watermark_column: Column to use as watermark
            dialect: Optional SQL dialect for identifier quoting

        Returns:
            Current max watermark value or None for an empty or all-NULL column.
        """
        quoted_table = _quote_table_name(table_name, dialect)
        quoted_wm = _quote_column_name(watermark_column, dialect)
        result = connection.execute(f"SELECT MAX({quoted_wm}) FROM {quoted_table}").fetchone()
        return result[0] if result else None

    def _refresh_full(
        self,
        connection: Any,
        source_sql: str,
        table_name: str,
        *,
        dialect: str | None = None,
    ) -> tuple[int, int, Any | None]:
        """Execute full refresh (truncate and reload).

        Args:
            connection: Database connection
            source_sql: SQL query to populate table
            table_name: Target table name
            dialect: Optional SQL dialect for identifier quoting

        Returns:
            (rows_inserted, rows_updated, new_watermark)
        """
        quoted_table = _quote_table_name(table_name, dialect)
        # Drop and recreate table
        connection.execute(f"DROP TABLE IF EXISTS {quoted_table}")
        connection.execute(f"CREATE TABLE {quoted_table} AS {source_sql}")

        # Count rows inserted
        result = connection.execute(f"SELECT COUNT(*) FROM {quoted_table}").fetchone()
        rows_inserted = result[0] if result else 0

        return (rows_inserted, 0, None)

    def _refresh_window(
        self,
        connection: Any,
        source_sql: str,
        table_name: str,
        watermark_column: str,
        lookback: str | None,
        from_watermark: Any | None,
        to_watermark: Any | None,
        *,
        merge: bool,
        resolved_exists: bool | None,
        target: DuckDBTarget | None,
        bootstrap_source_sql: str | None,
        align_watermark_to_grain: bool,
        dialect: str | None = None,
    ) -> tuple[int, int, Any | None]:
        """Append new buckets or replace the same window on both sides of a refresh."""
        from uuid import uuid4

        from sqlctx.core.refresh_transaction import strict_watermark_predicate

        quoted_table = target.sql() if target else _quote_table_name(table_name, dialect)
        quoted_wm = _quote_column_name(watermark_column, dialect)

        if target:
            exists = target.exists(connection)
        elif resolved_exists is not None:
            exists = resolved_exists
        else:
            exists = _table_exists_non_duckdb(connection, quoted_table)

        # Only an absent relation or an empty watermark is a bootstrap. In
        # particular, a misspelled column must not trigger DROP TABLE.
        current = from_watermark
        if current is None and exists:
            current = self._get_current_watermark(connection, table_name, watermark_column, dialect=dialect)

        def literal(value: Any) -> str:
            return _sql_string_literal(value, dialect)

        upper = f"{quoted_wm} <= {literal(to_watermark)}" if to_watermark is not None else ""
        if current is None and bootstrap_source_sql is not None:
            if upper:
                bootstrap_source_sql = f"SELECT * FROM (\n{bootstrap_source_sql}\n) AS initial WHERE {upper}"
            rows, _, _ = self._refresh_full(connection, bootstrap_source_sql, table_name, dialect=dialect)
            return rows, 0, self._get_current_watermark(connection, table_name, watermark_column, dialect=dialect)

        boundary = literal(current) if current is not None else ("'-infinity'" if target else "'1970-01-01'")
        if lookback:
            validated_lookback = _validate_interval(lookback, "lookback")
            boundary = f"(CAST({boundary} AS TIMESTAMP) - INTERVAL {literal(validated_lookback)})"
            if align_watermark_to_grain and self.granularity:
                boundary = f"DATE_TRUNC({literal(self.granularity)}, {boundary})"
        query = source_sql.replace("{WATERMARK}", boundary)
        replace = merge or bool(lookback)

        # An explicit append template owns its start convention (including
        # deliberate backfills). For automatic append, protect the committed
        # boundary even if the input template says >= or has no predicate.
        filters = []
        if (replace and (current is not None or not target)) or (
            not replace and from_watermark is None and current is not None
        ):
            strict = not replace or strict_watermark_predicate(
                source_sql, _parse_table_identifier_parts(watermark_column)[0][0], reject_partial=True
            )
            filters.append(f"{quoted_wm} {'>' if strict else '>='} {boundary}")
        if upper:
            filters.append(upper)
        where = " WHERE " + " AND ".join(filters) if filters else ""

        def publish_stage(stage_table: str) -> None:
            if replace:
                connection.execute(f"DELETE FROM {quoted_table}{where}")
            elif current is None and not upper:
                # An undated source image can be replayed indefinitely because
                # MAX remains NULL. Replace that group only when supplied.
                connection.execute(
                    f"DELETE FROM {quoted_table} WHERE {quoted_wm} IS NULL AND EXISTS "
                    f"(SELECT 1 FROM {stage_table} WHERE {quoted_wm} IS NULL)"
                )
            connection.execute(f"INSERT INTO {quoted_table} SELECT * FROM {stage_table}{where}")

        if not exists:
            if upper:
                query = f"SELECT * FROM (\n{query}\n) AS initial WHERE {upper}"
            connection.execute(f"CREATE TABLE {quoted_table} AS {query}")
        elif target:
            # Match by position and convert to target types before filtering.
            # A template may return expressions without output aliases. Staging
            # also lets a replacement read the previous target before deletion.
            stage = f"sqlctx_refresh_{uuid4().hex}"
            connection.execute(f"CREATE TEMP TABLE {stage} AS SELECT * FROM {quoted_table} LIMIT 0")
            connection.execute(f"INSERT INTO temp.main.{stage} {query}")
            publish_stage(f"temp.main.{stage}")
            connection.execute(f"DROP TABLE temp.main.{stage}")
        elif merge or (current is None and not upper and not lookback):
            # Keep the target namespace for adapters without session temp tables.
            stage = _quote_table_name(table_name, dialect, suffix=f"_merge_{uuid4().hex}")
            connection.execute(f"CREATE TABLE {stage} AS SELECT * FROM {quoted_table} WHERE 1=0")
            try:
                connection.execute(f"INSERT INTO {stage} {query}")
                publish_stage(stage)
            finally:
                connection.execute(f"DROP TABLE {stage}")
        else:
            if lookback:
                connection.execute(f"DELETE FROM {quoted_table}{where}")
            if filters:
                query = f"SELECT * FROM (\n{query}\n) AS incoming{where}"
            connection.execute(f"INSERT INTO {quoted_table} {query}")

        new_watermark = self._get_current_watermark(connection, table_name, watermark_column, dialect=dialect)
        return -1, -1 if merge and exists else 0, new_watermark

    def _validate_sql_for_engine(self, source_sql: str, dialect: str) -> tuple[bool, str | None]:
        """Validate SQL is compatible with database-native materialized views.

        Args:
            source_sql: SQL query to validate
            dialect: Database dialect (snowflake, clickhouse, bigquery)

        Returns:
            (is_valid, error_message)
        """
        if native_authoring():
            from sqlctx_rs import validate_engine_refresh_sql_compatibility

            return validate_engine_refresh_sql_compatibility(source_sql, dialect)

        import sqlglot

        # Parse SQL to check for unsupported features
        try:
            parsed = sqlglot.parse_one(source_sql, dialect=dialect)
        except Exception as e:
            return (False, f"Failed to parse SQL: {e}")

        # Check for window functions (not supported in most materialized views)
        for node in parsed.walk():
            if isinstance(node, sqlglot.exp.Window):
                return (False, "Window functions not supported in materialized views")

        # Dialect-specific restrictions
        if dialect == "snowflake":
            # Snowflake DYNAMIC TABLES don't support certain features
            for node in parsed.walk():
                if isinstance(node, sqlglot.exp.Join):
                    # Joins are supported but with restrictions
                    pass  # Allow for now
                if isinstance(node, sqlglot.exp.Subquery):
                    # Subqueries in SELECT are restricted
                    if node.parent and isinstance(node.parent, sqlglot.exp.Select):
                        return (False, "Scalar subqueries not fully supported in Snowflake DYNAMIC TABLES")

        elif dialect == "clickhouse":
            # ClickHouse materialized views have specific restrictions
            # They must be simple aggregations
            pass  # Allow for now

        elif dialect == "bigquery":
            # BigQuery materialized views don't support certain features
            for node in parsed.walk():
                if isinstance(node, sqlglot.exp.Join):
                    join_type = node.args.get("kind", "")
                    if join_type and join_type.upper() not in ["INNER", "LEFT", "RIGHT", "FULL"]:
                        return (False, f"BigQuery materialized views don't support {join_type} joins")

        return (True, None)

    def _refresh_engine(
        self,
        connection: Any,
        source_sql: str,
        table_name: str,
        dialect: str,
    ) -> tuple[int, int, Any | None]:
        """Execute refresh using database-native materialized views.

        Args:
            connection: Database connection
            source_sql: SQL query to materialize
            table_name: Target table/view name
            dialect: Database dialect (snowflake, clickhouse, bigquery)

        Returns:
            (rows_inserted, rows_updated, new_watermark)
        """
        # Validate SQL is compatible with engine
        is_valid, error_msg = self._validate_sql_for_engine(source_sql, dialect)
        if not is_valid:
            raise ValueError(f"SQL not compatible with {dialect} materialized views: {error_msg}")

        quoted_table = _quote_table_name(table_name, dialect)

        # Generate database-specific DDL
        if dialect == "snowflake":
            # Snowflake DYNAMIC TABLE
            # Get refresh interval from config
            refresh_interval = "1 HOUR"  # Default
            if self.refresh_key and self.refresh_key.every:
                every_stripped = self.refresh_key.every.strip()
                if every_stripped.upper() == "DOWNSTREAM":
                    refresh_interval = "DOWNSTREAM"
                else:
                    refresh_interval = _validate_interval(every_stripped, "refresh_key.every").upper()

            target_lag_sql = _sql_string_literal(refresh_interval, "snowflake")
            ddl = f"""
CREATE OR REPLACE DYNAMIC TABLE {quoted_table}
TARGET_LAG = {target_lag_sql}
WAREHOUSE = 'COMPUTE_WH'
AS
{source_sql}
            """.strip()

        elif dialect == "clickhouse":
            # ClickHouse MATERIALIZED VIEW
            # Extract target table from view name (keep suffix inside quotes if quoted)
            target_table = _quote_table_name(table_name, dialect, suffix="_data")

            ddl = f"""
CREATE MATERIALIZED VIEW IF NOT EXISTS {quoted_table}
TO {target_table}
AS
{source_sql}
            """.strip()

        elif dialect == "bigquery":
            # BigQuery MATERIALIZED VIEW
            # Get refresh interval from config
            enable_refresh = "true"
            refresh_interval_minutes = 60  # Default 1 hour

            if self.refresh_key and self.refresh_key.every:
                from fractions import Fraction

                parts = _validate_interval(self.refresh_key.every, "refresh_key.every").lower().split()
                seconds_per_unit = {"second": 1, "minute": 60, "hour": 3600, "day": 86400, "week": 604800}
                seconds = Fraction()
                for value, unit in zip(parts[::2], parts[1::2], strict=True):
                    factor = seconds_per_unit.get(unit.removesuffix("s"))
                    if factor is None:
                        raise ValueError("BigQuery refresh_key.every requires fixed-length units")
                    seconds += Fraction(value) * factor
                if seconds <= 0 or seconds % 60:
                    raise ValueError("BigQuery refresh_key.every must be a positive whole number of minutes")
                refresh_interval_minutes = int(seconds / 60)

            ddl = f"""
CREATE MATERIALIZED VIEW IF NOT EXISTS {quoted_table}
OPTIONS(
  enable_refresh = {enable_refresh},
  refresh_interval_minutes = {refresh_interval_minutes}
)
AS
{source_sql}
            """.strip()

        else:
            raise ValueError(f"Unsupported dialect for engine mode: {dialect}")

        # Execute DDL
        connection.execute(ddl)

        # Engine mode: rows are managed by database, return -1
        return (-1, -1, None)


@dataclass
class RefreshResult:
    """Result of pre-aggregation refresh (STATELESS).

    External orchestrators should store the new_watermark for the next refresh.
    """

    mode: Literal["full", "incremental", "merge", "engine", "partitioned"]
    rows_inserted: int  # -1 if unknown
    rows_updated: int  # -1 if unknown
    new_watermark: Any | None  # Orchestrator stores this for next run
    duration_seconds: float
    timestamp: datetime
