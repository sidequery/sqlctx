"""Pre-aggregation query matching logic."""

from __future__ import annotations

from sqlctx.core.metric import Metric
from sqlctx.core.model import Model
from sqlctx.core.pre_aggregation import PreAggregation
from sqlctx.core.query_plan import PreaggCandidate, PreaggCheck
from sqlctx.runtime import native_authoring

# These materialize finalized values, not mergeable aggregate states.
FINALIZED_AGGREGATIONS = frozenset(
    {"count_distinct", "approx_count_distinct", "median", "stddev", "stddev_pop", "variance", "variance_pop"}
)

# Time granularity hierarchy (coarser to finer)
GRANULARITY_HIERARCHY = {
    "year": 1,
    "quarter": 2,
    "month": 3,
    "week": 4,
    "day": 5,
    "hour": 6,
    "minute": 7,
    "second": 8,
}


# Week start day by dialect (Python datetime.weekday(): 0 = Monday, 6 = Sunday).
# Dialects whose week start depends on session settings (e.g. Snowflake WEEK_START)
# are omitted so week-grain filter alignment fails closed unless week_start is explicit.
_MONDAY_WEEK_DIALECTS = frozenset({"duckdb", "postgres", "postgresql", "databricks", "spark", "bigquery"})
_SUNDAY_WEEK_DIALECTS = frozenset({"clickhouse", "tsql"})


def _queryable_rollup(preagg: PreAggregation) -> bool:
    # A rollup_join with no constituent rollups materializes as an ordinary
    # single-model batch. SQLCtx cannot execute cross-source rollup joins.
    return preagg.type in ("rollup", "lambda") or (preagg.type == "rollup_join" and not preagg.rollups)


def _strip_lookup_subquery(parsed) -> bool:
    """Keep only the outer filter of a simple, single-column IN lookup."""
    from sqlglot import exp

    for subquery in list(parsed.find_all(exp.Subquery)):
        parent = subquery.parent
        inner = subquery.this
        if not isinstance(parent, exp.In) or parent is not parsed or parent.args.get("query") is not subquery:
            return False
        if not isinstance(parent.this, exp.Column):
            return False
        if not isinstance(inner, exp.Select) or len(inner.expressions) != 1:
            return False
        if any(value for key, value in inner.args.items() if key not in {"expressions", "from_"}):
            return False
        source = inner.args.get("from_")
        projection = inner.expressions[0]
        if not source or not isinstance(source.this, exp.Table) or not isinstance(source.this.this, exp.Identifier):
            return False
        if not isinstance(projection, exp.Column) or projection.is_star:
            return False
        if projection.table or projection.name != parent.this.name:
            return False
        # The inner lookup does not require another rollup column.
        subquery.replace(exp.Null())
    if parsed.find(exp.Query):
        return False
    return True


class PreAggregationMatcher:
    """Matches queries to pre-aggregations for automatic optimization.

    The matcher implements the core query routing logic:
    1. Check if query dimensions are subset of pre-agg dimensions
    2. Check if query measures are derivable from pre-agg measures
    3. Check if query time granularity is compatible with pre-agg granularity
    4. Select the smallest/most specific matching pre-aggregation
    """

    _WEEKDAY_NAMES = {
        "monday": 0,
        "tuesday": 1,
        "wednesday": 2,
        "thursday": 3,
        "friday": 4,
        "saturday": 5,
        "sunday": 6,
    }

    def __init__(self, model: Model, dialect: str = "duckdb", week_start: int | str | None = None):
        """Initialize matcher with a model.

        Args:
            model: The model containing pre-aggregations
            dialect: Target SQL dialect for dialect-specific alignment rules (e.g. week start)
            week_start: Optional explicit week start weekday (0=Monday .. 6=Sunday, or weekday name)
        """
        self.model = model
        self.dialect = (dialect or "duckdb").strip().lower()
        if isinstance(week_start, str):
            self.week_start = self._WEEKDAY_NAMES.get(week_start.strip().lower())
        else:
            self.week_start = week_start

    @staticmethod
    def _has_materialized_time_dimension(preagg: PreAggregation) -> bool:
        """A time_dimension is only materialized as a rollup column when granularity is set."""
        return bool(preagg.time_dimension and preagg.granularity)

    def find_matching_preagg(
        self,
        metrics: list[str] | None = None,
        dimensions: list[str] | None = None,
        time_granularity: str | None = None,
        filters: list[str] | None = None,
        time_granularities: dict[str, list[str | None]] | None = None,
    ) -> PreAggregation | None:
        """Find the best matching pre-aggregation for a query.

        Args:
            metrics: List of metric names requested
            dimensions: List of dimension names requested (without model prefix)
            time_granularity: Time granularity requested (e.g., 'day', 'month')
            filters: List of filter expressions (optional, for compatibility checking)
            time_granularities: Requested grains by dimension; when supplied, each
                candidate uses only the grain of its own time dimension.

        Returns:
            Best matching PreAggregation, or None if no match found
        """
        metrics = metrics or []
        dimensions = dimensions or []
        filters = filters or []

        candidates = []

        for preagg in self.model.pre_aggregations:
            candidate_granularities = (
                time_granularities.get(preagg.time_dimension, [None])
                if time_granularities is not None and self._has_materialized_time_dimension(preagg)
                else [time_granularity]
            )
            if all(
                self.can_satisfy_query(
                    preagg=preagg,
                    query_metrics=metrics,
                    query_dimensions=dimensions,
                    query_granularity=grain,
                    filters=filters,
                    time_granularities=time_granularities,
                )
                for grain in candidate_granularities
            ):
                # Every requested grain must be derivable from the stored buckets.
                score = min(self._score_match(preagg, dimensions, grain) for grain in candidate_granularities)
                candidates.append((preagg, score))

        if not candidates:
            return None

        # Return highest scoring match
        candidates.sort(key=lambda x: x[1], reverse=True)
        return candidates[0][0]

    def can_satisfy_query(
        self,
        preagg: PreAggregation,
        query_metrics: list[str],
        query_dimensions: list[str],
        query_granularity: str | None = None,
        filters: list[str] | None = None,
        time_granularities: dict[str, list[str | None]] | None = None,
    ) -> bool:
        """Check if a pre-aggregation can satisfy a query.

        Args:
            preagg: Pre-aggregation to check
            query_metrics: Metrics requested in query
            query_dimensions: Dimensions requested in query
            query_granularity: Time granularity requested (e.g., 'day', 'month')
            filters: Filter expressions in query (optional)

        Returns:
            True if pre-aggregation can satisfy the query
        """
        if not _queryable_rollup(preagg):
            return False

        # Declared ranges are metadata. Only explicit partition-build bounds
        # restrict the rows published by the materializer.
        if preagg._partial_build:
            return False

        has_time = self._has_materialized_time_dimension(preagg)
        query_granularity = self._effective_granularity(preagg, query_dimensions, query_granularity)
        if has_time and preagg.time_dimension in query_dimensions and not query_granularity:
            return False

        # 1. Check dimension subset
        # Query dimensions must be subset of pre-agg dimensions
        preagg_dims = set(preagg.dimensions or [])
        query_dims = set(query_dimensions)

        # Remove time dimension from query dims only when it is actually materialized
        if has_time:
            query_dims.discard(preagg.time_dimension)

        if not query_dims.issubset(preagg_dims):
            return False

        # 2. Check measure compatibility
        # All query measures must be derivable from pre-agg measures
        for metric_name in query_metrics:
            metric = self.model.get_metric(metric_name)
            if not metric:
                return False

            if getattr(metric, "non_additive_dimension", None):
                return False

            if (
                metric.type in (None, "simple")
                and not getattr(metric, "sql_is_complete", False)
                and metric.agg in FINALIZED_AGGREGATIONS
            ):
                if metric.name not in (preagg.measures or []):
                    return False
                if not self._is_exact_grain(preagg, query_dimensions, query_granularity, time_granularities):
                    return False
                continue

            if not self._is_measure_derivable(metric, preagg):
                return False

        # 3. Check time granularity compatibility
        # Query granularity must be >= pre-agg granularity
        # (can roll up from day→month, but not month→day)
        if query_granularity and has_time:
            if not self._is_granularity_compatible(query_granularity, preagg.granularity):
                return False

        # 4. Check filter compatibility
        # All filter columns must be available in the pre-agg
        if filters:
            filter_columns = self._extract_filter_columns(filters)
            if filter_columns is None:
                return False
            available_columns = self._available_filter_columns(preagg)

            for col in filter_columns:
                if col not in available_columns:
                    return False
            if not self._time_filters_preserve_buckets(preagg, filters):
                return False

        return True

    def _expected_week_start(self) -> int | None:
        if self.week_start is not None:
            return self.week_start
        if self.dialect in _MONDAY_WEEK_DIALECTS:
            return 0
        if self.dialect in _SUNDAY_WEEK_DIALECTS:
            return 6
        return None

    def _time_filters_preserve_buckets(self, preagg: PreAggregation, filters: list[str]) -> bool:
        """Only route time predicates whose truth value is constant within a bucket.

        Inclusive lower/exclusive upper literal bounds aligned to the rollup grain
        are safe. Other expressions conservatively use the source query.
        """
        if not self._has_materialized_time_dimension(preagg):
            return True
        if native_authoring() and self._expected_week_start() == 0:
            from sqlctx_rs import rollup_bucket_filter

            try:
                return all(rollup_bucket_filter(sql, preagg.time_dimension, preagg.granularity) for sql in filters)
            except ValueError:
                return False

        from datetime import datetime

        import sqlglot
        from sqlglot import exp
        from sqlglot.errors import SqlglotError

        def aligned(value):
            if isinstance(value, exp.Cast):
                if value.to.this not in {
                    exp.DataType.Type.DATE,
                    exp.DataType.Type.TIMESTAMP,
                    exp.DataType.Type.TIMESTAMPNTZ,
                }:
                    return False
                value = value.this
            if not isinstance(value, exp.Literal) or not value.is_string:
                return False
            try:
                timestamp = datetime.fromisoformat(value.this)
            except ValueError:
                return False
            if timestamp.tzinfo is not None or timestamp.microsecond:
                return False
            grain = preagg.granularity
            if grain == "second":
                return True
            if timestamp.second:
                return False
            if grain == "minute":
                return True
            if timestamp.minute:
                return False
            if grain == "hour":
                return True
            if timestamp.hour:
                return False
            if grain == "day":
                return True
            if grain == "week":
                expected_day = self._expected_week_start()
                if expected_day is None:
                    return False
                return timestamp.weekday() == expected_day
            if timestamp.day != 1:
                return False
            return (
                grain == "month"
                or (grain == "quarter" and timestamp.month in {1, 4, 7, 10})
                or (grain == "year" and timestamp.month == 1)
            )

        for predicate in filters:
            try:
                expression = sqlglot.parse_one(predicate, read=self.dialect)
            except SqlglotError:
                return False
            for column in expression.find_all(exp.Column):
                if column.name.startswith(f"{preagg.time_dimension}__"):
                    return False
                if column.name != preagg.time_dimension:
                    continue
                parent = column.parent
                if isinstance(parent, exp.Is) and isinstance(parent.expression, exp.Null):
                    continue
                if isinstance(parent, (exp.GTE, exp.LT)) and parent.this is column:
                    if aligned(parent.expression):
                        continue
                if isinstance(parent, (exp.LTE, exp.GT)) and parent.expression is column:
                    if aligned(parent.this):
                        continue
                return False
        return True

    def _extract_filter_columns(self, filters: list[str]) -> set[str] | None:
        """Extract column names referenced in filter expressions.

        A simple IN lookup can run against the stored outer dimension.
        A native analysis error disqualifies the rollup.

        Args:
            filters: List of filter expressions (e.g., ["status = 'completed'", "created_at >= '2024-01-01'"])

        Returns:
            Set of column names (without model prefix), or None if unsafe/unparseable
        """
        columns: set[str] = set()
        native = native_authoring()
        if native and not self._native_lookups_supported(filters):
            return None
        if native:
            from sqlctx_rs import rollup_filter_columns

        for filter_expr in filters:
            if not isinstance(filter_expr, str) or not filter_expr.strip():
                return None
            if native:
                try:
                    columns.update(rollup_filter_columns(filter_expr))
                except ValueError:
                    # A rejected predicate cannot safely be approximated with a regex.
                    return None
                continue

            try:
                import sqlglot
                from sqlglot import exp

                parsed = sqlglot.parse_one(filter_expr, read=self.dialect)
                if not _strip_lookup_subquery(parsed):
                    return None
                for column in parsed.find_all(exp.Column):
                    columns.add(column.name)
            except Exception:
                # Fail closed on parse error rather than falling back to lossy regexes.
                return None

        return columns

    def _native_lookups_supported(self, filters: list[str]) -> bool:
        """Check subqueries when using a native extension that only reports outer columns."""
        from importlib.util import find_spec

        if find_spec("sqlglot") is None:
            return True
        for predicate in filters:
            if isinstance(predicate, str) and "select" in predicate.lower():
                try:
                    import sqlglot

                    if not _strip_lookup_subquery(sqlglot.parse_one(predicate, read=self.dialect)):
                        return False
                except Exception:
                    return False
        return True

    def _available_filter_columns(self, preagg: PreAggregation) -> set[str]:
        available_columns = set(preagg.dimensions or [])
        if self._has_materialized_time_dimension(preagg):
            available_columns.add(preagg.time_dimension)
            available_columns.add(f"{preagg.time_dimension}__{preagg.granularity}")
        return available_columns

    def _is_measure_derivable(self, query_metric: Metric, preagg: PreAggregation) -> bool:
        """Check if a metric can be derived from pre-aggregation measures.

        Args:
            query_metric: Metric requested in query
            preagg: Pre-aggregation to check

        Returns:
            True if metric can be derived from pre-agg measures
        """
        preagg_measures = preagg.measures or []

        # Semi-additive metrics require snapshot windowing that rollups do not preserve.
        if getattr(query_metric, "non_additive_dimension", None):
            return False

        # Complete-expression measures (e.g. number_agg / PERCENTILE) carry a full aggregate
        # in sql that cannot be re-derived from a rollup's stored columns, so they are never
        # rollup-derivable (the materializer likewise does not store them).
        if getattr(query_metric, "sql_is_complete", False):
            return False

        # Complex metrics can be rebuilt from additive leaf state even when
        # the derived metric itself is not materialized.
        if query_metric.type in {"ratio", "derived"} or (
            not query_metric.type and not query_metric.agg and query_metric.sql
        ):
            return self._complex_metric_derivable(query_metric, preagg)

        # Non-simple metric types (cumulative, time_comparison, conversion, retention, cohort)
        # cannot be served as plain materialized rollup measures.
        if query_metric.type not in (None, "simple"):
            return False

        # Check if metric is in the pre-agg measures list
        if query_metric.name not in preagg_measures:
            return False

        # Additional checks based on aggregation type
        agg_type = query_metric.agg

        if not agg_type:
            return False

        # Simple aggregations
        if agg_type in ["sum", "count", "min", "max"]:
            # These are directly derivable if present
            return True

        if agg_type == "avg":
            # AVG is derivable if we have the sum measure AND a compatible count
            # We can compute AVG by re-aggregating: SUM(sum_raw) / SUM(count_raw)
            # Need to find the specific count measure available
            count_measure = self._find_count_measure_for_avg(query_metric, preagg_measures)
            return count_measure is not None

        if agg_type in FINALIZED_AGGREGATIONS:
            # Counts, medians, and statistical estimates are finalized values;
            # combining them requires distinct sets/sketches or additional states.
            # Only the exact-grain path may read these stored values.
            return False

        # Unknown/finalized aggregation states are not assumed additive.
        return False

    def _complex_metric_derivable(self, query_metric: Metric, preagg: PreAggregation) -> bool:
        if query_metric.filters:
            return False
        if getattr(query_metric, "non_additive_dimension", None):
            return False

        preagg_measures = set(preagg.measures or [])
        dependencies = query_metric.get_dependencies(model_context=self.model.name)
        if not dependencies:
            return False

        for dependency in dependencies:
            if "." in dependency:
                dep_model, dep_name = dependency.split(".", 1)
                if dep_model != self.model.name:
                    return False
            else:
                dep_name = dependency
            dep_metric = self.model.get_metric(dep_name)
            if not dep_metric:
                return False
            if dep_metric.type not in (None, "simple"):
                return False
            if getattr(dep_metric, "non_additive_dimension", None):
                return False
            if getattr(dep_metric, "sql_is_complete", False):
                return False
            if dep_metric.agg not in {"sum", "count"}:
                return False
            if dep_name not in preagg_measures:
                return False
        return True

    def _find_count_measure_for_avg(self, avg_metric: Metric, preagg_measures: list[str]) -> str | None:
        """Find the appropriate count measure for an AVG metric.

        Args:
            avg_metric: The AVG metric
            preagg_measures: Available measures in pre-aggregation

        Returns:
            Name of the count measure, or None if not found
        """
        candidates = []
        if avg_metric.name.startswith("avg_"):
            candidates.append(f"count_{avg_metric.name[4:]}")
        if "_avg" in avg_metric.name:
            candidates.append(avg_metric.name.replace("_avg", "_count"))
        candidates.extend(["count", *preagg_measures])
        for name in dict.fromkeys(candidates):
            if name not in preagg_measures:
                continue
            count_metric = self.model.get_metric(name)
            if count_metric and self._count_matches_average_population(avg_metric, count_metric):
                return name
        return None

    def _count_matches_average_population(self, average: Metric, count: Metric) -> bool:
        """An AVG denominator must count the same qualifying non-null inputs."""
        if count.agg != "count" or count.type not in (None, "simple") or count.sql_is_complete:
            return False
        if native_authoring():
            from sqlctx_rs import rollup_normalized_input

            def native_input(sql):
                return rollup_normalized_input(self.model.name, sql)

            def equivalent(left, right):
                return left.strip() == right.strip() or native_input(left)[0] == native_input(right)[0]

            try:
                if len(average.filters or []) != len(count.filters or []) or not all(
                    equivalent(left, right)
                    for left, right in zip(average.filters or [], count.filters or [], strict=True)
                ):
                    return False
                count_input = count.sql or "*"
                return equivalent(average.sql_expr, count_input) or (
                    native_input(average.sql_expr)[1] and (count_input.strip() == "*" or native_input(count_input)[1])
                )
            except ValueError:
                return False

        import sqlglot
        from sqlglot import exp
        from sqlglot.errors import SqlglotError

        from sqlctx.sql.fragment import replace_outside_sql_protected

        def normalize(sql):
            sql = replace_outside_sql_protected(sql, "{model}", self.model.name)
            expression = sqlglot.parse_one(sql, read="duckdb")
            for column in expression.find_all(exp.Column):
                if len(column.parts) > 2 or column.table not in ("", self.model.name):
                    return None
                column.set("table", None)
            return expression

        def same_expression(left, right):
            if left.strip() == right.strip():
                return True
            try:
                normalized = normalize(left)
                return normalized is not None and normalized == normalize(right)
            except SqlglotError:
                return False

        if len(average.filters or []) != len(count.filters or []) or not all(
            same_expression(left, right) for left, right in zip(average.filters or [], count.filters or [], strict=True)
        ):
            return False
        count_input = count.sql or "*"
        if same_expression(average.sql_expr, count_input):
            return True

        def nonnull(expression):
            if isinstance(expression, (exp.Literal, exp.Boolean)):
                return True
            if isinstance(expression, (exp.Paren, exp.Neg)):
                return nonnull(expression.this)
            if isinstance(expression, (exp.Add, exp.Sub, exp.Mul)):
                return nonnull(expression.this) and nonnull(expression.expression)
            if isinstance(expression, exp.Coalesce):
                return any(nonnull(value) for value in [expression.this, *expression.expressions])
            if isinstance(expression, exp.Case):
                default = expression.args.get("default")
                return (
                    default is not None
                    and nonnull(default)
                    and all(nonnull(branch.args["true"]) for branch in expression.args.get("ifs", []))
                )
            return False

        try:
            if not nonnull(normalize(average.sql_expr)):
                return False
            return count_input.strip() == "*" or nonnull(normalize(count_input))
        except SqlglotError:
            return False

    def _effective_granularity(
        self, preagg: PreAggregation, query_dimensions: list[str], query_granularity: str | None
    ) -> str | None:
        if (
            query_granularity is None
            and self._has_materialized_time_dimension(preagg)
            and preagg.time_dimension in query_dimensions
        ):
            dimension = self.model.get_dimension(preagg.time_dimension)
            if dimension:
                return dimension.granularity
        return query_granularity

    def _is_exact_grain(
        self,
        preagg: PreAggregation,
        query_dimensions: list[str],
        query_granularity: str | None,
        time_granularities: dict[str, list[str | None]] | None = None,
    ) -> bool:
        has_time = self._has_materialized_time_dimension(preagg)
        # Secondary time dimensions are materialized without truncation. Grouping
        # them at a requested/default grain can combine multiple finalized states.
        for name in query_dimensions:
            dimension = self.model.get_dimension(name)
            if (not has_time or name != preagg.time_dimension) and dimension and dimension.type == "time":
                grains = (time_granularities or {}).get(name, [None])
                if any(grain or dimension.granularity for grain in grains):
                    return False
        preagg_dims = set(preagg.dimensions or [])
        query_dims = set(query_dimensions)
        if has_time:
            query_dims.discard(preagg.time_dimension)
        if query_dims != preagg_dims:
            return False
        if has_time or query_granularity:
            return has_time and preagg.time_dimension in query_dimensions and query_granularity == preagg.granularity
        return True

    def _is_granularity_compatible(
        self,
        query_granularity: str,
        preagg_granularity: str,
    ) -> bool:
        """Check if query granularity is compatible with pre-agg granularity.

        Query granularity must be >= pre-agg granularity (coarser or equal).
        Can roll up from day→month, but not month→day.

        IMPORTANT: Week cannot roll up to month because weeks span month boundaries,
        causing data to be misallocated.

        Args:
            query_granularity: Requested granularity (e.g., 'month')
            preagg_granularity: Pre-agg granularity (e.g., 'day')

        Returns:
            True if query can be satisfied by pre-agg
        """
        query_level = GRANULARITY_HIERARCHY.get(query_granularity)
        preagg_level = GRANULARITY_HIERARCHY.get(preagg_granularity)

        if query_level is None or preagg_level is None:
            # Unknown granularity, be conservative
            return query_granularity == preagg_granularity

        # SPECIAL CASE: Week cannot roll up to month or quarter or year
        # because weeks span month boundaries
        if preagg_granularity == "week" and query_granularity in ["month", "quarter", "year"]:
            return False

        # Query level must be coarser or equal to pre-agg level
        # (lower number = coarser, higher number = finer)
        return query_level <= preagg_level

    def _score_match(
        self,
        preagg: PreAggregation,
        query_dimensions: list[str],
        query_granularity: str | None,
    ) -> int:
        """Score a pre-aggregation match for selection.

        Higher scores are better. Prefers:
        - Exact dimension match over superset
        - Exact granularity match over coarser
        - Fewer total dimensions (smaller rollup)

        Args:
            preagg: Pre-aggregation to score
            query_dimensions: Dimensions in query
            query_granularity: Time granularity in query

        Returns:
            Score (higher is better)
        """
        has_time = self._has_materialized_time_dimension(preagg)
        query_granularity = self._effective_granularity(preagg, query_dimensions, query_granularity)
        score = 0

        preagg_dims = set(preagg.dimensions or [])
        query_dims = set(query_dimensions)

        # Remove time dimension from scoring only when materialized
        if has_time:
            query_dims.discard(preagg.time_dimension)

        # Prefer exact dimension match
        if preagg_dims == query_dims:
            score += 1000

        # Prefer fewer extra dimensions (smaller rollup)
        extra_dims = len(preagg_dims - query_dims)
        score -= extra_dims * 10

        # Prefer exact granularity match
        if query_granularity and has_time:
            if query_granularity == preagg.granularity:
                score += 100
            else:
                # Penalize granularity mismatch
                query_level = GRANULARITY_HIERARCHY.get(query_granularity, 0)
                preagg_level = GRANULARITY_HIERARCHY.get(preagg.granularity, 0)
                score -= abs(query_level - preagg_level) * 5
        elif not query_granularity and has_time:
            # A total query can be answered from a time rollup, but an
            # otherwise-equivalent total rollup is smaller and should win.
            score -= 20

        return score

    def explain_query(
        self,
        preagg: PreAggregation,
        query_metrics: list[str],
        query_dimensions: list[str],
        query_granularity: str | None = None,
        filters: list[str] | None = None,
        time_granularities: dict[str, list[str | None]] | None = None,
    ) -> PreaggCandidate:
        """Evaluate a pre-aggregation with detailed check results.

        Same logic as can_satisfy_query but returns structured check details
        instead of a boolean.
        """
        query_granularity = self._effective_granularity(preagg, query_dimensions, query_granularity)
        if not _queryable_rollup(preagg):
            detail = (
                "original_sql is a staged base table, not a queryable rollup"
                if preagg.type == "original_sql"
                else f"type '{preagg.type}' is not a queryable single-model rollup"
            )
            return PreaggCandidate(
                name=preagg.name,
                matched=False,
                score=None,
                selected=False,
                checks=[PreaggCheck("type", False, detail)],
            )

        if preagg._partial_build:
            return PreaggCandidate(
                name=preagg.name,
                matched=False,
                score=None,
                selected=False,
                checks=[
                    PreaggCheck(
                        "build_range",
                        False,
                        "partition build has partial coverage",
                    )
                ],
            )

        checks: list[PreaggCheck] = []
        has_time = self._has_materialized_time_dimension(preagg)

        # 1. Dimension subset check
        preagg_dims = set(preagg.dimensions or [])
        query_dims = set(query_dimensions)
        if has_time:
            query_dims.discard(preagg.time_dimension)

        dims_ok = query_dims.issubset(preagg_dims)
        if dims_ok:
            if query_dims:
                checks.append(
                    PreaggCheck(
                        "dimensions",
                        True,
                        f"query {{{', '.join(sorted(query_dims))}}} subset of preagg {{{', '.join(sorted(preagg_dims))}}}",
                    )
                )
            else:
                checks.append(PreaggCheck("dimensions", True, "no non-time dimensions required"))
        else:
            missing = query_dims - preagg_dims
            checks.append(
                PreaggCheck(
                    "dimensions",
                    False,
                    f"query needs {{{', '.join(sorted(missing))}}} not in preagg {{{', '.join(sorted(preagg_dims))}}}",
                )
            )

        # 2. Measure derivability check
        measures_ok = True
        measure_details = []
        for metric_name in query_metrics:
            metric = self.model.get_metric(metric_name)
            if not metric:
                measure_details.append(f"{metric_name} (not found)")
                measures_ok = False
            elif getattr(metric, "non_additive_dimension", None):
                measure_details.append(f"{metric_name} (non_additive_dimension)")
                measures_ok = False
            elif (
                metric.type in (None, "simple")
                and not getattr(metric, "sql_is_complete", False)
                and metric.agg in FINALIZED_AGGREGATIONS
                and metric.name in (preagg.measures or [])
            ):
                if self._is_exact_grain(preagg, query_dimensions, query_granularity, time_granularities):
                    measure_details.append(f"{metric_name} ({metric.agg} exact grain)")
                else:
                    measure_details.append(f"{metric_name} ({metric.agg}_not_rollup_safe)")
                    measures_ok = False
            elif not self._is_measure_derivable(metric, preagg):
                agg = metric.agg or metric.type or "complex"
                if agg in FINALIZED_AGGREGATIONS:
                    measure_details.append(f"{metric_name} ({agg}_not_rollup_safe)")
                elif agg == "avg":
                    measure_details.append(f"{metric_name} (avg needs companion count measure)")
                elif metric.name not in (preagg.measures or []):
                    measure_details.append(f"{metric_name} (not in preagg measures)")
                else:
                    measure_details.append(f"{metric_name} (not derivable)")
                measures_ok = False
            else:
                agg = metric.agg or "complex"
                measure_details.append(f"{metric_name} ({agg})")

        if query_metrics:
            checks.append(
                PreaggCheck(
                    "measures",
                    measures_ok,
                    f"{', '.join(measure_details)}",
                )
            )
        else:
            checks.append(PreaggCheck("measures", True, "no metrics required"))

        # 3. Granularity compatibility check
        if has_time and preagg.time_dimension in query_dimensions and not query_granularity:
            checks.append(PreaggCheck("granularity", False, "raw timestamps cannot be reconstructed from buckets"))
        elif query_granularity and has_time:
            gran_ok = self._is_granularity_compatible(query_granularity, preagg.granularity)
            if gran_ok:
                if query_granularity == preagg.granularity:
                    detail = f"{query_granularity} (exact match)"
                else:
                    detail = f"query {query_granularity} rollable from preagg {preagg.granularity}"
            else:
                detail = f"query {query_granularity} cannot roll up from preagg {preagg.granularity}"
            checks.append(PreaggCheck("granularity", gran_ok, detail))
        else:
            checks.append(PreaggCheck("granularity", True, "not constrained"))

        # 4. Filter compatibility check
        filters = filters or []
        if filters:
            filter_columns = self._extract_filter_columns(filters)
            available_columns = self._available_filter_columns(preagg)

            missing_cols = (filter_columns or set()) - available_columns
            filters_ok = len(missing_cols) == 0
            if filter_columns is None:
                checks.append(PreaggCheck("filters", False, "predicate cannot be matched to the rollup"))
            elif filters_ok and not self._time_filters_preserve_buckets(preagg, filters):
                checks.append(PreaggCheck("filters", False, "time predicate may split materialized buckets"))
            elif filters_ok:
                checks.append(
                    PreaggCheck(
                        "filters",
                        True,
                        f"filter columns {{{', '.join(sorted(filter_columns))}}} all available",
                    )
                )
            else:
                checks.append(
                    PreaggCheck(
                        "filters",
                        False,
                        f"filter columns {{{', '.join(sorted(missing_cols))}}} not in preagg",
                    )
                )
        else:
            checks.append(PreaggCheck("filters", True, "none"))

        matched = all(c.passed for c in checks)
        score = self._score_match(preagg, query_dimensions, query_granularity) if matched else None

        return PreaggCandidate(
            name=preagg.name,
            matched=matched,
            score=score,
            selected=False,
            checks=checks,
        )

    def explain_matching(
        self,
        metrics: list[str] | None = None,
        dimensions: list[str] | None = None,
        time_granularity: str | None = None,
        filters: list[str] | None = None,
        time_granularities: dict[str, list[str | None]] | None = None,
    ) -> list[PreaggCandidate]:
        """Evaluate all pre-aggregation candidates with detailed explanations.

        Returns a list of PreaggCandidate, one per pre-aggregation defined on the
        model, with the best match marked as selected.
        """
        metrics = metrics or []
        dimensions = dimensions or []
        filters = filters or []

        candidates = []
        for preagg in self.model.pre_aggregations:
            candidate_granularities = (
                time_granularities.get(preagg.time_dimension, [None])
                if time_granularities is not None and self._has_materialized_time_dimension(preagg)
                else [time_granularity]
            )
            grain_candidates = [
                self.explain_query(
                    preagg=preagg,
                    query_metrics=metrics,
                    query_dimensions=dimensions,
                    query_granularity=grain,
                    filters=filters,
                    time_granularities=time_granularities,
                )
                for grain in candidate_granularities
            ]
            # Report an incompatible grain when any requested grain fails.
            candidate = next((c for c in grain_candidates if not c.matched), None)
            if candidate is None:
                candidate = min(grain_candidates, key=lambda c: c.score or 0)
            candidates.append(candidate)

        # Mark the best match as selected
        matched = [(c, c.score) for c in candidates if c.matched and c.score is not None]
        if matched:
            matched.sort(key=lambda x: x[1], reverse=True)
            matched[0][0].selected = True

        return candidates
