"""SQL query rewriter for semantic layer.

Parses user SQL and rewrites it to use the semantic layer.
"""

from __future__ import annotations

import os
import re
import warnings
from collections.abc import Callable, Collection, Sequence
from copy import copy
from dataclasses import dataclass, field, replace
from functools import cache
from typing import TYPE_CHECKING, Any

from sqlctx.core.model import Model
from sqlctx.core.semantic_graph import SemanticGraph
from sqlctx.rust_bridge import rewrite_semantic_input
from sqlctx.semantic_handoff import (
    RustBackendUnavailableError,
    UnsupportedSemanticFeaturesError,
)
from sqlctx.sql.aggregation_detection import expression_has_aggregate, sql_has_aggregate
from sqlctx.sql.native_rewrite import (
    MEASURE_TABLE_FUNCTION_HINT,
    MEASURE_TABLE_FUNCTIONS,
    YardstickBindingError,
    YardstickWarning,
    yardstick_warnings_may_apply,
)
from sqlctx.sql.planner import CandidatePlan, RewriteExplanation, SemanticQueryPlan
from sqlctx.validation import QueryValidationError

_YARDSTICK_SYNTAX_HINT_RE = re.compile(r"\b(?:SEMANTIC|AGGREGATE|AT|AS\s+MEASURE)\b|\{", re.IGNORECASE)
_INLINE_MEASURE_RE = re.compile(r"\bAS\s+MEASURE\s+[\w\"]", re.IGNORECASE)
_PIVOT_RE = re.compile(r"\bPIVOT\b", re.IGNORECASE)

if TYPE_CHECKING:
    import sqlglot
    from sqlglot import exp
    from sqlglot.errors import SqlglotError
    from sqlglot.tokens import TokenType

    from sqlctx.sql.cte_references import (
        catalog_table_names,
        is_cte_reference,
        mark_cte_references,
        rename_captured_ctes,
        rename_ctes_in_fragment,
        rewrite_subqueries,
    )
    from sqlctx.sql.generator import DATE_GRANULARITIES, SQLGenerator
    from sqlctx.sql.parsing import parse_fragment
    from sqlctx.sql.yardstick_visibility import YardstickVisibility


@cache
def _load_python_planner() -> None:
    """Keep the Python optimizer's dependencies out of native-only processes."""
    global sqlglot, exp, SqlglotError, TokenType, DATE_GRANULARITIES, SQLGenerator, parse_fragment
    global catalog_table_names, is_cte_reference, mark_cte_references
    global rename_captured_ctes, rename_ctes_in_fragment, rewrite_subqueries
    global _EXPECTED_REWRITE_FAILURES

    import sqlglot
    from sqlglot import exp
    from sqlglot.errors import SqlglotError
    from sqlglot.tokens import TokenType

    from sqlctx.sql.cte_references import (
        catalog_table_names,
        is_cte_reference,
        mark_cte_references,
        rename_captured_ctes,
        rename_ctes_in_fragment,
        rewrite_subqueries,
    )
    from sqlctx.sql.generator import DATE_GRANULARITIES, SQLGenerator
    from sqlctx.sql.parsing import parse_fragment

    # Speculative plans may reject a query shape. Programming errors propagate.
    _EXPECTED_REWRITE_FAILURES = (KeyError, ValueError, SqlglotError)


@dataclass
class _YardstickAggregateCall:
    placeholder: str
    argument_sql: str
    modifiers: list[str]
    include_visible_default: bool
    distinct: bool = False
    order_sql: str | None = None
    filter_sql: str | None = None
    window_sql: str | None = None

    @property
    def decorated(self) -> bool:
        return self.distinct or any(sql is not None for sql in (self.order_sql, self.filter_sql, self.window_sql))

    def rewrite_context(self, rewrite: Callable[[str], str]) -> None:
        """Apply a scope rename to every clause held as text."""
        self.modifiers = [rewrite(modifier) for modifier in self.modifiers]
        for name in ("order_sql", "filter_sql", "window_sql"):
            if (sql := getattr(self, name)) is not None:
                setattr(self, name, rewrite(sql))


@dataclass
class _YardstickContextFilter:
    predicate: exp.Expression
    visible: bool
    bindings: dict[str, str] = field(default_factory=dict)
    excluded_dimensions: set[str] = field(default_factory=set)


@dataclass
class _WrappedSemanticSource:
    inner_select: exp.Select
    source_name: str
    source_kind: str


@dataclass
class _ProjectionAnalysis:
    metrics: list[str]
    dimensions: list[str]
    aliases: dict[str, str]
    visible_name_to_ref: dict[str, str]
    projected_refs: set[str]
    applied_rules: list[str]


@dataclass
class _AggregateBoundaryAnalysis:
    metrics: list[str]
    dimensions: list[str]
    aliases: dict[str, str]
    visible_name_to_ref: dict[str, str]
    projected_refs: set[str]
    row_filters: list[str]
    aggregate_filters: list[str]
    applied_rules: list[str]
    timestamp_dimensions: list[str]

    @property
    def pushed_filters(self) -> list[str]:
        return [*self.row_filters, *self.aggregate_filters]


@dataclass
class _FilterTranslation:
    row_filters: list[str]
    aggregate_filters: list[str]

    @property
    def filters(self) -> list[str]:
        return [*self.row_filters, *self.aggregate_filters]


@dataclass
class _WrappedOptimization:
    plan: SemanticQueryPlan
    pushed_filters: list[str]
    applied_rules: list[str]
    rejected_rules: dict[str, str]


@dataclass
class _SemanticIslandRewrite:
    name: str
    source_kind: str
    source_sql: str
    rewritten_sql: str
    plan: SemanticQueryPlan
    applied_rules: list[str]
    rejected_rules: dict[str, str]

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "source_kind": self.source_kind,
            "source_sql": self.source_sql,
            "rewritten_sql": self.rewritten_sql,
            "chosen_plan": self.plan.candidate_kind,
            "metrics": list(self.plan.metrics),
            "dimensions": list(self.plan.dimensions),
            "filters": list(self.plan.filters),
            "row_filters": list(self.plan.row_filters),
            "aggregate_filters": list(self.plan.aggregate_filters),
            "applied_rules": list(self.applied_rules),
            "rejected_rules": dict(self.rejected_rules),
            "preaggregation": dict(self.plan.eligibility.get("single_model_preaggregation", {})),
            "fanout": dict(self.plan.eligibility.get("fanout_preaggregation", {})),
        }


class QueryRewriter:
    """Rewrites user SQL queries to use the semantic layer."""

    def __init__(
        self,
        graph: SemanticGraph,
        dialect: str = "duckdb",
        use_preaggregations: bool = False,
        enforce_visibility: bool = False,
        use_rust_rewriter: bool | None = None,
        rust_no_fallback: bool | None = None,
        allow_non_additive_unsafe: bool = False,
        model_columns: Callable[[Model], list[dict]] | None = None,
    ):
        """Initialize query rewriter.

        Args:
            graph: Semantic graph with models and metrics
            dialect: SQL dialect for parsing/generation
            use_preaggregations: Enable single-model pre-aggregation routing
            enforce_visibility: Reject semantic references to fields declared ``public: false``
            use_rust_rewriter: Override the environment-controlled Rust rewrite path
            rust_no_fallback: Reject unsupported Rust requirements instead of falling back
            allow_non_additive_unsafe: Aggregate all snapshots without semi-additive protection
            model_columns: Optional catalog lookup for binding aliases on wildcard Yardstick views
        """
        self.graph = graph
        self._model_columns = model_columns
        self.dialect = dialect
        self.use_preaggregations = use_preaggregations
        self.allow_non_additive_unsafe = allow_non_additive_unsafe
        self.enforce_visibility = enforce_visibility
        self._rewrite_cache: dict[tuple[object, ...], str] = {}
        self._rewrite_cache_limit = 256
        self._use_rust_rewriter = (
            os.getenv("SQLCTX_RS_REWRITER", "0") == "1" if use_rust_rewriter is None else use_rust_rewriter
        )
        self._rust_no_fallback = (
            os.getenv("SQLCTX_RS_NO_FALLBACK", "0") == "1" if rust_no_fallback is None else rust_no_fallback
        )
        self.rust_fallback_reason: str | None = None
        self.last_engine_selection: dict[str, str | None] | None = None
        self._rust_module = None
        if self._use_rust_rewriter and self._rust_no_fallback:
            from sqlctx.rust_bridge import get_rust_module

            try:
                module = get_rust_module()
            except RustBackendUnavailableError:
                # Legacy dispatch validates framing before requesting the backend.
                module = None
            if callable(getattr(module, "inspect_transport_sql", None)):
                self._rust_module = module
                return
        _load_python_planner()
        self.generator = SQLGenerator(
            graph,
            dialect=dialect,
            enforce_visibility=enforce_visibility,
            allow_non_additive_unsafe=allow_non_additive_unsafe,
        )
        self._dialect_instance = self.generator._dialect_instance

    def _get_model_columns(self, model: Model) -> list[dict]:
        return self._model_columns(model) if self._model_columns else []

    def _route_rust(self, sql: str, user_attributes: dict | None, strict: bool) -> str | None:
        """Attempt the complete Rust rewrite before any Python semantic expansion."""
        from sqlctx.core.required_filters import has_required_filters, validate_required_filters_sql

        if has_required_filters(self.graph):
            if self.would_use_yardstick_rewrite(sql):
                raise ValueError("Required model filters require standard semantic SQL; Yardstick SQL is unsupported")
            validate_required_filters_sql(self.graph, sql, dialect=self.dialect)
        self.rust_fallback_reason = None
        self.last_engine_selection = {"engine": "python", "reason": None}
        if not self._use_rust_rewriter:
            return None
        self.last_engine_selection = {"engine": "passthrough", "reason": "No semantic compilation"}
        # Validate query framing without binding or rewriting semantic expressions.
        uses_table_function = self._has_measure_table_function(sql)
        uses_yardstick = uses_table_function or self.would_use_yardstick_rewrite(sql)
        if uses_table_function and (
            self.enforce_visibility
            or any(model.security is not None or model.invariant_filters for model in self.graph.models.values())
        ):
            raise ValueError("yardstick() is not supported while semantic security controls are active")
        if uses_yardstick and not uses_table_function and not self._rust_no_fallback:
            if missing := self._python_only_yardstick_capabilities(sql):
                self._select_python_fallback(UnsupportedSemanticFeaturesError(missing))
                return None
        if not uses_yardstick:
            from sqlctx.sql.ossie_discovery import is_ossie_discovery
            from sqlctx.sql.ossie_relational import RelationalCompiler, _measure_syntax

            try:
                statements = [
                    statement
                    for statement in sqlglot.parse(_measure_syntax(sql, self.dialect), dialect=self.dialect)
                    if statement is not None
                ]
            except SqlglotError as exc:
                if strict:
                    raise ValueError(f"Failed to parse SQL: {exc}") from exc
                return sql
            if len(statements) != 1:
                if strict:
                    raise ValueError("Multiple statements are not supported")
                return sql
            parsed = statements[0]
            ossie_compiler = RelationalCompiler(self.graph, self.dialect)
            ossie_query = (
                bool(ossie_compiler.models or self.graph.metadata.get("ossie_views")) and is_ossie_discovery(parsed)
            ) or ossie_compiler.relevant(parsed)
            if ossie_query:
                self._validate_ossie_controls()
            if not isinstance(parsed, (exp.Select, exp.SetOperation)) and not ossie_query:
                if strict:
                    raise ValueError("Only SELECT queries are supported")
                return sql
            if isinstance(parsed, exp.Select):
                if not parsed.expressions:
                    if strict:
                        raise ValueError("Query must select at least one metric or dimension")
                    return sql
                if parsed.args.get("from_") is None and any(isinstance(expr, exp.Star) for expr in parsed.expressions):
                    if strict:
                        raise ValueError("SELECT * requires a FROM clause with a single table")
                    return sql
            from sqlctx.sql.ossie_query import has_ossie_aggregate_query

            if (
                not ossie_query
                and not self._expression_tree_references_semantic_model(parsed)
                and not has_ossie_aggregate_query(parsed, self.graph)
            ):
                self.last_engine_selection = {"engine": "passthrough", "reason": "No semantic model reference"}
                return sql
            contextual_rust = (
                user_attributes is not None
                or self.use_preaggregations
                or self.allow_non_additive_unsafe
                or self.enforce_visibility
                or any(model.security is not None or model.invariant_filters for model in self.graph.models.values())
            )
            # Contextual Rust rewriting binds and renames user CTEs itself.
            # The legacy path still needs the preflight collision guard.
            if not contextual_rust:
                self._raise_on_user_cte_name_collision(parsed)
        self.last_engine_selection = {"engine": "rust", "reason": "Rust engine selected"}
        try:
            rewritten = rewrite_semantic_input(
                self.graph,
                sql,
                **({"model_columns": self._model_columns} if uses_yardstick and self._model_columns else {}),
                input_dialect="duckdb" if self.dialect == "postgres" else self.dialect,
                user_attributes=user_attributes,
                enforce_visibility=self.enforce_visibility,
                **({"use_preaggregations": True} if self.use_preaggregations else {}),
                **({"allow_non_additive_unsafe": True} if self.allow_non_additive_unsafe else {}),
                **({"sql_dialect": self.dialect, "output_dialect": self.dialect} if self.dialect != "duckdb" else {}),
            )
            self.last_engine_selection = {"engine": "rust", "reason": None}
            return rewritten
        except (RustBackendUnavailableError, UnsupportedSemanticFeaturesError) as exc:
            if self._rust_no_fallback:
                raise
            self._select_python_fallback(exc)
            return None
        except YardstickBindingError:
            # Rust follows a measure through SELECT * only. Python can also
            # compose a relation that filters or renames the measure view.
            if self._rust_no_fallback or not self._reads_measure_through_relation(sql):
                raise
            self._select_python_fallback(UnsupportedSemanticFeaturesError(["query.yardstick_measure_lineage"]))
            return None
        except ValueError:
            if uses_yardstick and not strict:
                self.last_engine_selection = {"engine": "passthrough", "reason": "Invalid Yardstick query"}
                return sql
            raise

    def _select_python_fallback(self, error: ValueError) -> None:
        self.rust_fallback_reason = f"{type(error).__name__}: {error}"
        self.last_engine_selection = {"engine": "python", "reason": self.rust_fallback_reason}

    def _python_only_yardstick_capabilities(self, sql: str) -> list[str]:
        """List the Yardstick forms in a query that only the Python engine evaluates.

        Rust rejects most of these. It binds LATERAL keys and struct fields to
        the wrong grain, so those must not reach it either.
        """
        if self.dialect != "duckdb":
            return []
        if _INLINE_MEASURE_RE.search(sql):
            return ["query.yardstick_inline_measure"]
        try:
            transformed, calls = self._replace_yardstick_aggregate_calls(
                self._expand_yardstick_curly_measure_references(sql)
            )
        except YardstickBindingError:
            # The Python rewrite reports what is unsupported about the call.
            return ["query.yardstick_aggregate_clauses"]
        except ValueError:
            return []
        capabilities = set()
        if any(call.window_sql is not None for call in calls):
            capabilities.add("query.yardstick_window")
        if any(call.decorated and call.window_sql is None for call in calls):
            capabilities.add("query.yardstick_aggregate_clauses")
        if calls and _PIVOT_RE.search(transformed):
            capabilities.add("query.yardstick_pivot")
        if capabilities:
            return sorted(capabilities)
        try:
            parsed = mark_cte_references(parse_fragment(transformed, self.dialect))
        except SqlglotError:
            return []
        for select in parsed.find_all(exp.Select):
            sources = self._extract_source_models_from_select(select)
            if not any(self._is_yardstick_model(name) for name in sources.values()):
                continue
            if any(isinstance(join.this, exp.Lateral) for join in select.args.get("joins") or []):
                capabilities.add("query.yardstick_lateral_join")
            fields = select.copy()
            self._separate_struct_fields(fields, sources)
            if fields != select:
                capabilities.add("query.yardstick_struct_field")
        return sorted(capabilities)

    def _reads_measure_through_relation(self, sql: str) -> bool:
        """Return whether a CTE or subquery hides the measure view behind a filter or projection."""
        try:
            transformed, calls = self._replace_yardstick_aggregate_calls(
                self._expand_yardstick_curly_measure_references(sql)
            )
            parsed = self._bind_ctes(parse_fragment(transformed, self.dialect), calls)
            return self._bind_yardstick_relations(parsed, {call.placeholder: call for call in calls}, {}) is not self
        except YardstickBindingError:
            # Python explains why it cannot compose this relation either.
            return True
        except (SqlglotError, ValueError):
            return False

    def rewrite(self, sql: str, strict: bool = True, user_attributes: dict | None = None) -> str:
        """Rewrite with the requested engine, falling back only for typed capability failures."""
        if self._rust_module is not None:
            return self.explain(sql, strict=strict, user_attributes=user_attributes).rewritten_sql
        rewritten = self._route_rust(sql, user_attributes, strict)
        if rewritten is not None:
            return rewritten
        selection = self.last_engine_selection
        result = self._rewrite_python(sql, strict=strict, user_attributes=user_attributes)
        self.last_engine_selection = selection
        if result.strip() == sql.strip():
            return result
        return self._render_ossie_windows(result)

    def _render_ossie_windows(self, sql: str) -> str:
        """Retain window placement through the final relational wrapper."""
        if not re.search(r"\bOVER\s*\(", sql, re.IGNORECASE) or not any(
            (model.metadata or {}).get("ossie_scope_name") for model in self.graph.models.values()
        ):
            return sql
        from sqlctx.sql.rendering import render_sql

        return render_sql(parse_fragment(sql, self.dialect), dialect=self._dialect_instance)

    def explain(self, sql: str, strict: bool = True, user_attributes: dict | None = None) -> RewriteExplanation:
        """Explain the engine that actually compiles the semantic query."""
        if self._rust_module is not None:
            from sqlctx.sql.native_rewrite import explain_native_sql

            return explain_native_sql(
                self, sql, strict=strict, user_attributes=user_attributes, transport="QueryRewriter"
            )
        rewritten = self._route_rust(sql, user_attributes, strict)
        if rewritten is not None:
            if self.last_engine_selection["engine"] == "passthrough":
                return self._passthrough_explanation(sql, reason=self.last_engine_selection["reason"])
            yardstick = self.would_use_yardstick_rewrite(sql) or self._has_measure_table_function(sql)
            chosen_plan = "yardstick_semantic_sql" if yardstick else "rust_semantic_rewriter"
            return RewriteExplanation(
                input_sql=sql,
                rewritten_sql=rewritten,
                chosen_plan=chosen_plan,
                source_kind="yardstick" if yardstick else "rust",
                candidate_plans=[CandidatePlan(name=chosen_plan, valid=True, reason="Rust engine selected")],
            )
        selection = self.last_engine_selection
        result = self._explain_python(sql, strict=strict, user_attributes=user_attributes)
        self.last_engine_selection = selection
        if result.chosen_plan != "passthrough_plain_sql":
            result.rewritten_sql = self._render_ossie_windows(result.rewritten_sql)
        return result

    def _validate_ossie_controls(self):
        from sqlctx.core.required_filters import has_required_filters

        if (
            self.enforce_visibility
            or has_required_filters(self.graph)
            or any(model.security is not None or model.invariant_filters for model in self.graph.models.values())
        ):
            raise ValueError("Ossie relational queries are unavailable while semantic security controls are active")

    def _compile_ossie_python(self, sql):
        if self.would_use_yardstick_rewrite(sql) or self._has_measure_table_function(sql):
            return None
        from sqlctx.sql.ossie_discovery import compile_ossie_discovery
        from sqlctx.sql.ossie_relational import RelationalCompiler, _measure_syntax, compile_ossie_relational_query

        discovery = compile_ossie_discovery(_measure_syntax(sql, self.dialect), self.graph, self.dialect)
        if discovery is not None:
            self._validate_ossie_controls()
            return discovery
        compiler = RelationalCompiler(self.graph, self.dialect)
        if (
            compiler.models
            or self.graph.metadata.get("ossie_views")
            or re.search(r"\b(?:TO_MEASURE|MEASURE)\b", sql, re.IGNORECASE)
        ):
            parsed = compiler.parse(sql)
            if compiler.relevant(parsed):
                self._validate_ossie_controls()
                return compile_ossie_relational_query(sql, self.graph, self.dialect)
        return None

    def _rewrite_python(self, sql: str, strict: bool = True, user_attributes: dict | None = None) -> str:
        """Rewrite user SQL to use semantic layer.

        Supports:
        - Direct semantic layer queries: SELECT revenue FROM orders
        - CTEs with semantic queries: WITH agg AS (SELECT revenue FROM orders) SELECT * FROM agg
        - Subqueries: SELECT * FROM (SELECT revenue FROM orders) WHERE revenue > 100

        Args:
            sql: User SQL query
            strict: If True, raise errors for invalid SQL or non-SELECT queries.
                   If False, pass through queries that can't be rewritten.
            user_attributes: Optional per-user security attributes threaded into the underlying
                SQL generation so access gates, deny-by-default, and row filters are evaluated
                against the caller.

        Returns:
            Rewritten SQL using semantic layer

        Raises:
            ValueError: If SQL cannot be rewritten (unsupported features, invalid references, etc.)
                       Only raised when strict=True
        """
        ossie = self._compile_ossie_python(sql)
        if ossie is not None:
            return ossie
        sql = self._expand_yardstick_table_functions(sql.strip(), user_attributes=user_attributes)
        # Expose the attributes to the internal generate() calls for this rewrite.
        self._rewrite_user_attributes = user_attributes
        # Never serve a per-user rewrite from the shared cache (another user's access decision
        # could be baked in); only cache the attribute-free case.
        # Context-loss warnings must be observable on every compilation, including
        # after a caller changes its Python warnings-as-errors policy.
        use_cache = user_attributes is None and not yardstick_warnings_may_apply(self.graph, sql)
        cache_key = (getattr(self.graph, "_version", 0), self.dialect, self.use_preaggregations, strict, sql)
        cached = self._rewrite_cache.get(cache_key) if use_cache else None
        if cached is not None:
            return cached

        def cache_result(result: str) -> str:
            if not use_cache:
                return result
            if len(self._rewrite_cache) >= self._rewrite_cache_limit:
                self._rewrite_cache.pop(next(iter(self._rewrite_cache)))
            self._rewrite_cache[cache_key] = result
            return result

        if self._looks_like_yardstick_query(sql):
            try:
                return cache_result(self._rewrite_yardstick_query(sql, strict=strict))
            except _EXPECTED_REWRITE_FAILURES:
                if strict:
                    raise
                # Keep non-strict passthrough behavior when Yardstick rewrite cannot be applied safely.
                return cache_result(sql)

        # Handle multiple statements (some PostgreSQL clients send these).
        # Use sqlglot.parse() so semicolons inside string literals are not
        # mistaken for statement separators.
        if ";" in sql:
            try:
                statements = sqlglot.parse(sql, dialect=self.dialect)
            except SqlglotError:
                if strict:
                    raise
                # In non-strict mode, pass through unparseable SQL
                return cache_result(sql)
            if len(statements) > 1:
                if strict:
                    raise ValueError("Multiple statements are not supported")
                # In non-strict mode, pass through
                return cache_result(sql)

        # Parse SQL
        try:
            parsed = self._bind_ctes(parse_fragment(sql, self.dialect))
        except SqlglotError as e:
            if strict:
                raise ValueError(f"Failed to parse SQL: {e}") from e
            # In non-strict mode, pass through unparseable SQL (e.g., SHOW, SET commands)
            return cache_result(sql)

        if not isinstance(parsed, (exp.Select, exp.SetOperation)) or any(
            isinstance(node, (exp.DML, exp.DDL, exp.Into, exp.Command)) for node in parsed.walk()
        ):
            if strict:
                raise ValueError("Only SELECT queries are supported")
            # In non-strict mode, pass through non-SELECT queries
            return cache_result(sql)

        # Check the original scopes before recursive rewrites remove semantic
        # aliases or an island optimizer leaves an unsupported scope untouched.
        for select in parsed.find_all(exp.Select):
            semantic_sources = self._source_aliases(select)
            if semantic_sources:
                for clause in self._current_select_clause_expressions(select):
                    self._validate_subquery_correlations(clause, semantic_sources)

        if isinstance(parsed, exp.SetOperation):
            if not self._expression_tree_references_semantic_model(parsed):
                return cache_result(sql)
            self._expand_semantic_stars(parsed)
            self._raise_on_user_cte_name_collision(parsed)
            return cache_result(self._rewrite_set_operation(parsed))

        if self._graph_has_yardstick_models() and self._contains_implicit_yardstick_measure_query(parsed):
            try:
                return cache_result(self._rewrite_yardstick_query(sql, strict=strict, allow_plain_measures=True))
            except _EXPECTED_REWRITE_FAILURES:
                if strict:
                    raise
                return cache_result(sql)

        # Projection-only SQL (no root FROM/CTE) should pass through unless Yardstick paths above matched.
        if parsed.args.get("from_") is None and parsed.args.get("with_") is None:
            if any(isinstance(expr, exp.Star) for expr in parsed.expressions):
                if strict:
                    raise ValueError("SELECT * requires a FROM clause with a single table")
                return cache_result(sql)
            return cache_result(sql)

        references_semantic_model = self._select_tree_references_semantic_model(parsed)
        if not references_semantic_model:
            return cache_result(sql)

        self._expand_semantic_stars(parsed)
        self._raise_on_user_cte_name_collision(parsed)

        # Check if this is a CTE-based query or has subqueries
        if self._has_nested_query(parsed):
            # Handle CTEs and subqueries
            return cache_result(self._rewrite_with_ctes_or_subqueries(parsed))

        # Otherwise, treat as simple semantic layer query
        return cache_result(self._rewrite_simple_query(parsed))

    def _has_nested_query(self, select: exp.Select) -> bool:
        """Use the same recursive rewrite path when planning and explaining a SELECT."""
        return bool(
            select.args.get("with_")
            or self._has_subquery_in_from(select)
            or any(isinstance(join.this, exp.Subquery) for join in select.args.get("joins") or [])
            or self._current_select_clause_subqueries(select)
            or self._current_select_clause_exists(select)
        )

    def _bind_ctes(self, parsed: exp.Expression, calls: Sequence[_YardstickAggregateCall] = ()) -> exp.Expression:
        """Resolve CTE names before any table is treated as a semantic model."""

        def rewrite_nested(query: str) -> str:
            return self._rewrite_yardstick_query(query) if self._looks_like_yardstick_query(query) else query

        for call in calls:
            call.rewrite_context(lambda text: rewrite_subqueries(text, rewrite_nested, self.dialect))
        if parsed.find(exp.With) is None:
            return parsed
        mark_cte_references(parsed)
        renames = rename_captured_ctes(
            parsed,
            is_model=self._table_is_semantic_model,
            source_names=self._model_source_names,
        )
        parsed.meta["sqlctx_cte_renames"] = renames
        for call in calls if renames else ():
            call.rewrite_context(lambda text: rename_ctes_in_fragment(text, renames, self.dialect))
        return parsed

    def _model_source_names(self) -> set[str]:
        """Return the unqualified physical tables that model expansion can read."""
        names: set[str] = set()
        for model in self.graph.models.values():
            relations = [model.sql] if model.sql else [f"SELECT 1 FROM {model.table or model.name}"]
            expressions = [field.sql for field in (*model.dimensions, *model.metrics) if field.sql]
            relations += [f"SELECT {sql}" for sql in expressions if re.search(r"\bselect\b", sql, re.IGNORECASE)]
            for relation in relations:
                try:
                    names |= catalog_table_names(parse_fragment(relation.replace("{model}", "__model"), self.dialect))
                except SqlglotError:
                    # Model SQL that SQLGlot cannot parse is reported when it is expanded.
                    continue
        return names

    def _resolve_model_name(self, identifier: exp.Identifier) -> str | None:
        """Resolve a table using the dialect's rules for quoted and unquoted names."""
        if not isinstance(identifier, exp.Identifier):
            return None
        name = identifier.name
        if name in self.graph.models:
            return name
        dialect = sqlglot.Dialect.get_or_raise(self.dialect)
        normalized = dialect.normalize_identifier(identifier.copy()).name
        if normalized == dialect.normalize_identifier(exp.to_identifier("metrics")).name:
            return "metrics"
        for model_name in self.graph.models:
            if dialect.normalize_identifier(exp.to_identifier(model_name, quoted=False)).name == normalized:
                return model_name
        return None

    def _source_aliases(self, select: exp.Select) -> dict[str, str]:
        """Map source aliases in this SELECT scope to semantic model names."""
        aliases: dict[str, str] = {}

        def add_table(table_expr: exp.Expression | None) -> None:
            if not isinstance(table_expr, exp.Table) or is_cte_reference(table_expr):
                return
            model_name = self._resolve_model_name(table_expr.this)
            if model_name is not None:
                aliases[table_expr.alias_or_name] = model_name
                aliases[table_expr.name] = model_name
                aliases[model_name] = model_name

        from_clause = select.args.get("from_")
        if from_clause:
            add_table(from_clause.this)
        for join in select.args.get("joins") or []:
            add_table(join.this)

        return aliases

    def _normalize_source_aliases(self, expression: exp.Expression) -> exp.Expression:
        """Rewrite table aliases in column refs to semantic model names."""
        aliases = getattr(self, "table_aliases", {})
        if not aliases:
            return expression

        rewritten = expression.copy()
        for column in self._columns_without_nested_scopes(rewritten):
            if column.table in aliases:
                column.set("table", exp.to_identifier(aliases[column.table]))
        return rewritten

    def _explain_python(
        self,
        sql: str,
        strict: bool = True,
        user_attributes: dict | None = None,
    ) -> RewriteExplanation:
        """Explain how a SQL query would be rewritten by the semantic layer.

        The explanation follows the same routing as rewrite() but returns
        structured planner state and candidate decisions instead of only SQL.
        """
        ossie = self._compile_ossie_python(sql)
        if ossie is not None:
            return RewriteExplanation(
                input_sql=sql, rewritten_sql=ossie, chosen_plan="ossie_relational", source_kind="ossie"
            )
        sql = sql.strip()
        self._rewrite_user_attributes = user_attributes

        expanded_sql = self._expand_yardstick_table_functions(sql, user_attributes=user_attributes)
        if expanded_sql != sql:
            return RewriteExplanation(
                input_sql=sql,
                rewritten_sql=self._rewrite_python(expanded_sql, strict=strict, user_attributes=user_attributes),
                chosen_plan="yardstick_semantic_sql",
                source_kind="yardstick",
                candidate_plans=[
                    CandidatePlan(
                        name="yardstick_semantic_sql",
                        valid=True,
                        reason="query uses the literal-query Yardstick table function",
                    )
                ],
                warnings=["Yardstick semantic SQL uses a separate rewrite path."],
            )

        if self._looks_like_yardstick_query(sql):
            try:
                rewritten_sql = self._rewrite_yardstick_query(sql, strict=strict)
            except _EXPECTED_REWRITE_FAILURES as e:
                if strict:
                    raise
                return self._passthrough_explanation(
                    sql,
                    reason="yardstick_rewrite_failed",
                    warning=f"Yardstick rewrite failed: {e}",
                )

            return RewriteExplanation(
                input_sql=sql,
                rewritten_sql=rewritten_sql,
                chosen_plan="yardstick_semantic_sql",
                source_kind="yardstick",
                candidate_plans=[
                    CandidatePlan(
                        name="yardstick_semantic_sql",
                        valid=True,
                        reason="query uses Yardstick semantic SQL syntax",
                    ),
                    CandidatePlan(
                        name="direct_semantic",
                        valid=False,
                        reason="primary semantic SQL planner does not handle Yardstick syntax",
                    ),
                ],
                warnings=["Yardstick semantic SQL uses a separate rewrite path."],
            )

        if ";" in sql:
            try:
                statements = sqlglot.parse(sql, dialect=self.dialect)
            except SqlglotError as e:
                if strict:
                    raise
                return self._passthrough_explanation(
                    sql,
                    reason="parse_failed",
                    warning=f"SQL parse failed: {e}",
                )
            if len(statements) > 1:
                if strict:
                    raise ValueError("Multiple statements are not supported")
                return self._passthrough_explanation(sql, reason="multiple_statements")

        try:
            parsed = self._bind_ctes(parse_fragment(sql, self.dialect))
        except SqlglotError as e:
            if strict:
                raise ValueError(f"Failed to parse SQL: {e}") from e
            return self._passthrough_explanation(
                sql,
                reason="parse_failed",
                warning=f"SQL parse failed: {e}",
            )

        if not isinstance(parsed, (exp.Select, exp.SetOperation)):
            if strict:
                raise ValueError("Only SELECT queries are supported")
            return self._passthrough_explanation(sql, reason="not_select")

        if isinstance(parsed, exp.SetOperation):
            if not self._expression_tree_references_semantic_model(parsed):
                return self._passthrough_explanation(sql, reason="no_semantic_model_reference")
            self._expand_semantic_stars(parsed)
            self._raise_on_user_cte_name_collision(parsed)
            return self._explain_set_operation(sql, parsed)

        if self._graph_has_yardstick_models() and self._contains_implicit_yardstick_measure_query(parsed):
            try:
                rewritten_sql = self._rewrite_yardstick_query(sql, strict=strict, allow_plain_measures=True)
            except _EXPECTED_REWRITE_FAILURES as e:
                if strict:
                    raise
                return self._passthrough_explanation(
                    sql,
                    reason="yardstick_rewrite_failed",
                    warning=f"Yardstick rewrite failed: {e}",
                )
            return RewriteExplanation(
                input_sql=sql,
                rewritten_sql=rewritten_sql,
                chosen_plan="yardstick_semantic_sql",
                source_kind="yardstick",
                candidate_plans=[
                    CandidatePlan(
                        name="yardstick_semantic_sql",
                        valid=True,
                        reason="query uses implicit Yardstick measure syntax",
                    )
                ],
                warnings=["Yardstick semantic SQL uses a separate rewrite path."],
            )

        if parsed.args.get("from_") is None and parsed.args.get("with_") is None:
            if any(isinstance(expr, exp.Star) for expr in parsed.expressions):
                if strict:
                    raise ValueError("SELECT * requires a FROM clause with a single table")
                return self._passthrough_explanation(sql, reason="select_star_without_from")
            return self._passthrough_explanation(sql, reason="projection_only")

        references_semantic_model = self._select_tree_references_semantic_model(parsed)
        if not references_semantic_model:
            return self._passthrough_explanation(sql, reason="no_semantic_model_reference")

        self._expand_semantic_stars(parsed)
        self._raise_on_user_cte_name_collision(parsed)

        if self._has_nested_query(parsed):
            return self._explain_ctes_or_subqueries(sql, parsed)

        explicit_join_filters = []
        if parsed.args.get("joins"):
            explicit_join_filters = self._validate_explicit_semantic_joins(parsed)

        self.inferred_table = self._extract_from_table(parsed)
        self.table_aliases = self._source_aliases(parsed)
        if self._needs_expression_postprocess(parsed):
            rewritten_sql = self._rewrite_expression_query(parsed, extra_filters=explicit_join_filters)
            return RewriteExplanation(
                input_sql=sql,
                rewritten_sql=rewritten_sql,
                chosen_plan="semantic_plus_postprocess",
                source_kind=self._source_kind_for_table(self.inferred_table),
                candidate_plans=[
                    CandidatePlan(
                        name="semantic_plus_postprocess",
                        valid=True,
                        reason="SQL expression is evaluated over semantically generated fields",
                    ),
                    CandidatePlan(
                        name="passthrough_plain_sql",
                        valid=False,
                        reason="query references a semantic model",
                    ),
                ],
                post_process=parsed.sql(dialect=self.dialect),
                applied_rules=["semantic_expression_postprocess"],
            )

        plan = self._plan_simple_query(parsed)
        rewritten_sql = self._generate_from_plan(plan, parsed)
        return self._explanation_from_plan(sql, plan, rewritten_sql)

    def _passthrough_explanation(self, sql: str, reason: str, warning: str | None = None) -> RewriteExplanation:
        warnings = [warning] if warning else []
        return RewriteExplanation(
            input_sql=sql,
            rewritten_sql=sql,
            chosen_plan="passthrough_plain_sql",
            source_kind="plain_sql",
            candidate_plans=[
                CandidatePlan(
                    name="passthrough_plain_sql",
                    valid=True,
                    reason=reason,
                ),
                CandidatePlan(
                    name="direct_semantic",
                    valid=False,
                    reason="query does not reference a semantic model",
                ),
            ],
            warnings=warnings,
        )

    def _explain_ctes_or_subqueries(self, sql: str, parsed: exp.Select) -> RewriteExplanation:
        optimization, rejected_rules = self._optimize_wrapped_semantic_query(parsed)
        if optimization is not None:
            explanation = self._explanation_from_plan(
                sql, optimization.plan, self._generate_from_plan(optimization.plan, parsed)
            )
            explanation.pushed_filters = optimization.pushed_filters
            explanation.applied_rules = optimization.applied_rules
            explanation.rejected_rules = optimization.rejected_rules
            return explanation

        root_references_semantic_model = self._references_semantic_model(parsed)

        rewritten_sql, semantic_islands, island_rejected_rules, warnings = (
            self._rewrite_with_ctes_or_subqueries_and_islands(parsed.copy())
        )
        semantic_scopes = [island.plan for island in semantic_islands]
        if not semantic_scopes:
            semantic_scopes, scope_warnings = self._collect_semantic_scopes(parsed)
            warnings.extend(scope_warnings)
        rejected_rules = {**rejected_rules, **island_rejected_rules}

        if root_references_semantic_model and len(semantic_scopes) == 1:
            chosen_plan = semantic_scopes[0].candidate_kind
            source_kind = semantic_scopes[0].source_kind
        else:
            chosen_plan = "semantic_plus_postprocess"
            source_kind = "subquery"

        candidate_plans = self._candidate_plans_for_scopes(semantic_scopes, chosen_plan)
        return RewriteExplanation(
            input_sql=sql,
            rewritten_sql=rewritten_sql,
            chosen_plan=chosen_plan,
            source_kind=source_kind,
            metrics=self._dedupe([metric for scope in semantic_scopes for metric in scope.metrics]),
            dimensions=self._dedupe([dimension for scope in semantic_scopes for dimension in scope.dimensions]),
            filters=self._dedupe([filter_expr for scope in semantic_scopes for filter_expr in scope.filters]),
            row_filters=self._dedupe([filter_expr for scope in semantic_scopes for filter_expr in scope.row_filters]),
            aggregate_filters=self._dedupe(
                [filter_expr for scope in semantic_scopes for filter_expr in scope.aggregate_filters]
            ),
            candidate_plans=candidate_plans,
            semantic_scopes=semantic_scopes,
            semantic_islands=[island.to_dict() for island in semantic_islands],
            post_process=parsed.sql(dialect=self.dialect) if not root_references_semantic_model else None,
            applied_rules=self._dedupe(
                [
                    *(
                        ["set_operation_branch_optimization"]
                        if any(island.source_kind == "set_operation_branch" for island in semantic_islands)
                        else []
                    ),
                    *[rule for island in semantic_islands for rule in island.applied_rules],
                ]
            ),
            rejected_rules=rejected_rules,
            warnings=warnings,
        )

    def _explain_set_operation(self, sql: str, parsed: exp.SetOperation) -> RewriteExplanation:
        rewritten_sql, semantic_islands, rejected_rules, warnings = self._rewrite_set_operation_with_islands(
            parsed.copy()
        )
        semantic_scopes = [island.plan for island in semantic_islands]
        chosen_plan = "semantic_plus_postprocess" if semantic_scopes else "passthrough_plain_sql"
        candidate_plans = self._candidate_plans_for_scopes(semantic_scopes, chosen_plan)
        if semantic_scopes:
            candidate_plans.append(
                CandidatePlan(
                    name="set_operation_branch_optimization",
                    valid=True,
                    reason="semantic branches inside a set operation were optimized independently",
                    details={"island_count": len(semantic_islands)},
                )
            )

        return RewriteExplanation(
            input_sql=sql,
            rewritten_sql=rewritten_sql,
            chosen_plan=chosen_plan,
            source_kind="set_operation",
            metrics=self._dedupe([metric for scope in semantic_scopes for metric in scope.metrics]),
            dimensions=self._dedupe([dimension for scope in semantic_scopes for dimension in scope.dimensions]),
            filters=self._dedupe([filter_expr for scope in semantic_scopes for filter_expr in scope.filters]),
            row_filters=self._dedupe([filter_expr for scope in semantic_scopes for filter_expr in scope.row_filters]),
            aggregate_filters=self._dedupe(
                [filter_expr for scope in semantic_scopes for filter_expr in scope.aggregate_filters]
            ),
            candidate_plans=candidate_plans,
            semantic_scopes=semantic_scopes,
            semantic_islands=[island.to_dict() for island in semantic_islands],
            post_process=parsed.sql(dialect=self.dialect),
            applied_rules=self._dedupe(
                [
                    *(["set_operation_branch_optimization"] if semantic_scopes else []),
                    *[rule for island in semantic_islands for rule in island.applied_rules],
                ]
            ),
            rejected_rules=rejected_rules,
            warnings=warnings,
        )

    def _optimize_wrapped_semantic_query(
        self, parsed: exp.Select
    ) -> tuple[_WrappedOptimization | None, dict[str, str]]:
        rejected_rules: dict[str, str] = {}

        if any(self._has_expression_pagination(scope) for scope in parsed.find_all(exp.Select)):
            rejected_rules["safe_limit_pushdown"] = "pagination expression must stay in its original scope"
            return None, rejected_rules

        qualify_topn_optimization = self._optimize_qualify_row_number_topn(parsed, rejected_rules)
        if qualify_topn_optimization is not None:
            return qualify_topn_optimization, rejected_rules

        topn_optimization = self._optimize_global_row_number_topn(parsed, rejected_rules)
        if topn_optimization is not None:
            return topn_optimization, rejected_rules

        cte_chain_optimization = self._optimize_linear_cte_chain(parsed, rejected_rules)
        if cte_chain_optimization is not None:
            return cte_chain_optimization, rejected_rules

        source = self._wrapped_semantic_source(parsed, rejected_rules)
        if source is None:
            return None, rejected_rules

        try:
            plan = self._plan_simple_query(source.inner_select.copy())
        except _EXPECTED_REWRITE_FAILURES as e:
            rejected_rules["wrapped_semantic_optimizer"] = f"inner semantic query cannot be planned: {e}"
            return None, rejected_rules

        output_name_to_ref = self._plan_output_name_to_ref(plan)

        if self._outer_has_aggregate_boundary(parsed):
            same_grain = self._analyze_same_grain_aggregate_wrapper(
                parsed,
                source,
                plan,
                output_name_to_ref,
                rejected_rules,
            )
            if same_grain is not None:
                plan.metrics = same_grain.metrics
                plan.dimensions = same_grain.dimensions
                plan.aliases = same_grain.aliases

                applied_rules = ["wrapper_flattening", *same_grain.applied_rules]
                pushed_filters: list[str] = []

                filters = self._translated_outer_filters(parsed, source, plan, output_name_to_ref, rejected_rules)
                if filters is None:
                    return None, rejected_rules
                if filters.filters:
                    plan.filters = [*plan.filters, *filters.filters]
                    plan.row_filters = [*plan.row_filters, *filters.row_filters]
                    plan.aggregate_filters = [*plan.aggregate_filters, *filters.aggregate_filters]
                    pushed_filters = filters.filters
                    if filters.row_filters:
                        applied_rules.append("safe_filter_pushdown")
                    if filters.aggregate_filters:
                        applied_rules.append("safe_metric_filter_having_pushdown")

                order_by = self._translated_outer_order_by(
                    parsed,
                    source,
                    same_grain.visible_name_to_ref,
                    output_name_to_ref,
                    same_grain.projected_refs,
                    rejected_rules,
                )
                if order_by is None:
                    return None, rejected_rules
                if order_by:
                    plan.order_by = order_by
                    applied_rules.append("safe_order_pushdown")

                if not self._apply_outer_limit_offset(parsed, plan, rejected_rules):
                    return None, rejected_rules
                if parsed.args.get("limit") is not None or parsed.args.get("offset") is not None:
                    applied_rules.append("safe_limit_pushdown")

                plan.eligibility = self._plan_eligibility(plan)
                plan.candidate_kind = self._chosen_candidate_kind(plan)
                plan.candidate_plans = self._candidate_plans_for_plan(plan)
                plan.candidate_plans.append(
                    CandidatePlan(
                        name="same_grain_metric_wrapper",
                        valid=True,
                        reason="outer GROUP BY repeats the inner semantic output grain",
                    )
                )
                if plan.candidate_kind == "single_model_preaggregation":
                    applied_rules.append("preaggregation_route_selection")
                if plan.candidate_kind == "join_key_preaggregation":
                    applied_rules.append("join_key_preaggregation_route_selection")
                if plan.candidate_kind == "fanout_preaggregation":
                    applied_rules.append("fanout_strategy_selection")
                plan.applied_rules = self._dedupe(applied_rules)
                plan.rejected_rules = rejected_rules

                return (
                    _WrappedOptimization(
                        plan=plan,
                        pushed_filters=pushed_filters,
                        applied_rules=plan.applied_rules,
                        rejected_rules=rejected_rules,
                    ),
                    rejected_rules,
                )

            aggregate_boundary = self._analyze_wrapper_aggregate_boundary(
                parsed,
                source,
                plan,
                output_name_to_ref,
                rejected_rules,
            )
            if aggregate_boundary is None:
                return None, rejected_rules

            plan.metrics = aggregate_boundary.metrics
            plan.dimensions = aggregate_boundary.dimensions
            plan.aliases = aggregate_boundary.aliases
            plan.timestamp_dimensions = aggregate_boundary.timestamp_dimensions
            if aggregate_boundary.pushed_filters:
                plan.filters = [*plan.filters, *aggregate_boundary.pushed_filters]
                plan.row_filters = [*plan.row_filters, *aggregate_boundary.row_filters]
                plan.aggregate_filters = [*plan.aggregate_filters, *aggregate_boundary.aggregate_filters]

            applied_rules = ["wrapper_flattening", *aggregate_boundary.applied_rules]

            order_by = self._translated_outer_order_by(
                parsed,
                source,
                aggregate_boundary.visible_name_to_ref,
                output_name_to_ref,
                aggregate_boundary.projected_refs,
                rejected_rules,
            )
            if order_by is None:
                return None, rejected_rules
            if order_by:
                plan.order_by = order_by
                applied_rules.append("safe_order_pushdown")

            if not self._apply_outer_limit_offset(parsed, plan, rejected_rules):
                return None, rejected_rules
            if parsed.args.get("limit") is not None or parsed.args.get("offset") is not None:
                applied_rules.append("safe_limit_pushdown")

            plan.eligibility = self._plan_eligibility(plan)
            plan.candidate_kind = self._chosen_candidate_kind(plan)
            plan.candidate_plans = self._candidate_plans_for_plan(plan)
            plan.candidate_plans.append(
                CandidatePlan(
                    name="aggregate_boundary_rollup",
                    valid=True,
                    reason="outer aggregate rolls up semantic metric outputs",
                )
            )
            if plan.candidate_kind == "single_model_preaggregation":
                applied_rules.append("preaggregation_route_selection")
            if plan.candidate_kind == "join_key_preaggregation":
                applied_rules.append("join_key_preaggregation_route_selection")
            if plan.candidate_kind == "fanout_preaggregation":
                applied_rules.append("fanout_strategy_selection")
            plan.applied_rules = self._dedupe(applied_rules)
            plan.rejected_rules = rejected_rules

            return (
                _WrappedOptimization(
                    plan=plan,
                    pushed_filters=aggregate_boundary.pushed_filters,
                    applied_rules=plan.applied_rules,
                    rejected_rules=rejected_rules,
                ),
                rejected_rules,
            )

        if self._wrapper_has_blocking_features(parsed, rejected_rules):
            distinct_optimization = self._optimize_dimension_distinct_wrapper(
                parsed,
                source,
                plan,
                output_name_to_ref,
                rejected_rules,
            )
            if distinct_optimization is not None:
                return distinct_optimization, rejected_rules
            return None, rejected_rules

        projection = self._analyze_wrapper_projection(parsed, source, plan, output_name_to_ref, rejected_rules)
        if projection is None:
            return None, rejected_rules

        plan.metrics = projection.metrics
        plan.dimensions = projection.dimensions
        plan.aliases = projection.aliases

        applied_rules = ["wrapper_flattening", *projection.applied_rules]
        pushed_filters: list[str] = []

        filters = self._translated_outer_filters(parsed, source, plan, output_name_to_ref, rejected_rules)
        if filters is None:
            return None, rejected_rules
        if filters.filters:
            plan.filters = [*plan.filters, *filters.filters]
            plan.row_filters = [*plan.row_filters, *filters.row_filters]
            plan.aggregate_filters = [*plan.aggregate_filters, *filters.aggregate_filters]
            pushed_filters = filters.filters
            if filters.row_filters:
                applied_rules.append("safe_filter_pushdown")
            if filters.aggregate_filters:
                applied_rules.append("safe_metric_filter_having_pushdown")

        order_by = self._translated_outer_order_by(
            parsed,
            source,
            projection.visible_name_to_ref,
            output_name_to_ref,
            projection.projected_refs,
            rejected_rules,
        )
        if order_by is None:
            return None, rejected_rules
        if order_by:
            plan.order_by = order_by
            applied_rules.append("safe_order_pushdown")

        if not self._apply_outer_limit_offset(parsed, plan, rejected_rules):
            return None, rejected_rules
        if parsed.args.get("limit") is not None or parsed.args.get("offset") is not None:
            applied_rules.append("safe_limit_pushdown")

        plan.eligibility = self._plan_eligibility(plan)
        plan.candidate_kind = self._chosen_candidate_kind(plan)
        plan.candidate_plans = self._candidate_plans_for_plan(plan)
        if plan.candidate_kind == "single_model_preaggregation":
            applied_rules.append("preaggregation_route_selection")
        if plan.candidate_kind == "join_key_preaggregation":
            applied_rules.append("join_key_preaggregation_route_selection")
        if plan.candidate_kind == "fanout_preaggregation":
            applied_rules.append("fanout_strategy_selection")
        plan.applied_rules = self._dedupe(applied_rules)
        plan.rejected_rules = rejected_rules

        return (
            _WrappedOptimization(
                plan=plan,
                pushed_filters=pushed_filters,
                applied_rules=plan.applied_rules,
                rejected_rules=rejected_rules,
            ),
            rejected_rules,
        )

    def _finalize_wrapped_optimization(
        self,
        plan: SemanticQueryPlan,
        applied_rules: list[str],
        pushed_filters: list[str],
        rejected_rules: dict[str, str],
        extra_candidate: CandidatePlan | None = None,
    ) -> _WrappedOptimization:
        plan.eligibility = self._plan_eligibility(plan)
        plan.candidate_kind = self._chosen_candidate_kind(plan)
        plan.candidate_plans = self._candidate_plans_for_plan(plan)
        if extra_candidate is not None:
            plan.candidate_plans.append(extra_candidate)
        if plan.candidate_kind == "single_model_preaggregation":
            applied_rules.append("preaggregation_route_selection")
        if plan.candidate_kind == "join_key_preaggregation":
            applied_rules.append("join_key_preaggregation_route_selection")
        if plan.candidate_kind == "fanout_preaggregation":
            applied_rules.append("fanout_strategy_selection")
        plan.applied_rules = self._dedupe(applied_rules)
        plan.rejected_rules = rejected_rules
        return _WrappedOptimization(
            plan=plan,
            pushed_filters=pushed_filters,
            applied_rules=plan.applied_rules,
            rejected_rules=rejected_rules,
        )

    def _optimize_linear_cte_chain(
        self,
        parsed: exp.Select,
        rejected_rules: dict[str, str],
    ) -> _WrappedOptimization | None:
        with_clause = parsed.args.get("with_")
        if not with_clause or len(with_clause.expressions) < 2:
            return None

        from_clause = parsed.args.get("from_")
        if not from_clause or not isinstance(from_clause.this, exp.Table):
            rejected_rules["linear_cte_chain_flattening"] = "root query does not read from a CTE"
            return None

        ctes_by_name = {cte.alias: cte for cte in with_clause.expressions}
        if len(ctes_by_name) != len(with_clause.expressions):
            rejected_rules["linear_cte_chain_flattening"] = "duplicate CTE aliases are not supported"
            return None

        root_name = from_clause.this.name
        if root_name not in ctes_by_name:
            return None

        cte_names = set(ctes_by_name)
        reference_counts = {name: 0 for name in cte_names}
        for table in parsed.find_all(exp.Table):
            if table.name in reference_counts:
                reference_counts[table.name] += 1
        multi_refs = [name for name, count in reference_counts.items() if count > 1]
        if multi_refs:
            rejected_rules["linear_cte_chain_flattening"] = "CTE referenced more than once"
            return None

        chain_names_reversed: list[str] = []
        current_name = root_name
        base_cte = None
        while current_name in ctes_by_name:
            cte = ctes_by_name[current_name]
            cte_select = cte.this
            if not isinstance(cte_select, exp.Select):
                rejected_rules["linear_cte_chain_flattening"] = "chain CTE is not a SELECT"
                return None
            chain_names_reversed.append(current_name)
            if self._references_semantic_model(cte_select):
                base_cte = cte
                break
            cte_from = cte_select.args.get("from_")
            if (
                not cte_from
                or not isinstance(cte_from.this, exp.Table)
                or cte_from.this.name not in ctes_by_name
                or cte_select.args.get("joins")
            ):
                rejected_rules["linear_cte_chain_flattening"] = "CTE chain is not linear"
                return None
            current_name = cte_from.this.name

        if base_cte is None:
            rejected_rules["linear_cte_chain_flattening"] = "chain does not start from a semantic CTE"
            return None

        chain_names = list(reversed(chain_names_reversed))
        if set(chain_names) != cte_names:
            rejected_rules["linear_cte_chain_flattening"] = "WITH contains CTEs outside the linear chain"
            return None

        try:
            plan = self._plan_simple_query(base_cte.this.copy())
        except _EXPECTED_REWRITE_FAILURES as e:
            rejected_rules["linear_cte_chain_flattening"] = f"base semantic CTE cannot be planned: {e}"
            return None

        applied_rules = ["wrapper_flattening", "linear_cte_chain_flattening"]
        pushed_filters: list[str] = []
        previous_name = chain_names[0]
        for step_name in chain_names[1:]:
            step = ctes_by_name[step_name].this.copy()
            step_filters = self._apply_linear_wrapper_step(
                plan,
                step,
                previous_name,
                rejected_rules,
                applied_rules,
            )
            if step_filters is None:
                return None
            pushed_filters.extend(step_filters)
            previous_name = step_name

        root_step = parsed.copy()
        root_step.set("with_", None)
        root_filters = self._apply_linear_wrapper_step(
            plan,
            root_step,
            previous_name,
            rejected_rules,
            applied_rules,
        )
        if root_filters is None:
            return None
        pushed_filters.extend(root_filters)

        return self._finalize_wrapped_optimization(
            plan=plan,
            applied_rules=applied_rules,
            pushed_filters=pushed_filters,
            rejected_rules=rejected_rules,
            extra_candidate=CandidatePlan(
                name="linear_cte_chain_flattening",
                valid=True,
                reason="linear CTE wrapper chain composed into one semantic plan",
            ),
        )

    def _apply_linear_wrapper_step(
        self,
        plan: SemanticQueryPlan,
        select: exp.Select,
        source_name: str,
        rejected_rules: dict[str, str],
        applied_rules: list[str],
    ) -> list[str] | None:
        rule_name = "linear_cte_chain_flattening"
        if select.args.get("with_"):
            rejected_rules[rule_name] = "nested WITH is not supported in a linear CTE step"
            return None
        if self._outer_has_aggregate_boundary(select):
            rejected_rules[rule_name] = "aggregate wrapper step is not supported"
            return None
        if self._wrapper_has_blocking_features(select, rejected_rules):
            rejected_rules[rule_name] = rejected_rules.get("wrapper_flattening", "wrapper step has blocking features")
            return None
        if (plan.limit is not None or plan.offset is not None) and (
            select.args.get("where") is not None or select.args.get("order") is not None
        ):
            rejected_rules[rule_name] = "filter or order after LIMIT is not safely composable"
            return None

        input_name_to_ref = self._plan_output_name_to_ref(plan)
        source = _WrappedSemanticSource(
            inner_select=exp.select("*"),
            source_name=source_name,
            source_kind="cte_chain",
        )
        filters = self._translated_outer_filters(select, source, plan, input_name_to_ref, rejected_rules)
        if filters is None:
            rejected_rules[rule_name] = rejected_rules.get("safe_filter_pushdown", "filter step is not supported")
            return None

        projection = self._analyze_wrapper_projection(select, source, plan, input_name_to_ref, rejected_rules)
        if projection is None:
            rejected_rules[rule_name] = rejected_rules.get("wrapper_flattening", "projection step is not supported")
            return None

        plan.metrics = projection.metrics
        plan.dimensions = projection.dimensions
        plan.aliases = projection.aliases
        applied_rules.extend(projection.applied_rules)

        if filters.filters:
            plan.filters = [*plan.filters, *filters.filters]
            plan.row_filters = [*plan.row_filters, *filters.row_filters]
            plan.aggregate_filters = [*plan.aggregate_filters, *filters.aggregate_filters]
            if filters.row_filters:
                applied_rules.append("safe_filter_pushdown")
            if filters.aggregate_filters:
                applied_rules.append("safe_metric_filter_having_pushdown")

        order_by = self._translated_outer_order_by(
            select,
            source,
            projection.visible_name_to_ref,
            input_name_to_ref,
            projection.projected_refs,
            rejected_rules,
        )
        if order_by is None:
            rejected_rules[rule_name] = rejected_rules.get("safe_order_pushdown", "order step is not supported")
            return None
        if order_by:
            plan.order_by = order_by
            applied_rules.append("safe_order_pushdown")

        if not self._apply_outer_limit_offset(select, plan, rejected_rules):
            rejected_rules[rule_name] = rejected_rules.get("safe_limit_pushdown", "limit step is not supported")
            return None
        if select.args.get("limit") is not None or select.args.get("offset") is not None:
            applied_rules.append("safe_limit_pushdown")

        return filters.filters

    def _optimize_dimension_distinct_wrapper(
        self,
        parsed: exp.Select,
        source: _WrappedSemanticSource,
        plan: SemanticQueryPlan,
        output_name_to_ref: dict[str, str],
        rejected_rules: dict[str, str],
    ) -> _WrappedOptimization | None:
        rule_name = "dimension_distinct_wrapper"
        distinct = parsed.args.get("distinct")
        if not distinct:
            return None
        if distinct.args.get("on") is not None:
            rejected_rules[rule_name] = "DISTINCT ON selects one row per key and must keep its outer ordering"
            return None
        if plan.metrics:
            rejected_rules[rule_name] = "inner semantic query projects metrics"
            return None
        if parsed.args.get("joins"):
            rejected_rules[rule_name] = "outer query joins to another relation"
            return None
        if parsed.args.get("group") or parsed.args.get("having"):
            rejected_rules[rule_name] = "outer query changes aggregation"
            return None
        if parsed.args.get("qualify"):
            rejected_rules[rule_name] = "outer query uses QUALIFY"
            return None
        if any(parsed.find_all(exp.Window)):
            rejected_rules[rule_name] = "outer query contains window functions"
            return None
        if source.inner_select.args.get("limit") or source.inner_select.args.get("offset"):
            rejected_rules[rule_name] = "inner semantic query limits row membership"
            return None

        projection = self._analyze_wrapper_projection(parsed, source, plan, output_name_to_ref, rejected_rules)
        if projection is None:
            rejected_rules[rule_name] = rejected_rules.get("wrapper_flattening", "distinct projection is not supported")
            return None
        if projection.metrics:
            rejected_rules[rule_name] = "distinct metric projection is not rollup-safe"
            return None

        plan.metrics = []
        plan.dimensions = projection.dimensions
        plan.aliases = projection.aliases

        applied_rules = ["wrapper_flattening", rule_name, *projection.applied_rules]
        pushed_filters: list[str] = []

        filters = self._translated_outer_filters(parsed, source, plan, output_name_to_ref, rejected_rules)
        if filters is None:
            rejected_rules[rule_name] = rejected_rules.get("safe_filter_pushdown", "distinct filter is not supported")
            return None
        if filters.filters:
            plan.filters = [*plan.filters, *filters.filters]
            plan.row_filters = [*plan.row_filters, *filters.row_filters]
            plan.aggregate_filters = [*plan.aggregate_filters, *filters.aggregate_filters]
            pushed_filters = filters.filters
            if filters.row_filters:
                applied_rules.append("safe_filter_pushdown")
            if filters.aggregate_filters:
                rejected_rules[rule_name] = "distinct metric filters are not supported"
                return None

        order_by = self._translated_outer_order_by(
            parsed,
            source,
            projection.visible_name_to_ref,
            output_name_to_ref,
            projection.projected_refs,
            rejected_rules,
        )
        if order_by is None:
            rejected_rules[rule_name] = rejected_rules.get("safe_order_pushdown", "distinct order is not supported")
            return None
        if order_by:
            plan.order_by = order_by
            applied_rules.append("safe_order_pushdown")

        if not self._apply_outer_limit_offset(parsed, plan, rejected_rules):
            rejected_rules[rule_name] = rejected_rules.get("safe_limit_pushdown", "distinct limit is not supported")
            return None
        if parsed.args.get("limit") is not None or parsed.args.get("offset") is not None:
            applied_rules.append("safe_limit_pushdown")

        return self._finalize_wrapped_optimization(
            plan=plan,
            applied_rules=applied_rules,
            pushed_filters=pushed_filters,
            rejected_rules=rejected_rules,
            extra_candidate=CandidatePlan(
                name=rule_name,
                valid=True,
                reason="dimension-only DISTINCT wrapper has the same grain as a semantic dimension query",
            ),
        )

    def _optimize_global_row_number_topn(
        self,
        parsed: exp.Select,
        rejected_rules: dict[str, str],
    ) -> _WrappedOptimization | None:
        from_clause = parsed.args.get("from_")
        if not from_clause or not isinstance(from_clause.this, exp.Subquery):
            return None

        ranked_subquery = from_clause.this
        ranked_select = ranked_subquery.this
        if not isinstance(ranked_select, exp.Select):
            return None
        if not any(isinstance(self._projection_expression(expr), exp.Window) for expr in ranked_select.expressions):
            return None

        rule_name = "global_row_number_topn"
        if (
            parsed.args.get("joins")
            or parsed.args.get("group")
            or parsed.args.get("having")
            or parsed.args.get("qualify")
        ):
            rejected_rules[rule_name] = "outer query has blocking features"
            return None
        if parsed.args.get("distinct") or parsed.args.get("limit") or parsed.args.get("offset"):
            rejected_rules[rule_name] = "outer DISTINCT/LIMIT/OFFSET is not supported"
            return None

        topn_limit, topn_offset, row_number_alias = self._extract_row_number_topn_filter(
            parsed, ranked_subquery.alias_or_name
        )
        if topn_limit is None or row_number_alias is None:
            rejected_rules[rule_name] = "outer WHERE is not a simple row_number upper bound"
            return None

        source = self._wrapped_semantic_source(ranked_select, rejected_rules)
        if source is None:
            rejected_rules[rule_name] = "ranked source is not a direct semantic wrapper"
            return None

        try:
            plan = self._plan_simple_query(source.inner_select.copy())
        except _EXPECTED_REWRITE_FAILURES as e:
            rejected_rules[rule_name] = f"ranked semantic source cannot be planned: {e}"
            return None

        ranked_projection = self._analyze_ranked_topn_projection(
            ranked_select,
            source,
            plan,
            row_number_alias,
            rejected_rules,
        )
        if ranked_projection is None:
            return None

        plan.metrics = ranked_projection.metrics
        plan.dimensions = ranked_projection.dimensions
        plan.aliases = ranked_projection.aliases

        order_by = self._translated_row_number_order_by(
            ranked_select,
            row_number_alias,
            ranked_projection.visible_name_to_ref,
            ranked_projection.projected_refs,
            rejected_rules,
        )
        if order_by is None:
            return None
        plan.order_by = order_by
        plan.limit = topn_limit
        plan.offset = topn_offset

        outer_source = _WrappedSemanticSource(
            inner_select=ranked_select,
            source_name=ranked_subquery.alias_or_name or "",
            source_kind="row_number_topn",
        )
        # SELECT * over the ranked subquery projects the ROW_NUMBER column too;
        # flattening would silently drop that column.
        if any(expr.is_star for expr in parsed.expressions):
            rejected_rules[rule_name] = "outer SELECT * projects the ROW_NUMBER column"
            return None
        output_name_to_ref = dict(ranked_projection.visible_name_to_ref)
        outer_projection = self._analyze_wrapper_projection(
            parsed,
            outer_source,
            plan,
            output_name_to_ref,
            rejected_rules,
        )
        if outer_projection is None:
            rejected_rules[rule_name] = rejected_rules.get(
                "wrapper_flattening", "outer top-N projection is not supported"
            )
            return None

        plan.metrics = outer_projection.metrics
        plan.dimensions = outer_projection.dimensions
        plan.aliases = outer_projection.aliases

        outer_order_by = self._translated_outer_order_by(
            parsed,
            outer_source,
            outer_projection.visible_name_to_ref,
            output_name_to_ref,
            outer_projection.projected_refs,
            rejected_rules,
        )
        if outer_order_by is None:
            rejected_rules[rule_name] = rejected_rules.get("safe_order_pushdown", "outer top-N order is not supported")
            return None
        if outer_order_by and outer_order_by != order_by:
            rejected_rules[rule_name] = "outer ORDER BY differs from row_number order"
            return None

        return self._finalize_wrapped_optimization(
            plan=plan,
            applied_rules=[
                "wrapper_flattening",
                rule_name,
                "safe_order_pushdown",
                "safe_limit_pushdown",
                *ranked_projection.applied_rules,
                *outer_projection.applied_rules,
            ],
            pushed_filters=[],
            rejected_rules=rejected_rules,
            extra_candidate=CandidatePlan(
                name=rule_name,
                valid=True,
                reason="global ROW_NUMBER filter is equivalent to ORDER BY plus LIMIT",
            ),
        )

    def _extract_row_number_topn_filter(
        self,
        select: exp.Select,
        source_name: str,
    ) -> tuple[int | None, int | None, str | None]:
        where_clause = select.args.get("where")
        if not where_clause:
            return None, None, None
        predicate = where_clause.this

        if isinstance(predicate, exp.Between):
            row_number = predicate.this
            low = predicate.args.get("low")
            high = predicate.args.get("high")
            if (
                not isinstance(row_number, exp.Column)
                or not isinstance(low, exp.Literal)
                or not isinstance(high, exp.Literal)
                or not low.is_int
                or not high.is_int
            ):
                return None, None, None
            if row_number.table and row_number.table != source_name:
                return None, None, None
            start = int(low.this)
            end = int(high.this)
            if start <= 0 or end < start:
                return None, None, None
            return end - start + 1, start - 1, row_number.name

        if not isinstance(predicate, (exp.LTE, exp.LT)):
            return None, None, None

        left = predicate.this
        right = predicate.expression
        if not isinstance(left, exp.Column) or not isinstance(right, exp.Literal) or not right.is_int:
            return None, None, None
        if left.table and left.table != source_name:
            return None, None, None

        value = int(right.this)
        if isinstance(predicate, exp.LT):
            value -= 1
        if value <= 0:
            return None, None, None
        return value, None, left.name

    def _optimize_qualify_row_number_topn(
        self,
        parsed: exp.Select,
        rejected_rules: dict[str, str],
    ) -> _WrappedOptimization | None:
        qualify_clause = parsed.args.get("qualify")
        if not qualify_clause:
            return None

        rule_name = "qualify_row_number_topn"
        if parsed.args.get("joins") or parsed.args.get("group") or parsed.args.get("having"):
            rejected_rules[rule_name] = "outer query has blocking features"
            return None
        if parsed.args.get("distinct") or parsed.args.get("limit") or parsed.args.get("offset"):
            rejected_rules[rule_name] = "outer DISTINCT/LIMIT/OFFSET is not supported"
            return None
        if parsed.args.get("where"):
            rejected_rules[rule_name] = "outer WHERE with QUALIFY top-N is not supported"
            return None

        topn_limit, row_number_window = self._extract_qualify_row_number_bound(qualify_clause.this)
        if topn_limit is None or row_number_window is None:
            rejected_rules[rule_name] = "QUALIFY is not a simple row_number upper bound"
            return None

        source = self._wrapped_semantic_source(parsed, rejected_rules)
        if source is None:
            rejected_rules[rule_name] = "QUALIFY source is not a direct semantic wrapper"
            return None

        try:
            plan = self._plan_simple_query(source.inner_select.copy())
        except _EXPECTED_REWRITE_FAILURES as e:
            rejected_rules[rule_name] = f"QUALIFY semantic source cannot be planned: {e}"
            return None

        output_name_to_ref = self._plan_output_name_to_ref(plan)
        projection = self._analyze_wrapper_projection(parsed, source, plan, output_name_to_ref, rejected_rules)
        if projection is None:
            rejected_rules[rule_name] = rejected_rules.get(
                "wrapper_flattening", "QUALIFY top-N projection is not supported"
            )
            return None

        plan.metrics = projection.metrics
        plan.dimensions = projection.dimensions
        plan.aliases = projection.aliases

        order_by = self._translated_window_order_by(
            row_number_window,
            projection.visible_name_to_ref,
            projection.projected_refs,
            rejected_rules,
            rule_name=rule_name,
        )
        if order_by is None:
            return None
        outer_order_by = self._translated_outer_order_by(
            parsed,
            source,
            projection.visible_name_to_ref,
            output_name_to_ref,
            projection.projected_refs,
            rejected_rules,
        )
        if outer_order_by is None:
            rejected_rules[rule_name] = rejected_rules.get(
                "safe_order_pushdown", "outer QUALIFY order is not supported"
            )
            return None
        if outer_order_by and outer_order_by != order_by:
            rejected_rules[rule_name] = "outer ORDER BY differs from QUALIFY row_number order"
            return None
        plan.order_by = order_by
        plan.limit = topn_limit

        return self._finalize_wrapped_optimization(
            plan=plan,
            applied_rules=[
                "wrapper_flattening",
                rule_name,
                "safe_order_pushdown",
                "safe_limit_pushdown",
                *projection.applied_rules,
            ],
            pushed_filters=[],
            rejected_rules=rejected_rules,
            extra_candidate=CandidatePlan(
                name=rule_name,
                valid=True,
                reason="global QUALIFY ROW_NUMBER filter is equivalent to ORDER BY plus LIMIT",
            ),
        )

    def _extract_qualify_row_number_bound(self, predicate: exp.Expression) -> tuple[int | None, exp.Window | None]:
        if not isinstance(predicate, (exp.LTE, exp.LT)):
            return None, None

        left = predicate.this
        right = predicate.expression
        if not isinstance(left, exp.Window) or not isinstance(right, exp.Literal) or not right.is_int:
            return None, None
        if not isinstance(left.this, exp.RowNumber):
            return None, None
        if left.args.get("partition_by"):
            return None, None
        if not left.args.get("order"):
            return None, None

        value = int(right.this)
        if isinstance(predicate, exp.LT):
            value -= 1
        if value <= 0:
            return None, None
        return value, left

    def _analyze_ranked_topn_projection(
        self,
        select: exp.Select,
        source: _WrappedSemanticSource,
        plan: SemanticQueryPlan,
        row_number_alias: str,
        rejected_rules: dict[str, str],
    ) -> _ProjectionAnalysis | None:
        rule_name = "global_row_number_topn"
        if (
            select.args.get("where")
            or select.args.get("group")
            or select.args.get("having")
            or select.args.get("qualify")
        ):
            rejected_rules[rule_name] = "ranked query has blocking clauses"
            return None
        if select.args.get("distinct") or select.args.get("limit") or select.args.get("offset"):
            rejected_rules[rule_name] = "ranked query DISTINCT/LIMIT/OFFSET is not supported"
            return None
        if select.args.get("joins"):
            rejected_rules[rule_name] = "ranked query joins another relation"
            return None

        row_number_count = 0
        non_window_projections: list[exp.Expression] = []
        for projection in select.expressions:
            alias = projection.alias if isinstance(projection, exp.Alias) else None
            expression = self._projection_expression(projection)
            if isinstance(expression, exp.Window):
                if alias != row_number_alias:
                    rejected_rules[rule_name] = "row_number alias does not match outer filter"
                    return None
                if not isinstance(expression.this, exp.RowNumber):
                    rejected_rules[rule_name] = "only ROW_NUMBER is supported"
                    return None
                if expression.args.get("partition_by"):
                    rejected_rules[rule_name] = "partitioned ROW_NUMBER is not global"
                    return None
                if not expression.args.get("order"):
                    rejected_rules[rule_name] = "ROW_NUMBER has no ORDER BY"
                    return None
                row_number_count += 1
                continue
            if any(expression.find_all(exp.Window)):
                rejected_rules[rule_name] = "ranked query contains another window expression"
                return None
            non_window_projections.append(projection.copy())

        if row_number_count != 1:
            rejected_rules[rule_name] = "ranked query must project exactly one ROW_NUMBER"
            return None

        projection_select = exp.select(*non_window_projections)
        output_name_to_ref = self._plan_output_name_to_ref(plan)
        return self._analyze_wrapper_projection(
            projection_select,
            source,
            plan,
            output_name_to_ref,
            rejected_rules,
        )

    def _translated_row_number_order_by(
        self,
        ranked_select: exp.Select,
        row_number_alias: str,
        visible_name_to_ref: dict[str, str],
        projected_refs: set[str],
        rejected_rules: dict[str, str],
    ) -> list[str] | None:
        rule_name = "global_row_number_topn"
        row_number_window = None
        for projection in ranked_select.expressions:
            if projection.alias != row_number_alias:
                continue
            expression = self._projection_expression(projection)
            if isinstance(expression, exp.Window):
                row_number_window = expression
                break
        if row_number_window is None:
            rejected_rules[rule_name] = "ROW_NUMBER projection not found"
            return None

        return self._translated_window_order_by(
            row_number_window,
            visible_name_to_ref,
            projected_refs,
            rejected_rules,
            rule_name=rule_name,
        )

    def _translated_window_order_by(
        self,
        row_number_window: exp.Window,
        visible_name_to_ref: dict[str, str],
        projected_refs: set[str],
        rejected_rules: dict[str, str],
        rule_name: str,
    ) -> list[str] | None:
        order_clause = row_number_window.args.get("order")
        if not order_clause:
            rejected_rules[rule_name] = "ROW_NUMBER has no ORDER BY"
            return None

        order_by: list[str] = []
        for order_expr in order_clause.expressions:
            if isinstance(order_expr, exp.Ordered) and order_expr.args.get("nulls_first"):
                rejected_rules[rule_name] = "ROW_NUMBER ORDER BY uses explicit NULLS ordering"
                return None
            expression = order_expr.this if isinstance(order_expr, exp.Ordered) else order_expr
            if not isinstance(expression, exp.Column):
                rejected_rules[rule_name] = "ROW_NUMBER ORDER BY computes a new expression"
                return None
            ref = visible_name_to_ref.get(expression.name)
            if ref is None or ref not in projected_refs:
                rejected_rules[rule_name] = "ROW_NUMBER ORDER BY references a non-projected field"
                return None
            order_name = next(
                (name for name, visible_ref in visible_name_to_ref.items() if visible_ref == ref),
                expression.name,
            )
            if isinstance(order_expr, exp.Ordered):
                order_name = self._semantic_order_field(order_name, order_expr)
            order_by.append(order_name)

        return order_by

    def _wrapped_semantic_source(
        self, select: exp.Select, rejected_rules: dict[str, str]
    ) -> _WrappedSemanticSource | None:
        from_clause = select.args.get("from_")
        if not from_clause:
            rejected_rules["wrapped_semantic_optimizer"] = "outer query has no FROM clause"
            return None

        with_clause = select.args.get("with_")
        table_expr = from_clause.this

        if isinstance(table_expr, exp.Subquery):
            if with_clause:
                rejected_rules["cte_wrapper"] = "outer WITH plus subquery wrapper is not flattened"
                return None
            inner_select = table_expr.this
            if not isinstance(inner_select, exp.Select):
                rejected_rules["wrapped_semantic_optimizer"] = "subquery is not a SELECT"
                return None
            if inner_select.args.get("with_"):
                rejected_rules["wrapped_semantic_optimizer"] = "subquery has nested WITH clause"
                return None
            if not self._references_semantic_model(inner_select):
                rejected_rules["wrapped_semantic_optimizer"] = "subquery does not directly reference a semantic model"
                return None
            return _WrappedSemanticSource(
                inner_select=inner_select,
                source_name=table_expr.alias_or_name or "",
                source_kind="subquery",
            )

        if isinstance(table_expr, exp.Table) and with_clause:
            if table_expr.db or table_expr.catalog:
                rejected_rules["cte_wrapper"] = "qualified physical table cannot match a CTE"
                return None
            ctes = list(with_clause.expressions)
            if len(ctes) != 1:
                rejected_rules["cte_wrapper"] = "only single-CTE semantic wrappers can be flattened"
                return None
            cte = ctes[0]
            if table_expr.name != cte.alias:
                rejected_rules["cte_wrapper"] = "outer query does not read directly from the semantic CTE"
                return None
            inner_select = cte.this
            if not isinstance(inner_select, exp.Select):
                rejected_rules["cte_wrapper"] = "semantic CTE is not a SELECT"
                return None
            if inner_select.args.get("with_"):
                rejected_rules["cte_wrapper"] = "semantic CTE has nested WITH clause"
                return None
            if not self._references_semantic_model(inner_select):
                rejected_rules["cte_wrapper"] = "CTE does not directly reference a semantic model"
                return None
            return _WrappedSemanticSource(
                inner_select=inner_select,
                source_name=table_expr.alias_or_name,
                source_kind="cte",
            )

        rejected_rules["wrapped_semantic_optimizer"] = "outer query is not a single semantic subquery or CTE wrapper"
        return None

    def _outer_has_aggregate_boundary(self, select: exp.Select) -> bool:
        if select.args.get("group") or select.args.get("having"):
            return True
        return any(
            self._is_supported_outer_rollup_aggregate(self._projection_expression(expr)) for expr in select.expressions
        )

    def _analyze_same_grain_aggregate_wrapper(
        self,
        select: exp.Select,
        source: _WrappedSemanticSource,
        plan: SemanticQueryPlan,
        output_name_to_ref: dict[str, str],
        rejected_rules: dict[str, str],
    ) -> _ProjectionAnalysis | None:
        rule_name = "same_grain_metric_wrapper"
        group_clause = select.args.get("group")
        if not group_clause:
            rejected_rules[rule_name] = "outer_query_has_no_group_by"
            return None
        if select.args.get("joins"):
            rejected_rules[rule_name] = "outer_query_joins_relation"
            return None
        if select.args.get("distinct"):
            rejected_rules[rule_name] = "outer_query_uses_distinct"
            return None
        if select.args.get("having"):
            rejected_rules[rule_name] = "outer_query_uses_having"
            return None
        if select.args.get("qualify"):
            rejected_rules[rule_name] = "outer_query_uses_qualify"
            return None
        if any(select.find_all(exp.Window)):
            rejected_rules[rule_name] = "outer_query_uses_window"
            return None
        if expression_has_aggregate(select):
            rejected_rules[rule_name] = "outer_query_contains_aggregate"
            return None

        selected_refs: list[str] = []
        aliases = dict(plan.aliases)
        visible_name_to_ref: dict[str, str] = {}
        projected_refs: set[str] = set()

        for projection in select.expressions:
            alias = projection.alias if isinstance(projection, exp.Alias) else None
            expression = self._projection_expression(projection)
            if not isinstance(expression, exp.Column):
                rejected_rules[rule_name] = "outer_projection_computes_expression"
                return None
            if expression.table and expression.table != source.source_name:
                rejected_rules[rule_name] = "outer_projection_references_another_relation"
                return None
            ref = output_name_to_ref.get(expression.name)
            if ref is None:
                rejected_rules[rule_name] = f"outer_projection_unknown_field_{expression.name}"
                return None
            if ref in projected_refs:
                rejected_rules[rule_name] = "outer_projection_selects_duplicate_field"
                return None

            selected_refs.append(ref)
            projected_refs.add(ref)
            output_name = alias or expression.name
            visible_name_to_ref[output_name] = ref
            if alias:
                aliases[ref] = alias

        group_refs: set[str] = set()
        for group_expr in group_clause.expressions:
            if not isinstance(group_expr, exp.Column):
                rejected_rules[rule_name] = "outer_group_expression_not_supported"
                return None
            if group_expr.table and group_expr.table != source.source_name:
                rejected_rules[rule_name] = "outer_group_references_another_relation"
                return None
            ref = output_name_to_ref.get(group_expr.name)
            if ref is None:
                rejected_rules[rule_name] = f"outer_group_unknown_field_{group_expr.name}"
                return None
            group_refs.add(ref)

        inner_refs = set(plan.dimensions) | set(plan.metrics)
        if group_refs != inner_refs or projected_refs != inner_refs:
            rejected_rules[rule_name] = "outer_group_does_not_match_inner_grain"
            return None

        return _ProjectionAnalysis(
            metrics=[metric for metric in plan.metrics if metric in projected_refs],
            dimensions=[dimension for dimension in plan.dimensions if dimension in projected_refs],
            aliases={ref: alias for ref, alias in aliases.items() if ref in projected_refs},
            visible_name_to_ref=visible_name_to_ref,
            projected_refs=projected_refs,
            applied_rules=[rule_name],
        )

    def _analyze_wrapper_aggregate_boundary(
        self,
        select: exp.Select,
        source: _WrappedSemanticSource,
        plan: SemanticQueryPlan,
        output_name_to_ref: dict[str, str],
        rejected_rules: dict[str, str],
    ) -> _AggregateBoundaryAnalysis | None:
        rule_name = "aggregate_boundary_rollup"

        if select.args.get("joins"):
            rejected_rules[rule_name] = "outer_query_joins_relation"
            return None
        if select.args.get("distinct"):
            rejected_rules[rule_name] = "outer_query_uses_distinct"
            return None
        if select.args.get("qualify"):
            rejected_rules[rule_name] = "outer_query_uses_qualify"
            return None
        if select.args.get("having"):
            rejected_rules[rule_name] = "aggregate_boundary_having_not_supported"
            return None
        if any(select.find_all(exp.Window)):
            rejected_rules[rule_name] = "outer_query_uses_window"
            return None
        if source.inner_select.args.get("limit") or source.inner_select.args.get("offset"):
            rejected_rules[rule_name] = "inner_query_limits_row_membership"
            return None
        if source.inner_select.args.get("distinct"):
            rejected_rules[rule_name] = "inner_query_uses_distinct"
            return None
        if source.inner_select.args.get("having"):
            rejected_rules[rule_name] = "inner_query_has_metric_having"
            return None

        group_refs = self._resolve_outer_group_refs(select, source, output_name_to_ref, plan, rejected_rules)
        if group_refs is None:
            return None

        grain_coarsens = group_refs != set(plan.dimensions)
        if plan.aggregate_filters and grain_coarsens:
            rejected_rules[rule_name] = "inner_metric_filter_cannot_rollup_across_grain"
            return None

        selected_dimensions: list[str] = []
        selected_metrics: list[str] = []
        timestamp_dimensions: list[str] = []
        aliases: dict[str, str] = {}
        visible_name_to_ref: dict[str, str] = {}
        projected_refs: set[str] = set()
        applied_rules = [rule_name]

        for projection in select.expressions:
            alias = projection.alias if isinstance(projection, exp.Alias) else None
            expression = self._projection_expression(projection)
            # The database names an unaliased expression after its SQL text, in
            # dialect-specific ways. Keep the written query so its names hold.
            if alias is None and not isinstance(expression, exp.Column):
                rejected_rules[rule_name] = "outer_projection_expression_unaliased"
                return None

            time_rollup_ref = self._resolve_outer_time_rollup_dimension(
                expression,
                source,
                output_name_to_ref,
                plan,
                rejected_rules,
                rule_name,
            )
            if time_rollup_ref is None and isinstance(expression, exp.TimestampTrunc) and rule_name in rejected_rules:
                return None
            if time_rollup_ref is not None:
                if time_rollup_ref not in group_refs:
                    rejected_rules[rule_name] = "outer_projection_dimension_not_grouped"
                    return None
                if time_rollup_ref in selected_dimensions:
                    rejected_rules[rule_name] = "outer_projection_selects_duplicate_dimension"
                    return None
                output_name = alias or time_rollup_ref.split(".", 1)[1]
                selected_dimensions.append(time_rollup_ref)
                projected_refs.add(time_rollup_ref)
                visible_name_to_ref[output_name] = time_rollup_ref
                if alias:
                    aliases[time_rollup_ref] = alias
                if self._timestamp_trunc_unit(expression) in DATE_GRANULARITIES:
                    timestamp_dimensions.append(time_rollup_ref)
                applied_rules.append("time_grain_rollup")
                continue

            if isinstance(expression, exp.Column):
                if expression.table and expression.table != source.source_name:
                    rejected_rules[rule_name] = "outer_projection_references_another_relation"
                    return None
                ref = output_name_to_ref.get(expression.name)
                if ref not in group_refs:
                    rejected_rules[rule_name] = "outer_projection_dimension_not_grouped"
                    return None
                if ref in selected_dimensions:
                    rejected_rules[rule_name] = "outer_projection_selects_duplicate_dimension"
                    return None
                output_name = alias or expression.name
                selected_dimensions.append(ref)
                projected_refs.add(ref)
                visible_name_to_ref[output_name] = ref
                if alias:
                    aliases[ref] = alias
                continue

            metric_analysis = self._analyze_outer_rollup_aggregate(
                expression,
                alias,
                source,
                plan,
                output_name_to_ref,
                group_refs,
                rejected_rules,
            )
            if metric_analysis is None:
                return None

            metric_ref, output_name, metric_rule = metric_analysis
            if metric_ref in selected_metrics:
                rejected_rules[rule_name] = "outer_projection_selects_duplicate_metric"
                return None
            selected_metrics.append(metric_ref)
            projected_refs.add(metric_ref)
            aliases[metric_ref] = output_name
            visible_name_to_ref[output_name] = metric_ref
            applied_rules.append(metric_rule)

        if not selected_metrics:
            rejected_rules[rule_name] = "outer_projection_has_no_rollup_metrics"
            return None

        if set(selected_dimensions) != group_refs:
            rejected_rules[rule_name] = "outer_group_dimension_not_projected"
            return None

        filters = self._translated_outer_filters(select, source, plan, output_name_to_ref, rejected_rules)
        if filters is None:
            rejected_rules[rule_name] = rejected_rules.pop(
                "safe_filter_pushdown",
                "aggregate_boundary_filter_not_supported",
            )
            return None
        if filters.aggregate_filters and grain_coarsens:
            rejected_rules[rule_name] = "outer_metric_filter_cannot_rollup_across_grain"
            return None
        if filters.row_filters:
            applied_rules.append("aggregate_boundary_dimension_filter_pushdown")
        if filters.aggregate_filters:
            applied_rules.append("safe_metric_filter_having_pushdown")

        return _AggregateBoundaryAnalysis(
            metrics=selected_metrics,
            dimensions=selected_dimensions,
            aliases=aliases,
            visible_name_to_ref=visible_name_to_ref,
            projected_refs=projected_refs,
            row_filters=filters.row_filters,
            aggregate_filters=filters.aggregate_filters,
            applied_rules=self._dedupe(applied_rules),
            timestamp_dimensions=timestamp_dimensions,
        )

    def _projection_expression(self, projection: exp.Expression) -> exp.Expression:
        return projection.this if isinstance(projection, exp.Alias) else projection

    def _resolve_outer_group_refs(
        self,
        select: exp.Select,
        source: _WrappedSemanticSource,
        output_name_to_ref: dict[str, str],
        plan: SemanticQueryPlan,
        rejected_rules: dict[str, str],
    ) -> set[str] | None:
        rule_name = "aggregate_boundary_rollup"
        group_clause = select.args.get("group")
        if not group_clause:
            return set()

        dimension_refs = set(plan.dimensions)
        group_refs: set[str] = set()
        for group_expr in group_clause.expressions:
            resolved_group_expr = self._resolve_group_expression_position(select, group_expr)
            if resolved_group_expr is None:
                rejected_rules[rule_name] = "outer_group_position_not_supported"
                return None
            time_rollup_ref = self._resolve_outer_time_rollup_dimension(
                resolved_group_expr,
                source,
                output_name_to_ref,
                plan,
                rejected_rules,
                rule_name,
            )
            if (
                time_rollup_ref is None
                and isinstance(resolved_group_expr, exp.TimestampTrunc)
                and rule_name in rejected_rules
            ):
                return None
            if time_rollup_ref is not None:
                group_refs.add(time_rollup_ref)
                continue
            if not isinstance(resolved_group_expr, exp.Column):
                rejected_rules[rule_name] = "outer_group_expression_not_supported"
                return None
            if resolved_group_expr.table and resolved_group_expr.table != source.source_name:
                rejected_rules[rule_name] = "outer_group_references_another_relation"
                return None
            ref = output_name_to_ref.get(resolved_group_expr.name)
            if ref not in dimension_refs:
                rejected_rules[rule_name] = "outer_group_field_not_inner_dimension"
                return None
            group_refs.add(ref)

        return group_refs

    def _resolve_outer_time_rollup_dimension(
        self,
        expression: exp.Expression,
        source: _WrappedSemanticSource,
        output_name_to_ref: dict[str, str],
        plan: SemanticQueryPlan,
        rejected_rules: dict[str, str],
        rule_name: str,
    ) -> str | None:
        if not isinstance(expression, exp.TimestampTrunc):
            return None

        column = expression.this
        if not isinstance(column, exp.Column):
            rejected_rules[rule_name] = "time_rollup_input_not_dimension"
            return None
        if column.table and column.table != source.source_name:
            rejected_rules[rule_name] = "time_rollup_references_another_relation"
            return None

        inner_ref = output_name_to_ref.get(column.name)
        if inner_ref not in set(plan.dimensions):
            rejected_rules[rule_name] = "time_rollup_input_not_inner_dimension"
            return None
        if "__" not in inner_ref:
            rejected_rules[rule_name] = "time_rollup_input_has_no_grain"
            return None

        base_ref, inner_grain = inner_ref.rsplit("__", 1)
        target_grain = self._timestamp_trunc_unit(expression)
        if target_grain is None:
            rejected_rules[rule_name] = "time_rollup_grain_not_supported"
            return None
        if not self._is_time_grain_rollup_safe(inner_grain, target_grain):
            rejected_rules[rule_name] = "time_grain_rollup_not_safe"
            return None
        return f"{base_ref}__{target_grain}"

    def _timestamp_trunc_unit(self, expression: exp.TimestampTrunc) -> str | None:
        unit = expression.args.get("unit")
        if unit is None:
            return None
        value = getattr(unit, "this", None)
        if value is None:
            value = unit.sql(dialect=self.dialect)
        return str(value).strip("'\"").lower()

    def _is_time_grain_rollup_safe(self, inner_grain: str, target_grain: str) -> bool:
        order = ["second", "minute", "hour", "day", "week", "month", "quarter", "year"]
        if inner_grain not in order or target_grain not in order:
            return False
        if inner_grain == target_grain:
            return True
        if inner_grain == "week":
            return False
        return order.index(inner_grain) < order.index(target_grain)

    def _resolve_group_expression_position(
        self,
        select: exp.Select,
        group_expr: exp.Expression,
    ) -> exp.Expression | None:
        if not isinstance(group_expr, exp.Literal) or not group_expr.is_int:
            return group_expr
        index = int(group_expr.this) - 1
        if index < 0 or index >= len(select.expressions):
            return None
        return self._projection_expression(select.expressions[index])

    def _analyze_outer_rollup_aggregate(
        self,
        expression: exp.Expression,
        alias: str | None,
        source: _WrappedSemanticSource,
        plan: SemanticQueryPlan,
        output_name_to_ref: dict[str, str],
        group_refs: set[str],
        rejected_rules: dict[str, str],
    ) -> tuple[str, str, str] | None:
        rule_name = "aggregate_boundary_rollup"
        outer_agg = self._outer_rollup_aggregate_name(expression)
        if outer_agg is None:
            rejected_rules[rule_name] = "outer_projection_computes_expression"
            return None

        if any(expression.find_all(exp.Distinct)):
            rejected_rules[rule_name] = "outer_aggregate_distinct_not_supported"
            return None
        if any(expression.find_all(exp.Order)):
            rejected_rules[rule_name] = "outer_aggregate_order_not_supported"
            return None

        argument = expression.this
        if not isinstance(argument, exp.Column):
            rejected_rules[rule_name] = "outer_aggregate_input_not_metric"
            return None
        if argument.table and argument.table != source.source_name:
            rejected_rules[rule_name] = "outer_aggregate_references_another_relation"
            return None

        metric_ref = output_name_to_ref.get(argument.name)
        if metric_ref not in set(plan.metrics):
            rejected_rules[rule_name] = "outer_aggregate_input_not_metric"
            return None

        metric, _model_context = self._resolve_metric(metric_ref)
        if not metric:
            rejected_rules[rule_name] = "outer_metric_not_found"
            return None

        dropped_dimensions = set(plan.dimensions) - group_refs
        if metric.non_additive_dimension and self._dimension_is_dropped(
            metric.non_additive_dimension,
            dropped_dimensions,
        ):
            rejected_rules[rule_name] = "non_additive_dimension_dropped"
            return None

        metric_agg = metric.agg
        if outer_agg == "sum" and metric_agg == "sum":
            if metric.fill_nulls_with is not None and metric.fill_nulls_with != 0:
                rejected_rules[rule_name] = "sum_rollup_with_nonzero_fill_nulls_not_supported"
                return None
            metric_rule = "additive_metric_rollup"
        elif outer_agg == "sum" and metric_agg == "count":
            if metric.fill_nulls_with is not None and metric.fill_nulls_with != 0:
                rejected_rules[rule_name] = "count_rollup_with_nonzero_fill_nulls_not_supported"
                return None
            if not group_refs:
                rejected_rules[rule_name] = "ungrouped_count_rollup_not_supported"
                return None
            metric_rule = "count_metric_rollup"
        elif outer_agg == "min" and metric_agg == "min":
            if metric.fill_nulls_with is not None:
                rejected_rules[rule_name] = "min_max_rollup_with_fill_nulls_not_supported"
                return None
            metric_rule = "min_metric_rollup"
        elif outer_agg == "max" and metric_agg == "max":
            if metric.fill_nulls_with is not None:
                rejected_rules[rule_name] = "min_max_rollup_with_fill_nulls_not_supported"
                return None
            metric_rule = "max_metric_rollup"
        else:
            rejected_rules[rule_name] = "outer_aggregate_not_rollup_safe"
            return None

        return metric_ref, alias or argument.name, metric_rule

    def _is_supported_outer_rollup_aggregate(self, expression: exp.Expression) -> bool:
        return self._outer_rollup_aggregate_name(expression) is not None

    def _outer_rollup_aggregate_name(self, expression: exp.Expression) -> str | None:
        if isinstance(expression, exp.Sum):
            return "sum"
        if isinstance(expression, exp.Min):
            return "min"
        if isinstance(expression, exp.Max):
            return "max"
        return None

    def _dimension_is_dropped(self, dimension_name: str, dropped_dimensions: set[str]) -> bool:
        for dropped in dropped_dimensions:
            local = dropped.split(".", 1)[1] if "." in dropped else dropped
            base = local.rsplit("__", 1)[0] if "__" in local else local
            if local == dimension_name or base == dimension_name:
                return True
        return False

    def _wrapper_has_blocking_features(self, select: exp.Select, rejected_rules: dict[str, str]) -> bool:
        if select.args.get("joins"):
            rejected_rules["wrapper_flattening"] = "outer query joins to another relation"
            return True

        if select.args.get("distinct"):
            rejected_rules["wrapper_flattening"] = "outer query uses DISTINCT"
            return True

        if select.args.get("group") or select.args.get("having"):
            rejected_rules["wrapper_flattening"] = "outer query changes aggregation"
            return True

        if select.args.get("qualify"):
            rejected_rules["wrapper_flattening"] = "outer query uses QUALIFY"
            return True

        if expression_has_aggregate(select):
            rejected_rules["wrapper_flattening"] = "outer query contains aggregate expressions"
            return True

        if any(select.find_all(exp.Window)):
            rejected_rules["wrapper_flattening"] = "outer query contains window functions"
            return True

        return False

    def _plan_output_name_to_ref(self, plan: SemanticQueryPlan) -> dict[str, str]:
        refs = [*plan.dimensions, *plan.metrics]
        field_names: dict[str, list[str]] = {}
        for ref in refs:
            if "." in ref:
                model_name, field_name = ref.split(".", 1)
                field_names.setdefault(field_name, []).append(model_name)
            else:
                field_names.setdefault(ref, []).append("")

        output_name_to_ref: dict[str, str] = {}
        for ref in refs:
            if ref in plan.aliases:
                output_name = plan.aliases[ref]
            elif "." in ref:
                model_name, field_name = ref.split(".", 1)
                output_name = f"{model_name}_{field_name}" if len(field_names.get(field_name, [])) > 1 else field_name
            else:
                output_name = ref
            output_name_to_ref[output_name] = ref
        return output_name_to_ref

    def _analyze_wrapper_projection(
        self,
        select: exp.Select,
        source: _WrappedSemanticSource,
        plan: SemanticQueryPlan,
        output_name_to_ref: dict[str, str],
        rejected_rules: dict[str, str],
    ) -> _ProjectionAnalysis | None:
        if not select.expressions:
            rejected_rules["wrapper_flattening"] = "outer query has no projections"
            return None

        if (
            len(select.expressions) == 1
            and isinstance(select.expressions[0], exp.Star)
            and not any(select.expressions[0].args.values())
        ):
            visible_name_to_ref = dict(output_name_to_ref)
            return _ProjectionAnalysis(
                metrics=list(plan.metrics),
                dimensions=list(plan.dimensions),
                aliases=dict(plan.aliases),
                visible_name_to_ref=visible_name_to_ref,
                projected_refs=set(visible_name_to_ref.values()),
                applied_rules=["trivial_wrapper_flattening"],
            )

        selected_refs: list[str] = []
        aliases = dict(plan.aliases)
        visible_name_to_ref: dict[str, str] = {}
        applied_rules = ["wrapper_projection_flattening"]

        for projection in select.expressions:
            alias = projection.alias if isinstance(projection, exp.Alias) else None
            expression = projection.this if isinstance(projection, exp.Alias) else projection
            if not isinstance(expression, exp.Column):
                rejected_rules["wrapper_flattening"] = "outer projection computes a new expression"
                return None
            if expression.table and expression.table != source.source_name:
                rejected_rules["wrapper_flattening"] = "outer projection references another relation"
                return None
            column_name = expression.name
            ref = output_name_to_ref.get(column_name)
            if ref is None:
                rejected_rules["wrapper_flattening"] = (
                    f"outer projection '{column_name}' is not an inner semantic field"
                )
                return None
            if ref in selected_refs:
                rejected_rules["wrapper_flattening"] = "outer projection selects the same semantic field more than once"
                return None

            selected_refs.append(ref)
            output_name = alias or column_name
            if alias:
                aliases[ref] = alias
            visible_name_to_ref[output_name] = ref

        selected = set(selected_refs)
        selected_dimensions = [ref for ref in selected_refs if ref in plan.dimensions]
        if set(selected_dimensions) != set(plan.dimensions):
            rejected_rules["wrapper_flattening"] = (
                "outer projection drops dimensions and would change semantic grouping"
            )
            return None

        return _ProjectionAnalysis(
            metrics=[ref for ref in selected_refs if ref in plan.metrics],
            dimensions=selected_dimensions,
            aliases={ref: alias for ref, alias in aliases.items() if ref in selected},
            visible_name_to_ref=visible_name_to_ref,
            projected_refs=selected,
            applied_rules=applied_rules,
        )

    def _translated_outer_filters(
        self,
        select: exp.Select,
        source: _WrappedSemanticSource,
        plan: SemanticQueryPlan,
        output_name_to_ref: dict[str, str],
        rejected_rules: dict[str, str],
    ) -> _FilterTranslation | None:
        where_clause = select.args.get("where")
        if not where_clause:
            return _FilterTranslation(row_filters=[], aggregate_filters=[])

        if plan.limit is not None or plan.offset is not None or source.inner_select.args.get("distinct"):
            rejected_rules["safe_filter_pushdown"] = "inner semantic query limits row membership"
            return None

        selected_refs = set(plan.dimensions) | set(plan.metrics)
        row_filters: list[str] = []
        aggregate_filters: list[str] = []
        try:
            for filter_part in self._top_level_and_parts(where_clause.this):
                stage = self._wrapper_filter_stage(
                    filter_part,
                    output_name_to_ref,
                    source.source_name,
                    selected_refs,
                    rule_name="safe_filter_pushdown",
                )
                translated = self._translate_wrapper_expression(
                    filter_part,
                    output_name_to_ref,
                    source.source_name,
                    allowed_refs=selected_refs,
                    rule_name="safe_filter_pushdown",
                )
                if stage == "aggregate":
                    aggregate_filters.extend(self._filters_from_expression(translated))
                else:
                    row_filters.extend(self._filters_from_expression(translated))
        except ValueError as e:
            rejected_rules["safe_filter_pushdown"] = str(e)
            return None

        return _FilterTranslation(row_filters=row_filters, aggregate_filters=aggregate_filters)

    def _top_level_and_parts(self, expression: exp.Expression) -> list[exp.Expression]:
        if isinstance(expression, exp.And):
            return [*self._top_level_and_parts(expression.left), *self._top_level_and_parts(expression.right)]
        return [expression]

    def _wrapper_filter_stage(
        self,
        expression: exp.Expression,
        name_to_ref: dict[str, str],
        source_name: str,
        allowed_refs: set[str],
        rule_name: str,
    ) -> str:
        refs = set()
        for column in expression.find_all(exp.Column):
            if column.table and column.table != source_name:
                raise ValueError(f"{rule_name} references another relation")
            ref = name_to_ref.get(column.name)
            if ref is None:
                raise ValueError(f"{rule_name} references unknown field '{column.name}'")
            if ref not in allowed_refs:
                raise ValueError(f"{rule_name} cannot move unprojected or computed field '{column.name}'")
            if self._metric_needs_window_function(ref):
                raise ValueError(f"{rule_name} cannot move window metric filter '{column.name}'")
            refs.add(ref)

        metric_refs = {ref for ref in refs if self._is_metric_ref(ref)}
        dimension_refs = refs - metric_refs
        if metric_refs and dimension_refs:
            if any(expression.find_all(exp.Or)):
                raise ValueError(f"{rule_name} cannot split mixed metric/dimension OR predicate")
            raise ValueError(f"{rule_name} cannot split mixed metric/dimension predicate")
        return "aggregate" if metric_refs else "row"

    def _translated_outer_order_by(
        self,
        select: exp.Select,
        source: _WrappedSemanticSource,
        visible_name_to_ref: dict[str, str],
        output_name_to_ref: dict[str, str],
        projected_refs: set[str],
        rejected_rules: dict[str, str],
    ) -> list[str] | None:
        order_clause = select.args.get("order")
        if not order_clause:
            return []

        if (
            self._extract_limit(source.inner_select) is not None
            or self._extract_offset(source.inner_select) is not None
        ):
            rejected_rules["safe_order_pushdown"] = "inner semantic query already has LIMIT or OFFSET"
            return None

        order_by: list[str] = []
        for order_expr in order_clause.expressions:
            if isinstance(order_expr, exp.Ordered) and order_expr.args.get("nulls_first"):
                rejected_rules["safe_order_pushdown"] = "outer ORDER BY uses explicit NULLS ordering"
                return None

            expression = order_expr.this if isinstance(order_expr, exp.Ordered) else order_expr
            if not isinstance(expression, exp.Column):
                rejected_rules["safe_order_pushdown"] = "outer ORDER BY computes a new expression"
                return None
            if expression.table and expression.table != source.source_name:
                rejected_rules["safe_order_pushdown"] = "outer ORDER BY references another relation"
                return None

            column_name = expression.name
            ref = visible_name_to_ref.get(column_name) or output_name_to_ref.get(column_name)
            if ref is None:
                rejected_rules["safe_order_pushdown"] = f"outer ORDER BY '{column_name}' is not a semantic field"
                return None
            if ref not in projected_refs:
                rejected_rules["safe_order_pushdown"] = "outer ORDER BY references a non-projected field"
                return None

            order_name = next(
                (name for name, visible_ref in visible_name_to_ref.items() if visible_ref == ref), column_name
            )
            if isinstance(order_expr, exp.Ordered):
                order_name = self._semantic_order_field(order_name, order_expr)
            order_by.append(order_name)

        return order_by

    def _apply_outer_limit_offset(
        self,
        select: exp.Select,
        plan: SemanticQueryPlan,
        rejected_rules: dict[str, str],
    ) -> bool:
        outer_limit = self._extract_limit(select)
        outer_offset = self._extract_offset(select)

        if outer_limit is not None and plan.limit is not None:
            rejected_rules["safe_limit_pushdown"] = "inner semantic query already has LIMIT"
            return False
        if outer_offset is not None and plan.offset is not None:
            rejected_rules["safe_limit_pushdown"] = "inner semantic query already has OFFSET"
            return False

        if plan.limit is not None and outer_offset is not None:
            plan.limit = max(0, plan.limit - outer_offset)
            plan.offset = outer_offset
            return True

        if outer_limit is not None:
            plan.limit = outer_limit
        if outer_offset is not None:
            plan.offset = outer_offset
        return True

    def _translate_wrapper_expression(
        self,
        expression: exp.Expression,
        name_to_ref: dict[str, str],
        source_name: str,
        allowed_refs: set[str],
        rule_name: str,
    ) -> exp.Expression:
        if any(expression.find_all(exp.Select)):
            raise ValueError("outer expression contains a subquery")
        if any(expression.find_all(exp.Window)):
            raise ValueError("outer expression contains a window function")
        if expression_has_aggregate(expression):
            raise ValueError("outer expression contains an aggregate")

        def replace_column(node):
            if not isinstance(node, exp.Column):
                return node
            if node.table and node.table != source_name:
                raise ValueError(f"{rule_name} references another relation")
            ref = name_to_ref.get(node.name)
            if ref is None:
                raise ValueError(f"{rule_name} references unknown field '{node.name}'")
            if ref not in allowed_refs:
                raise ValueError(f"{rule_name} cannot move metric or computed field '{node.name}'")
            return self._column_expression_for_ref(ref)

        return expression.copy().transform(replace_column)

    def _column_expression_for_ref(self, ref: str) -> exp.Expression:
        if "." not in ref:
            return exp.column(ref)
        table, name = ref.split(".", 1)
        return exp.column(name, table=table)

    def _filters_from_expression(self, expression: exp.Expression) -> list[str]:
        if isinstance(expression, (exp.And, exp.Or)):
            return self._extract_compound_filters(expression)
        return [expression.sql(dialect=self.dialect)]

    def _collect_semantic_scopes(self, select: exp.Select) -> tuple[list[SemanticQueryPlan], list[str]]:
        scopes: list[SemanticQueryPlan] = []
        warnings: list[str] = []
        had_inferred_table = hasattr(self, "inferred_table")
        previous_inferred_table = getattr(self, "inferred_table", None)

        try:
            for nested_select in select.find_all(exp.Select):
                if not self._references_semantic_model(nested_select):
                    continue
                try:
                    scopes.append(self._plan_simple_query(nested_select.copy()))
                except _EXPECTED_REWRITE_FAILURES as e:
                    warnings.append(f"Could not plan semantic scope {nested_select.sql(dialect=self.dialect)}: {e}")
        finally:
            if had_inferred_table:
                self.inferred_table = previous_inferred_table
            elif hasattr(self, "inferred_table"):
                del self.inferred_table

        return scopes, warnings

    def _candidate_plans_for_scopes(self, scopes: list[SemanticQueryPlan], chosen_plan: str) -> list[CandidatePlan]:
        if not scopes:
            return [
                CandidatePlan(
                    name="semantic_plus_postprocess",
                    valid=False,
                    reason="no semantic scopes found",
                )
            ]

        candidates_by_name: dict[str, CandidatePlan] = {}
        for scope in scopes:
            for candidate in scope.candidate_plans:
                existing = candidates_by_name.get(candidate.name)
                if existing is None or (candidate.valid and not existing.valid):
                    candidates_by_name[candidate.name] = candidate

        candidates_by_name["semantic_plus_postprocess"] = CandidatePlan(
            name="semantic_plus_postprocess",
            valid=chosen_plan == "semantic_plus_postprocess",
            reason=(
                "outer SQL performs post-processing around semantic scopes"
                if chosen_plan == "semantic_plus_postprocess"
                else "root semantic query can be planned directly"
            ),
        )
        candidates_by_name.setdefault(
            "passthrough_plain_sql",
            CandidatePlan(
                name="passthrough_plain_sql",
                valid=False,
                reason="query contains semantic scopes",
            ),
        )

        return list(candidates_by_name.values())

    def _explanation_from_plan(
        self,
        sql: str,
        plan: SemanticQueryPlan,
        rewritten_sql: str | None,
    ) -> RewriteExplanation:
        return RewriteExplanation(
            input_sql=sql,
            rewritten_sql=rewritten_sql,
            chosen_plan=plan.candidate_kind,
            source_kind=plan.source_kind,
            metrics=plan.metrics,
            dimensions=plan.dimensions,
            filters=plan.filters,
            row_filters=plan.row_filters,
            aggregate_filters=plan.aggregate_filters,
            order_by=plan.order_by,
            limit=plan.limit,
            offset=plan.offset,
            aliases=plan.aliases,
            candidate_plans=plan.candidate_plans,
            semantic_scopes=[plan],
            preaggregation=plan.eligibility.get("single_model_preaggregation", {}),
            fanout=plan.eligibility.get("fanout_preaggregation", {}),
            applied_rules=plan.applied_rules,
            rejected_rules=plan.rejected_rules,
        )

    def _plan_simple_query(self, parsed: exp.Select, include_candidate_details: bool = True) -> SemanticQueryPlan:
        """Build a behavior-preserving semantic query plan for a simple SELECT."""
        explicit_join_filters = []
        if parsed.args.get("joins"):
            explicit_join_filters = self._validate_explicit_semantic_joins(parsed)

        self.inferred_table = self._extract_from_table(parsed)
        self.table_aliases = self._source_aliases(parsed)

        for clause in self._current_select_clause_expressions(parsed):
            self._validate_subquery_correlations(clause, self.table_aliases)

        if self._needs_expression_postprocess(parsed):
            raise ValueError("Semantic expression queries cannot be represented as a simple rewrite plan")

        metrics, dimensions, aliases = self._extract_metrics_and_dimensions(parsed)
        self._validate_root_group_by(parsed, dimensions, aliases)
        filters = [*self._extract_filters(parsed), *explicit_join_filters]
        having_clause = parsed.args.get("having")
        if having_clause:
            normalized_having = self._normalize_source_aliases(having_clause.this.copy())
            qualified_having = self._qualify_root_filter_expression(normalized_having)
            filters.extend(self._filters_from_expression(qualified_having))
        row_filters, aggregate_filters = self._stage_semantic_filters(filters)
        order_by = self._extract_order_by(parsed)
        limit = self._extract_limit(parsed)
        offset = self._extract_offset(parsed)

        if not metrics and not dimensions:
            raise ValueError("Query must select at least one metric or dimension")

        plan = SemanticQueryPlan(
            source_sql=parsed.sql(dialect=self.dialect),
            source_kind=self._source_kind_for_table(self.inferred_table),
            metrics=metrics,
            dimensions=dimensions,
            filters=filters,
            row_filters=row_filters,
            aggregate_filters=aggregate_filters,
            order_by=order_by,
            limit=limit,
            offset=offset,
            aliases=aliases,
        )
        plan.eligibility = (
            self._plan_eligibility(plan)
            if include_candidate_details or self.use_preaggregations
            else self._lightweight_plan_eligibility(plan)
        )
        plan.candidate_kind = self._chosen_candidate_kind(plan)
        plan.candidate_plans = self._candidate_plans_for_plan(plan) if include_candidate_details else []
        if plan.candidate_kind == "single_model_preaggregation":
            plan.applied_rules.append("preaggregation_route_selection")
        if plan.candidate_kind == "join_key_preaggregation":
            plan.applied_rules.append("join_key_preaggregation_route_selection")
        if plan.candidate_kind == "fanout_preaggregation":
            plan.applied_rules.append("fanout_strategy_selection")
        return plan

    def _validate_root_group_by(
        self,
        parsed: exp.Select,
        dimensions: list[str],
        aliases: dict[str, str],
    ) -> None:
        group_clause = parsed.args.get("group")
        if not group_clause:
            return

        dimension_refs = set(dimensions)
        name_to_ref: dict[str, str] = {}
        ambiguous_names: set[str] = set()
        for ref in dimensions:
            if "." in ref:
                _model_name, field_name = ref.split(".", 1)
                if field_name in name_to_ref and name_to_ref[field_name] != ref:
                    ambiguous_names.add(field_name)
                else:
                    name_to_ref[field_name] = ref
            name_to_ref[ref] = ref
            alias = aliases.get(ref)
            if alias:
                name_to_ref[alias] = ref

        grouped_refs = set()
        for expression in group_clause.expressions:
            if not isinstance(expression, exp.Column):
                raise ValueError("GROUP BY is only supported when it repeats selected semantic dimensions exactly.")

            if expression.table:
                resolved_table = getattr(self, "table_aliases", {}).get(expression.table, expression.table)
                ref = f"{resolved_table}.{expression.name}"
            elif expression.name in ambiguous_names:
                raise ValueError(f"GROUP BY field '{expression.name}' is ambiguous; use a qualified semantic field.")
            else:
                ref = name_to_ref.get(expression.name)

            if ref not in dimension_refs:
                raise ValueError("GROUP BY is only supported when it repeats selected semantic dimensions exactly.")
            grouped_refs.add(ref)

        if grouped_refs != dimension_refs:
            raise ValueError("GROUP BY must include exactly the selected semantic dimensions.")

    def _source_kind_for_table(self, table_name: str | None) -> str:
        if table_name == "metrics":
            return "metrics"
        if table_name in self.graph.models:
            return "model"
        if table_name:
            return "table"
        return "unknown"

    def _plan_eligibility(self, plan: SemanticQueryPlan) -> dict[str, dict[str, object]]:
        window_metrics = [metric for metric in plan.metrics if self._metric_needs_window_function(metric)]
        fanout_needed = self.generator._needs_preaggregation_for_fanout(plan.metrics, plan.dimensions)
        window_details: dict[str, object] = {
            "eligible": bool(window_metrics),
            "metrics": window_metrics,
            "reason": "window_metric_required" if window_metrics else "no_window_metrics",
        }
        if window_metrics:
            window_details["inner_preaggregation"] = self._window_inner_preaggregation_eligibility(
                plan,
                window_metrics,
            )
        return {
            "window_metric": window_details,
            "fanout_preaggregation": {
                "eligible": fanout_needed,
                "reason": "fanout_protection_required" if fanout_needed else "fanout_protection_not_needed",
            },
            "join_key_preaggregation": self._join_key_preaggregation_eligibility(plan),
            "single_model_preaggregation": self._single_model_preaggregation_eligibility(plan),
        }

    def _lightweight_plan_eligibility(self, plan: SemanticQueryPlan) -> dict[str, dict[str, object]]:
        return {
            "window_metric": {
                "eligible": False,
                "metrics": [],
                "reason": "not_evaluated_for_rewrite",
            },
            "fanout_preaggregation": {
                "eligible": False,
                "reason": "not_evaluated_for_rewrite",
            },
            "join_key_preaggregation": {
                "eligible": False,
                "reason": "preaggregations_disabled",
                "enabled": False,
                "requires_enablement": True,
            },
            "single_model_preaggregation": {
                "eligible": False,
                "reason": "preaggregations_disabled",
                "enabled": False,
                "requires_enablement": True,
            },
        }

    def _join_key_preaggregation_eligibility(self, plan: SemanticQueryPlan) -> dict[str, object]:
        details = self.generator.explain_join_key_preaggregation(
            metrics=plan.metrics,
            dimensions=plan.dimensions,
            filters=plan.filters,
            aliases=plan.aliases,
        )
        details["enabled"] = self.use_preaggregations
        details["requires_enablement"] = True
        return details

    def _window_inner_preaggregation_eligibility(
        self,
        plan: SemanticQueryPlan,
        window_metrics: list[str],
    ) -> dict[str, object]:
        if not self.use_preaggregations:
            return {
                "eligible": False,
                "reason": "preaggregations_not_enabled",
            }

        base_metrics = self._window_inner_base_metrics(window_metrics)
        if not base_metrics:
            return {
                "eligible": False,
                "reason": "no_preaggregatable_window_base_metrics",
            }

        inner_plan = SemanticQueryPlan(
            source_sql=plan.source_sql,
            source_kind=plan.source_kind,
            metrics=base_metrics,
            dimensions=plan.dimensions,
            filters=plan.filters,
            order_by=None,
            aliases={},
        )
        details = self._single_model_preaggregation_eligibility(inner_plan)
        details["metrics"] = base_metrics
        return details

    def _window_inner_base_metrics(self, window_metrics: list[str]) -> list[str]:
        base_metrics: list[str] = []

        def add(metric_ref: str | None, model_context: str | None = None) -> None:
            if not metric_ref:
                return
            if "." not in metric_ref and model_context:
                metric_ref = f"{model_context}.{metric_ref}"
            if metric_ref not in base_metrics:
                base_metrics.append(metric_ref)

        for metric_ref in window_metrics:
            metric, model_context = self._resolve_metric(metric_ref)
            if not metric:
                continue

            if metric.type == "cumulative":
                add(metric.sql or metric.base_metric, model_context)
            elif metric.type == "time_comparison":
                add(metric.base_metric, model_context)
            elif metric.type == "ratio" and metric.offset_window:
                add(metric.numerator, model_context)
                add(metric.denominator, model_context)

        return base_metrics

    def _resolve_metric(self, metric_ref: str):
        if "." in metric_ref:
            model_name, metric_name = metric_ref.split(".", 1)
            try:
                model = self.graph.get_model(model_name)
                model_metric = model.get_metric(metric_name) if model else None
                if model_metric:
                    return model_metric, model_name
            except KeyError:
                pass
            try:
                return self.graph.get_metric(metric_ref), None
            except KeyError:
                return None, model_name

        try:
            return self.graph.get_metric(metric_ref), None
        except KeyError:
            pass

        matches = []
        for model_name, model in self.graph.models.items():
            metric = model.get_metric(metric_ref)
            if metric:
                matches.append((metric, model_name))
        if len(matches) == 1:
            return matches[0]

        return None, None

    def _is_metric_ref(self, ref: str) -> bool:
        metric, _model_context = self._resolve_metric(ref)
        return metric is not None

    def _candidate_plans_for_plan(self, plan: SemanticQueryPlan) -> list[CandidatePlan]:
        window_details = plan.eligibility["window_metric"]
        fanout_details = plan.eligibility["fanout_preaggregation"]
        preagg_details = plan.eligibility["single_model_preaggregation"]
        join_key_details = plan.eligibility["join_key_preaggregation"]

        return [
            CandidatePlan(
                name="direct_semantic",
                valid=True,
                reason="simple SELECT references semantic model fields",
            ),
            CandidatePlan(
                name="semantic_plus_postprocess",
                valid=False,
                reason="no outer SQL post-processing required",
            ),
            CandidatePlan(
                name="single_model_preaggregation",
                valid=bool(preagg_details["eligible"]),
                reason=str(preagg_details["reason"]),
                details=preagg_details,
            ),
            CandidatePlan(
                name="join_key_preaggregation",
                valid=bool(join_key_details["eligible"]),
                reason=str(join_key_details["reason"]),
                details=join_key_details,
            ),
            CandidatePlan(
                name="fanout_preaggregation",
                valid=bool(fanout_details["eligible"]),
                reason=str(fanout_details["reason"]),
                details=fanout_details,
            ),
            CandidatePlan(
                name="window_metric",
                valid=bool(window_details["eligible"]),
                reason=str(window_details["reason"]),
                details=window_details,
            ),
            CandidatePlan(
                name="passthrough_plain_sql",
                valid=False,
                reason="query references semantic model fields",
            ),
        ]

    def _chosen_candidate_kind(self, plan: SemanticQueryPlan) -> str:
        if plan.eligibility["window_metric"]["eligible"]:
            return "window_metric"
        if plan.eligibility["fanout_preaggregation"]["eligible"]:
            return "fanout_preaggregation"
        if self.use_preaggregations and plan.eligibility["join_key_preaggregation"]["eligible"]:
            return "join_key_preaggregation"
        if self.use_preaggregations and plan.eligibility["single_model_preaggregation"]["eligible"]:
            return "single_model_preaggregation"
        return "direct_semantic"

    def _single_model_preaggregation_eligibility(self, plan: SemanticQueryPlan) -> dict[str, object]:
        try:
            model_names = self.generator._find_required_models(plan.metrics, plan.dimensions, plan.filters)
        except _EXPECTED_REWRITE_FAILURES as e:
            return {
                "eligible": False,
                "reason": "model_resolution_failed",
                "error": str(e),
            }

        if len(model_names) != 1:
            return {
                "eligible": False,
                "reason": "not_single_model_query",
                "models": model_names,
            }

        model_name = model_names[0]
        model = self.graph.get_model(model_name)
        if not model.pre_aggregations:
            return {
                "eligible": False,
                "reason": "model_has_no_preaggregations",
                "model": model_name,
            }

        try:
            parsed_dims = self.generator._parse_dimension_refs(plan.dimensions)
            metric_names = [metric.split(".", 1)[1] if "." in metric else metric for metric in plan.metrics]
            dim_names = []
            time_granularity = None
            for dim_ref, gran in parsed_dims:
                dim_name = dim_ref.split(".", 1)[1] if "." in dim_ref else dim_ref
                dim_names.append(dim_name)
                if gran:
                    time_granularity = gran
            row_filters = plan.row_filters or [
                f for f in plan.filters if not self._semantic_filter_references_metric(f)
            ]
            filter_exprs = [f.replace(f"{model_name}.", "").replace(f"{model_name}_cte.", "") for f in row_filters]

            from sqlctx.core.preagg_matcher import PreAggregationMatcher

            matcher = PreAggregationMatcher(model)
            preagg_candidates = matcher.explain_matching(
                metrics=metric_names,
                dimensions=dim_names,
                time_granularity=time_granularity,
                filters=filter_exprs,
            )
            preagg_sql = self.generator._try_use_preaggregation(
                model_name=model_name,
                metrics=plan.metrics,
                parsed_dims=parsed_dims,
                filters=plan.filters,
                order_by=plan.order_by,
                limit=plan.limit,
                offset=plan.offset,
                aliases=plan.aliases,
            )
        except _EXPECTED_REWRITE_FAILURES as e:
            return {
                "eligible": False,
                "reason": "preaggregation_check_failed",
                "model": model_name,
                "error": str(e),
            }

        candidate_details = [
            {
                "name": candidate.name,
                "matched": candidate.matched,
                "selected": candidate.selected,
                "score": candidate.score,
                "checks": [
                    {
                        "name": check.name,
                        "passed": check.passed,
                        "detail": check.detail,
                    }
                    for check in candidate.checks
                ],
            }
            for candidate in preagg_candidates
        ]
        reason = "matching_preaggregation" if preagg_sql else self._preaggregation_rejection_reason(candidate_details)

        return {
            "eligible": preagg_sql is not None,
            "reason": reason,
            "model": model_name,
            "enabled": self.use_preaggregations,
            "requires_enablement": True,
            "row_filters": list(plan.row_filters or []),
            "aggregate_filters": list(plan.aggregate_filters or []),
            "candidates": candidate_details,
        }

    def _preaggregation_rejection_reason(self, candidates: list[dict[str, object]]) -> str:
        failed_checks = []
        for candidate in candidates:
            for check in candidate.get("checks", []):
                if not check["passed"]:
                    if "count_distinct_not_rollup_safe" in str(check.get("detail", "")):
                        return "count_distinct_not_rollup_safe"
                    failed_checks.append(check["name"])

        if "filters" in failed_checks:
            return "filter_not_compatible"
        if "granularity" in failed_checks:
            return "time_grain_mismatch"
        if "dimensions" in failed_checks:
            return "dimension_not_in_rollup"
        if "measures" in failed_checks:
            return "metric_not_in_rollup"
        return "no_matching_preaggregation"

    def _metric_needs_window_function(self, metric_ref: str) -> bool:
        metric = None
        if "." in metric_ref:
            model_name, metric_name = metric_ref.split(".", 1)
            try:
                model = self.graph.get_model(model_name)
                metric = model.get_metric(metric_name) if model else None
            except KeyError:
                pass
            if not metric:
                try:
                    metric = self.graph.get_metric(metric_ref)
                except KeyError:
                    pass
        else:
            try:
                metric = self.graph.get_metric(metric_ref)
            except KeyError:
                pass
            if not metric:
                for model in self.graph.models.values():
                    found = model.get_metric(metric_ref)
                    if found:
                        metric = found
                        break

        if not metric:
            return False

        if metric.type in ("cumulative", "time_comparison", "conversion", "retention", "cohort"):
            return True
        return metric.type == "ratio" and bool(metric.offset_window)

    def _query_ctes_in_scope(self, query: exp.Select | None) -> frozenset[str]:
        """Identify CTE relations actually visible to this parsed SQL scope."""
        from sqlglot.optimizer.scope import traverse_scope

        if query is None:
            return frozenset()
        root = query
        while root.parent is not None:
            root = root.parent
        for scope in traverse_scope(root):
            if scope.expression is query:
                # Normalize identifiers using the same rules as the generator.
                # SQLGlot's scope lookup itself preserves the source spelling.
                return frozenset(
                    sqlglot.Dialect.get_or_raise(self.dialect)
                    .normalize_identifier(source.expression.parent.args["alias"].this.copy())
                    .name
                    for source in scope.cte_sources.values()
                    if isinstance(source.expression.parent, exp.CTE)
                )
        return frozenset()

    def _generate_from_plan(self, plan: SemanticQueryPlan, query: exp.Select | None = None) -> str:
        temporal_projection = any(
            self.graph.resolve_metric_reference(ref)[1].type == "time_comparison" for ref in plan.metrics
        )
        references = [*plan.metrics, *plan.dimensions]
        repeated_projection = len(references) != len(set(references))
        restore_projection = query is not None
        order_by = plan.order_by
        if restore_projection and (temporal_projection or repeated_projection) and order_by:
            alias_references = {}
            for expression in query.expressions:
                if isinstance(expression, exp.Alias) and isinstance(expression.this, exp.Column):
                    source = self._normalize_source_aliases(expression.this)
                    alias_references[expression.alias] = source.sql(dialect=self.dialect)
            from sqlctx.sql.order_by import split_order_field

            order_by = []
            for item in plan.order_by:
                field, suffix = split_order_field(item, list(alias_references))
                mapped = alias_references.get(field, field)
                order_by.append(f"{mapped} {suffix}".strip() if suffix else mapped)
        generated_sql = self.generator.generate(
            metrics=plan.metrics,
            dimensions=plan.dimensions,
            filters=plan.filters,
            order_by=order_by,
            limit=plan.limit,
            offset=plan.offset,
            use_preaggregations=self.use_preaggregations,
            aliases=plan.aliases,
            user_attributes=getattr(self, "_rewrite_user_attributes", None),
            _query_ctes=self._query_ctes_in_scope(query),
            # The SELECT list is the whole projection; a model's default time
            # dimension must not become a grouping key the result never shows.
            _explicit_projection=True,
        )
        if query is not None and self._has_expression_pagination(query):
            generated_sql = self._restore_pagination(generated_sql, query)
        generated_sql = self._preserve_outer_trunc_types(generated_sql, plan)
        # Structured queries emit dimensions first and some temporal generators
        # expose extra base measures. SQL SELECT owns its output order and fields,
        # including separate aliases for repeated semantic references.
        if restore_projection:
            projection_query = query
            # Flattened SELECT * wrappers inherit their source's column order.
            # SQLGlot scopes resolve both named CTEs and derived tables without
            # confusing physical source columns with semantic projections.
            from sqlglot.optimizer.scope import Scope, build_scope

            scope = build_scope(query)
            while (
                scope is not None
                and len(projection_query.expressions) == 1
                and isinstance(projection_query.expressions[0], exp.Star)
                and len(scope.selected_sources) == 1
            ):
                _, source_scope = next(iter(scope.selected_sources.values()))
                if not isinstance(source_scope, Scope) or not isinstance(source_scope.expression, exp.Select):
                    break
                scope = source_scope
                projection_query = scope.expression
            requested = [expression.alias_or_name for expression in projection_query.expressions]
            if all(requested) and not any(
                isinstance(expression, exp.Star) for expression in projection_query.expressions
            ):
                generated = parse_fragment(generated_sql, self.dialect)
                if isinstance(generated, exp.Select):
                    if requested == [expression.alias_or_name for expression in generated.expressions]:
                        return generated_sql
                    outputs = {expression.alias_or_name: expression for expression in generated.expressions}
                    projections = []
                    restored_names = {}
                    for expression, name in zip(projection_query.expressions, requested):
                        source = expression.this if isinstance(expression, exp.Alias) else expression
                        if not isinstance(source, exp.Column):
                            break
                        output = outputs.get(name)
                        if output is None:
                            reference = self._normalize_source_aliases(source).sql(dialect=self.dialect)
                            output = outputs.get(plan.aliases.get(reference))
                        if output is None:
                            output = outputs.get(source.name)
                        if output is None:
                            break
                        restored_names[output.alias_or_name] = name
                        output = output.this if isinstance(output, exp.Alias) else output
                        projections.append(output.copy().as_(name))
                    if len(projections) == len(requested):
                        # GROUP BY positions refer to the generated projection,
                        # not the user's reordered SELECT. Bind them before
                        # replacing the output list.
                        if group := generated.args.get("group"):
                            for position in list(group.expressions):
                                if isinstance(position, exp.Literal) and position.is_int:
                                    index = int(position.this) - 1
                                    if 0 <= index < len(generated.expressions):
                                        field = generated.expressions[index]
                                        field = field.this if isinstance(field, exp.Alias) else field
                                        position.replace(field.copy())
                        generated.set("expressions", projections)
                        if order := generated.args.get("order"):
                            for column in order.find_all(exp.Column):
                                if not column.table and column.name in restored_names:
                                    column.set("this", exp.to_identifier(restored_names[column.name]))
                        rewritten = generated.sql(dialect=self.dialect)
                        # Replacing the final projection can discard the SQL
                        # parser's attached routing/instrumentation comments.
                        # Missing-rollup fallback depends on this metadata.
                        for line in generated_sql.splitlines():
                            if line.startswith("-- sqlctx:") or line == "-- used_preagg=true":
                                if line not in rewritten:
                                    rewritten += "\n" + line
                        return rewritten
        return generated_sql

    def _preserve_outer_trunc_types(self, generated_sql: str, plan: SemanticQueryPlan) -> str:
        """Keep the SQL result type of an outer DATE_TRUNC folded into a semantic grain.

        DATE_TRUNC returns a timestamp in these dialects, while semantic day and coarser
        buckets are dates. The optimized query must return what the written SQL returns.
        """
        if self.dialect not in {"duckdb", "postgres", "redshift"}:
            return generated_sql
        names = {plan.aliases[ref] for ref in plan.timestamp_dimensions}
        if not names:
            return generated_sql
        generated = parse_fragment(generated_sql, self.dialect)
        if not isinstance(generated, exp.Select):
            return generated_sql
        projections = []
        for expression in generated.expressions:
            if expression.alias_or_name in names:
                source = expression.this if isinstance(expression, exp.Alias) else expression
                expression = exp.cast(source.copy(), "TIMESTAMP").as_(expression.alias_or_name)
            projections.append(expression)
        generated.set("expressions", projections)
        rewritten = generated.sql(dialect=self.dialect)
        # Keep routing metadata comments, as the projection restore below does.
        for line in generated_sql.splitlines():
            if line.startswith("-- sqlctx:") or line == "-- used_preagg=true":
                if line not in rewritten:
                    rewritten += "\n" + line
        return rewritten

    def _dedupe(self, values: list[str]) -> list[str]:
        deduped = []
        seen = set()
        for value in values:
            if value in seen:
                continue
            deduped.append(value)
            seen.add(value)
        return deduped

    def _looks_like_yardstick_query(self, sql: str) -> bool:
        """Return True if query appears to use Yardstick query syntax."""
        if not _YARDSTICK_SYNTAX_HINT_RE.search(sql):
            return False

        try:
            tokens = sqlglot.tokenize(sql, read=self.dialect)
        except SqlglotError:
            return False

        if not tokens:
            return False

        if tokens[0].text.upper() == "SEMANTIC":
            return True

        if self._contains_yardstick_curly_measure_reference(sql, tokens):
            return True

        if tokens[0].token_type in {TokenType.SELECT, TokenType.WITH} and _INLINE_MEASURE_RE.search(sql):
            for alias, keyword, name in zip(tokens, tokens[1:], tokens[2:]):
                if (
                    alias.token_type == TokenType.ALIAS
                    and keyword.token_type == TokenType.VAR
                    and keyword.text.upper() == "MEASURE"
                    and self._is_yardstick_identifier_token(name)
                ):
                    return True

        for i in range(len(tokens) - 1):
            if tokens[i].text.upper() == "AGGREGATE" and tokens[i + 1].token_type == TokenType.L_PAREN:
                return True
            # Support Yardstick `measure AT (...)` syntax without AGGREGATE wrapper.
            if (self._is_yardstick_identifier_token(tokens[i]) or tokens[i].token_type == TokenType.R_PAREN) and tokens[
                i + 1
            ].text.upper() == "AT":
                if i + 2 < len(tokens) and tokens[i + 2].token_type == TokenType.L_PAREN:
                    return True

        return False

    def _has_measure_table_function(self, sql: str) -> bool:
        if not MEASURE_TABLE_FUNCTION_HINT.search(sql):
            return False
        tokens = sqlglot.tokenize(sql, read=self.dialect)
        return any(
            token.text.lower() in MEASURE_TABLE_FUNCTIONS and tokens[index + 1].token_type == TokenType.L_PAREN
            for index, token in enumerate(tokens[:-1])
            if token.token_type != TokenType.STRING
        )

    def _expand_yardstick_table_functions(self, sql: str, *, user_attributes: dict | None = None) -> str:
        """Expand a literal-query measure table function without executing SQL."""
        if not self._has_measure_table_function(sql):
            return sql
        statements = sqlglot.parse(sql, read=self.dialect)
        if len(statements) != 1 or not isinstance(statements[0], (exp.Select, exp.SetOperation)):
            raise ValueError("yardstick() requires a single SELECT query")
        parsed = statements[0]
        expanded = False
        for table in list(parsed.find_all(exp.Table)):
            function = table.this
            if not isinstance(function, exp.Anonymous) or function.name.lower() not in MEASURE_TABLE_FUNCTIONS:
                continue
            # This separate Yardstick generator cannot prove row/access scoping.
            # Keep the same fail-closed boundary as the SQL transport, including
            # callers that use QueryRewriter directly rather than SemanticLayer.
            if self.enforce_visibility or any(
                model.security is not None or model.invariant_filters for model in self.graph.models.values()
            ):
                raise ValueError("yardstick() is not supported while semantic security controls are active")
            args = function.expressions
            # An empty warnings argument has the same semantics as the
            # one-argument overload, including its read-only requirement.
            if (
                len(args) == 2
                and not function.name.lower().endswith("_scoped")
                and args[1].is_string
                and args[1].this == ""
            ):
                args = args[:1]
            if len(args) != 1 or not (
                isinstance(args[0], exp.RawString) or (isinstance(args[0], exp.Literal) and args[0].is_string)
            ):
                raise ValueError("yardstick() requires one literal SQL query")
            from sqlctx.sql.yardstick_lineage import extract_inline_declarations, wrap_pivot_cells

            inner_sql = args[0].this
            check_sql, _ = extract_inline_declarations(inner_sql, self.dialect)
            transformed, call_map = self._replace_yardstick_aggregate_calls(check_sql)
            if call_map:
                transformed = wrap_pivot_cells(transformed, [call.placeholder for call in call_map], self.dialect)
            inner_statements = [
                stmt
                for stmt in sqlglot.parse(transformed, read=self.dialect)
                if stmt is not None and not isinstance(stmt, exp.Semicolon)
            ]
            if (
                len(inner_statements) != 1
                or not isinstance(inner_statements[0], (exp.Select, exp.SetOperation, exp.Pivot))
                or any(
                    isinstance(node, (exp.DML, exp.DDL, exp.Into, exp.Command)) for node in inner_statements[0].walk()
                )
            ):
                raise ValueError("yardstick() requires a single read-only SELECT query")
            rewritten = parse_fragment(self._rewrite_python(inner_sql, user_attributes=user_attributes), self.dialect)
            table.replace(exp.Subquery(this=rewritten, alias=table.args.get("alias")))
            expanded = True
        return parsed.sql(dialect=self.dialect) if expanded else sql

    def would_use_yardstick_rewrite(self, sql: str) -> bool:
        """Return whether SQL would take an explicit or implicit Yardstick rewrite path."""
        if self._rust_module is not None:
            from sqlctx.sql.native_rewrite import uses_yardstick

            return uses_yardstick(self, sql)
        if self._looks_like_yardstick_query(sql):
            return True
        if not self._graph_has_yardstick_models():
            return False
        try:
            parsed = mark_cte_references(sqlglot.parse_one(sql, dialect=self.dialect))
        except SqlglotError:
            return False
        return isinstance(parsed, exp.Select) and self._contains_implicit_yardstick_measure_query(parsed)

    def _graph_has_yardstick_models(self) -> bool:
        return any(
            isinstance(model.metadata, dict) and "yardstick" in model.metadata for model in self.graph.models.values()
        )

    def _is_yardstick_identifier_token(self, token) -> bool:
        return token.token_type in {TokenType.VAR, TokenType.IDENTIFIER, TokenType.SCHEMA}

    def _is_yardstick_curly_measure_inner(self, inner_tokens: list) -> bool:
        if not inner_tokens:
            return False

        expect_identifier = True
        for token in inner_tokens:
            if expect_identifier:
                if not self._is_yardstick_identifier_token(token):
                    return False
            else:
                if token.token_type != TokenType.DOT:
                    return False
            expect_identifier = not expect_identifier
        return not expect_identifier

    def _contains_yardstick_curly_measure_reference(self, sql: str, tokens: list) -> bool:
        i = 0
        while i < len(tokens):
            if tokens[i].token_type != TokenType.L_BRACE:
                i += 1
                continue

            depth = 1
            j = i + 1
            while j < len(tokens):
                if tokens[j].token_type == TokenType.L_BRACE:
                    depth += 1
                elif tokens[j].token_type == TokenType.R_BRACE:
                    depth -= 1
                    if depth == 0:
                        break
                j += 1

            if depth != 0:
                raise ValueError("Invalid Yardstick measure reference: unclosed '{...}'")

            inner_tokens = tokens[i + 1 : j]
            if self._is_yardstick_curly_measure_inner(inner_tokens):
                return True
            i = j + 1

        return False

    def _expand_yardstick_curly_measure_references(self, sql: str) -> str:
        """Expand Yardstick `{measure}` shorthand into plain measure references."""
        tokens = sqlglot.tokenize(sql, read=self.dialect)
        rewritten_parts: list[str] = []
        cursor = 0
        i = 0

        while i < len(tokens):
            if tokens[i].token_type != TokenType.L_BRACE:
                i += 1
                continue

            depth = 1
            j = i + 1
            while j < len(tokens):
                if tokens[j].token_type == TokenType.L_BRACE:
                    depth += 1
                elif tokens[j].token_type == TokenType.R_BRACE:
                    depth -= 1
                    if depth == 0:
                        break
                j += 1

            if depth != 0:
                raise ValueError("Invalid Yardstick measure reference: unclosed '{...}'")

            inner_tokens = tokens[i + 1 : j]
            if self._is_yardstick_curly_measure_inner(inner_tokens):
                rewritten_parts.append(sql[cursor : tokens[i].start])
                inner_start = inner_tokens[0].start
                inner_end = inner_tokens[-1].end + 1
                rewritten_parts.append(sql[inner_start:inner_end].strip())
                cursor = tokens[j].end + 1

            i = j + 1

        rewritten_parts.append(sql[cursor:])
        return "".join(rewritten_parts)

    def _contains_implicit_yardstick_measure_query(self, parsed: exp.Select) -> bool:
        """Return True when query references plain measure columns in Yardstick contexts."""
        for select_scope in parsed.find_all(exp.Select):
            source_models = self._extract_source_models_from_select(select_scope)
            if not source_models:
                continue
            if not any(self._is_yardstick_model(model_name) for model_name in source_models.values()):
                continue

            single_model_scope = len(source_models) == 1 and self._has_single_source_relation(select_scope)
            default_alias = next(iter(source_models)) if single_model_scope else None
            placeholder_names: set[str] = set()

            candidate_expressions: list[exp.Expression] = list(select_scope.expressions)
            having_clause = select_scope.args.get("having")
            if having_clause:
                candidate_expressions.append(having_clause.this)
            order_clause = select_scope.args.get("order")
            if order_clause:
                candidate_expressions.extend(order_expr.this for order_expr in order_clause.expressions)

            for candidate_expr in candidate_expressions:
                if candidate_expr.is_star:
                    continue
                for column in candidate_expr.find_all(exp.Column):
                    if self._resolve_implicit_yardstick_measure_reference(
                        column,
                        source_models=source_models,
                        default_alias=default_alias,
                        single_model_scope=single_model_scope,
                        placeholder_names=placeholder_names,
                    ):
                        return True

        return False

    def _is_yardstick_model(self, model_name: str) -> bool:
        model = self.graph.get_model(model_name)
        metadata = model.metadata or {}
        return isinstance(metadata, dict) and "yardstick" in metadata

    def _rewrite_yardstick_query(self, sql: str, strict: bool = True, allow_plain_measures: bool = False) -> str:
        """Rewrite Yardstick-style SQL (`SEMANTIC`, `AGGREGATE`, `AT`) to plain SQL."""
        original_sql = sql
        tokens = sqlglot.tokenize(sql, read=self.dialect)
        has_semantic_prefix = bool(tokens and tokens[0].text.upper() == "SEMANTIC")
        sql = self._expand_yardstick_curly_measure_references(sql)
        declarations: dict[str, str] = {}
        if self.dialect == "duckdb" and _INLINE_MEASURE_RE.search(sql):
            from sqlctx.sql.yardstick_lineage import extract_inline_declarations

            sql, declarations = extract_inline_declarations(sql, self.dialect)
            allow_plain_measures = allow_plain_measures or bool(declarations)
        transformed_sql, calls = self._replace_yardstick_aggregate_calls(sql)

        # SEMANTIC prefix without AGGREGATE: fall back to normal SQL rewrite path.
        if not calls and not allow_plain_measures:
            if not has_semantic_prefix and transformed_sql == original_sql:
                return transformed_sql
            return self._rewrite_python(
                transformed_sql,
                strict=strict,
                user_attributes=getattr(self, "_rewrite_user_attributes", None),
            )

        if self.dialect == "duckdb" and calls and _PIVOT_RE.search(transformed_sql):
            from sqlctx.sql.yardstick_lineage import wrap_pivot_cells

            transformed_sql = wrap_pivot_cells(transformed_sql, {call.placeholder for call in calls}, self.dialect)
        try:
            parsed = self._bind_ctes(parse_fragment(transformed_sql, self.dialect), calls)
        except SqlglotError as e:
            raise ValueError(f"Failed to parse Yardstick SQL: {e}") from e

        call_map = {call.placeholder: call for call in calls}
        if self.dialect == "duckdb":
            lowering = self._bind_yardstick_relations(parsed, call_map, declarations)
            if lowering is not self:
                return lowering._rewrite_yardstick_scopes(parsed, call_map, strict, allow_plain_measures)
        return self._rewrite_yardstick_scopes(parsed, call_map, strict, allow_plain_measures)

    def _bind_yardstick_relations(
        self,
        parsed: exp.Expression,
        call_map: dict[str, _YardstickAggregateCall],
        declarations: dict[str, str],
    ) -> QueryRewriter:
        """Lower PIVOT and replace relations that forward measures with temporary views.

        Return a rewriter that can resolve those views, or this one if there are none.
        """
        if not declarations and not (
            call_map and (parsed.find(exp.Pivot) or parsed.find(exp.CTE) or parsed.find(exp.Subquery))
        ):
            return self
        from sqlctx.sql.yardstick_lineage import (
            MeasureLineage,
            declare_inline,
            lower_pivots,
            overlay_models,
            visible_cte_queries,
        )

        cte_renames = parsed.meta.get("sqlctx_cte_renames")
        inline_models = {
            name: declare_inline(name, declaration, self.dialect, cte_renames)
            for name, declaration in declarations.items()
        }

        lineage = MeasureLineage(self, inline_models)
        lineage.bind_inline_sources(parsed)
        lower_pivots(parsed, call_map, lineage)
        for select in list(parsed.find_all(exp.Select)):
            lineage.bind_scope(select, call_map, visible_cte_queries(select))
        lineage.drop_unused_ctes(parsed)
        if not inline_models and not lineage.derived:
            return self
        lowering = copy(self)
        lowering.graph = overlay_models(self.graph, {**inline_models, **lineage.derived})
        return lowering

    def _rewrite_yardstick_scopes(
        self,
        parsed: exp.Expression,
        call_map: dict[str, _YardstickAggregateCall],
        strict: bool,
        allow_plain_measures: bool,
    ) -> str:
        select_scopes = list(parsed.find_all(exp.Select))
        if not select_scopes:
            raise ValueError("Yardstick rewrite requires a SELECT query or statement containing SELECT")

        placeholder_names = set(call_map)
        if unwrapped := self._try_unwrap_plain_model_aggregates(parsed, call_map):
            return self._rewrite_python(
                unwrapped,
                strict=strict,
                user_attributes=getattr(self, "_rewrite_user_attributes", None),
            )
        rewritten_root: exp.Expression = parsed
        # Rewrite innermost SELECT scopes first so nested Yardstick placeholders are
        # resolved in their own FROM/JOIN context before outer scopes are processed.
        for select_scope in reversed(select_scopes):
            rewritten_scope = self._rewrite_yardstick_select_scope(
                select_scope,
                call_map=call_map,
                placeholder_names=placeholder_names,
                allow_plain_measures=allow_plain_measures,
            )
            if rewritten_scope is select_scope:
                continue
            if select_scope.parent:
                select_scope.replace(rewritten_scope)
            else:
                rewritten_root = rewritten_scope

        if rewritten_root.find(exp.Pivot):
            from sqlctx.sql.yardstick_lineage import render_with_pivots

            return render_with_pivots(rewritten_root, self.dialect)
        return rewritten_root.sql(dialect=self.dialect)

    def _try_unwrap_plain_model_aggregates(
        self,
        parsed: exp.Expression,
        call_map: dict[str, _YardstickAggregateCall],
    ) -> str | None:
        """Unwrap plain AGGREGATE(metric) on non-Yardstick MODELs into the structured MODEL planner."""
        if not call_map or not isinstance(parsed, (exp.Select, exp.SetOperation)):
            return None
        parsed_args: dict[str, exp.Column] = {}
        for placeholder, call in call_map.items():
            if call.modifiers or call.decorated or not call.include_visible_default:
                return None
            try:
                arg = parse_fragment(call.argument_sql, self.dialect)
            except SqlglotError:
                return None
            if not isinstance(arg, exp.Column):
                return None
            parsed_args[placeholder] = arg

        def is_measure_model(model: Model) -> bool:
            meta = model.metadata or {}
            return isinstance(meta, dict) and ("yardstick" in meta or "sqlctx_measure_view" in meta)

        models_by_lower = {name.lower(): model for name, model in self.graph.models.items()}
        graph_metrics_lower = {name.lower() for name in self.graph.metrics}

        # Never unwrap if any non-shadowed Yardstick/measure view participates anywhere.
        for table in parsed.find_all(exp.Table):
            if is_cte_reference(table):
                continue
            model = models_by_lower.get(table.name.lower())
            if model is not None and is_measure_model(model):
                return None

        total_placeholders = sum(1 for col in parsed.find_all(exp.Column) if not col.table and col.name in call_map)
        if not total_placeholders:
            return None

        validated_placeholders = 0
        unwrapped_scopes: set[int] = set()
        for select_scope in parsed.find_all(exp.Select):
            scope_placeholders = [
                column
                for column in self._columns_without_nested_scopes(select_scope)
                if not column.table and column.name in call_map
            ]
            if not scope_placeholders:
                continue
            select_list_placeholders = {
                id(column)
                for expr in select_scope.expressions
                for column in self._columns_without_nested_scopes(expr)
                if not column.table and column.name in call_map
            }
            if len(select_list_placeholders) != len(scope_placeholders):
                return None
            if (
                select_scope.args.get("joins")
                or select_scope.args.get("qualify")
                or select_scope.args.get("windows")
                or (select_scope.args.get("distinct") and select_scope.args["distinct"].args.get("on"))
            ):
                return None
            group = select_scope.args.get("group")
            if group and (
                group.args.get("grouping_sets")
                or group.args.get("cube")
                or group.args.get("rollup")
                or group.args.get("all")
                or group.args.get("totals")
            ):
                return None
            from_clause = select_scope.args.get("from_")
            if not from_clause or not isinstance(from_clause.this, exp.Table):
                return None
            if from_clause.this.db or from_clause.this.catalog:
                return None
            from_name = from_clause.this.name
            if is_cte_reference(from_clause.this):
                return None
            from_alias = from_clause.this.alias or from_name
            virtual_metrics = from_name.lower() == "metrics"
            from_model = None if virtual_metrics else self.graph.models.get(from_name)
            if not virtual_metrics and from_model is None:
                return None
            for col in scope_placeholders:
                if col.find_ancestor(exp.AggFunc, exp.Window, exp.Filter) is not None:
                    return None
                arg = parsed_args[col.name]
                qualifier = arg.table
                metric_name = arg.name
                if not qualifier:
                    resolved = (
                        from_model.get_metric(metric_name) is not None
                        if from_model is not None
                        else metric_name.lower() in graph_metrics_lower
                    )
                elif from_model is not None and qualifier.lower() in {from_alias.lower(), from_name.lower()}:
                    resolved = from_model.get_metric(metric_name) is not None
                else:
                    target = self.graph.models.get(qualifier)
                    resolved = (
                        target is not None
                        and not is_measure_model(target)
                        and target.get_metric(metric_name) is not None
                    )
                if not resolved:
                    return None
            validated_placeholders += len(scope_placeholders)
            unwrapped_scopes.add(id(select_scope))

        if validated_placeholders != total_placeholders:
            return None
        unwrapped = parsed.copy()
        orig_selects = list(parsed.find_all(exp.Select))
        copy_selects = list(unwrapped.find_all(exp.Select))
        for orig_scope, copy_scope in zip(orig_selects, copy_selects):
            if id(orig_scope) not in unwrapped_scopes:
                continue
            for column in list(self._columns_without_nested_scopes(copy_scope)):
                if not column.table and column.name in parsed_args:
                    column.replace(parsed_args[column.name].copy())
            group = copy_scope.args.get("group")
            if not group:
                continue
            resolved_groups = []
            changed = False
            for expr in group.expressions:
                if isinstance(expr, exp.Literal) and expr.is_int:
                    ordinal = int(expr.this)
                    if 1 <= ordinal <= len(copy_scope.expressions) and not any(
                        item.is_star for item in copy_scope.expressions[:ordinal]
                    ):
                        resolved_groups.append(copy_scope.expressions[ordinal - 1].unalias().copy())
                        changed = True
                        continue
                resolved_groups.append(expr)
            if changed:
                group.set("expressions", resolved_groups)
        return unwrapped.sql(dialect=self.dialect)

    def _rewrite_yardstick_select_scope(
        self,
        select_scope: exp.Select,
        call_map: dict[str, _YardstickAggregateCall],
        placeholder_names: set[str],
        allow_plain_measures: bool = False,
    ) -> exp.Select:
        initial_placeholders = {
            column.name
            for column in self._columns_without_nested_scopes(select_scope)
            if not column.table and column.name in placeholder_names
        }
        if not initial_placeholders and not allow_plain_measures:
            return select_scope

        if self.dialect == "duckdb":
            from sqlctx.sql.yardstick_visibility import normalize_join_scope

            normalize_join_scope(select_scope, call_map, initial_placeholders, self)
        source_models = self._extract_source_models_from_select(select_scope)
        if self.dialect == "duckdb" and source_models:
            self._separate_struct_fields(select_scope, source_models)
        if not source_models:
            if initial_placeholders:
                raise YardstickBindingError(
                    "Yardstick query must reference at least one known semantic model in FROM/JOIN"
                )
            return select_scope

        if any(call_map[name].window_sql is not None for name in initial_placeholders):
            from sqlctx.sql.yardstick_windows import rewrite_window_select

            return rewrite_window_select(self, select_scope, call_map, placeholder_names, source_models)

        # Only default-qualify unaliased columns when this scope truly has a single source relation.
        single_model_scope = len(source_models) == 1 and self._has_single_source_relation(select_scope)
        default_alias = next(iter(source_models)) if single_model_scope else None
        reads_inline = any(self._is_inline_yardstick_model(name) for name in source_models.values())
        if reads_inline:
            select_scope = self._expand_inline_measure_stars(select_scope, source_models, default_alias)

        select_scope = self._inject_implicit_yardstick_measure_calls(
            select_scope=select_scope,
            source_models=source_models,
            default_alias=default_alias,
            single_model_scope=single_model_scope,
            call_map=call_map,
            placeholder_names=placeholder_names,
        )

        scope_placeholders = {
            column.name
            for column in self._columns_without_nested_scopes(select_scope)
            if not column.table and column.name in placeholder_names
        }
        if not scope_placeholders:
            if not reads_inline:
                return select_scope
            # A measure view without a measure still returns one row per group.
            if not select_scope.args.get("group") and not any(
                expression_has_aggregate(item) or item.find(exp.Window) for item in select_scope.expressions
            ):
                select_scope.set("group", exp.Group(all=True))
            return self._rewrite_source_model_relations(select_scope)

        source_columns = cache(self._yardstick_source_columns)

        def can_bind_alias(name: str) -> bool:
            return self._yardstick_alias_is_free(name, select_scope, source_models, single_model_scope, source_columns)

        if single_model_scope and self.dialect == "duckdb":
            measure_aliases: dict[str, exp.Expression] = {}
            for projection in select_scope.expressions:
                expression = projection.this if isinstance(projection, exp.Alias) else projection
                replacements = {
                    id(column): measure_aliases[column.name.lower()]
                    for column in self._columns_without_nested_scopes(expression)
                    if not column.table and column.name.lower() in measure_aliases and can_bind_alias(column.name)
                }
                if replacements:
                    # Keep the alias one operand: z * 2 must not become a + 1 * 2.
                    expanded = expression.transform(
                        lambda node: exp.Paren(this=replacements[id(node)].copy())
                        if id(node) in replacements
                        else node,
                        copy=False,
                    )
                    if isinstance(projection, exp.Alias):
                        projection.set("this", expanded)
                        expression = expanded
                    elif isinstance(projection, exp.Column):
                        projection.replace(exp.alias_(expanded, projection.name, quoted=True))
                if isinstance(projection, exp.Alias):
                    alias = projection.alias.lower()
                    if self._expression_contains_yardstick_placeholder(expression, scope_placeholders):
                        measure_aliases[alias] = expression
                    else:
                        measure_aliases.pop(alias, None)

        # A scalar recomputation inside an ordinary aggregate would be
        # repeated for every source row. A grouped subquery has its own
        # scope, and a window over grouped results runs after aggregation.
        for column in self._columns_without_nested_scopes(select_scope):
            if column.table or column.name not in scope_placeholders:
                continue
            aggregate = column.find_ancestor(exp.AggFunc, exp.Select)
            if not isinstance(aggregate, exp.AggFunc):
                continue
            call = call_map[column.name]
            if isinstance(aggregate.parent, exp.Window) and call.include_visible_default:
                continue
            _, model_name, name = self._resolve_yardstick_measure_call(call.argument_sql, source_models)
            if self._is_yardstick_model(model_name):
                raise YardstickBindingError(
                    f'Cannot safely reaggregate measure "{name}" over its source rows. '
                    "Use AGGREGATE at the desired grouping, or aggregate an explicitly grouped subquery."
                )

        select_scope = self._expand_yardstick_stars(select_scope, source_models, default_alias, source_columns)
        select_scope = self._expand_yardstick_dimension_references(
            select_scope,
            source_models=source_models,
            default_alias=default_alias,
            placeholder_names=placeholder_names,
        )

        if default_alias and single_model_scope:
            qualified_projections: list[exp.Expression] = []
            for projection in select_scope.expressions:
                expr_obj = projection.this if isinstance(projection, exp.Alias) else projection
                if self._expression_contains_yardstick_placeholder(expr_obj, scope_placeholders):
                    qualified_projections.append(projection)
                    continue

                qualified_expr = self._qualify_unaliased_columns(expr_obj.copy(), default_alias)
                if isinstance(projection, exp.Alias):
                    projection.set("this", qualified_expr)
                    qualified_projections.append(projection)
                else:
                    qualified_projections.append(qualified_expr)

            select_scope.set("expressions", qualified_projections)

        select_scope = self._alias_unaliased_yardstick_dimension_expressions(
            select_scope,
            placeholder_names=scope_placeholders,
        )

        has_metric_projection = False
        group_candidates = []
        for projection in select_scope.expressions:
            expr_obj = projection.this if isinstance(projection, exp.Alias) else projection
            is_metric = self._expression_contains_yardstick_placeholder(expr_obj, scope_placeholders)
            has_metric_projection = has_metric_projection or is_metric
            # A constant does not split the total, so an empty input still returns one row.
            # A function without columns, such as random(), can differ per row.
            constant = not any(
                isinstance(node, (exp.Column, exp.Star, exp.Query))
                or (isinstance(node, exp.Func) and not isinstance(node, exp.Cast))
                for node in expr_obj.walk()
            )
            if is_metric or constant:
                continue
            if (
                not expression_has_aggregate(expr_obj)
                and not expr_obj.find(exp.Window)
                and not (isinstance(expr_obj, exp.Subquery) and not self._columns_without_nested_scopes(expr_obj))
            ):
                group_candidates.append(expr_obj.unalias() if isinstance(expr_obj, exp.Subquery) else expr_obj)

        # Yardstick semantics: when AGGREGATE appears and GROUP BY is omitted, group by non-aggregate expressions.
        scalar_aggregate = False
        if has_metric_projection and select_scope.args.get("group") is None:
            if group_candidates:
                select_scope.set("group", exp.Group(expressions=[expr.copy() for expr in group_candidates]))
            else:
                scalar_aggregate = True

        group_clause = select_scope.args.get("group")
        if (
            group_clause
            and group_clause.args.get("all")
            and not any(projection.is_star for projection in select_scope.expressions)
        ):
            # Resolve the implicit grain before lowering measures to scalar subqueries.
            # Otherwise a HAVING-only measure sees a grand total instead of its group.
            if group_candidates:
                group_clause = exp.Group(expressions=[expr.copy() for expr in group_candidates])
                select_scope.set("group", group_clause)
        if group_clause:
            group_aliases = {
                item.alias.lower(): item.this for item in select_scope.expressions if isinstance(item, exp.Alias)
            }

            def resolve_group(expr: exp.Expression) -> exp.Expression:
                # Resolve only complete grouping items. Literals and columns
                # inside an expression are inputs, never ordinals or aliases.
                if isinstance(expr, (exp.Group, exp.Rollup, exp.Cube, exp.GroupingSets, exp.Tuple, exp.Paren)):
                    return expr
                if expr.is_int and 1 <= int(expr.name) <= len(select_scope.expressions):
                    return select_scope.expressions[int(expr.name) - 1].unalias().copy()
                if (
                    (single_model_scope or self.dialect == "duckdb")
                    and isinstance(expr, exp.Column)
                    and not expr.table
                    and expr.name.lower() in group_aliases
                    and can_bind_alias(expr.name)
                ):
                    return group_aliases[expr.name.lower()].copy()
                return expr.copy()

            group_clause.transform(resolve_group, copy=False)
        if group_clause and default_alias and single_model_scope:
            group_clause.set(
                "expressions",
                [
                    self._qualify_unaliased_columns(group_expr.copy(), default_alias)
                    for group_expr in group_clause.expressions
                ],
            )
            for group_key in ("rollup", "cube", "grouping_sets"):
                grouped_exprs = group_clause.args.get(group_key)
                if grouped_exprs:
                    group_clause.set(
                        group_key,
                        [
                            self._qualify_unaliased_columns(group_expr.copy(), default_alias)
                            for group_expr in grouped_exprs
                        ],
                    )
        group_expressions = self._collect_yardstick_group_expressions(group_clause) if group_clause else []
        outer_where = select_scope.args.get("where")
        joined_visibility = None
        if self.dialect == "duckdb" and (
            select_scope.args.get("joins")
            or any(
                (self.graph.get_model(name).metadata or {}).get("yardstick", {}).get("visible_source_sql")
                for name in source_models.values()
            )
        ):
            from sqlctx.sql.yardstick_visibility import YardstickVisibility

            joined_visibility = YardstickVisibility(self, select_scope, source_models, source_columns)
        projection_aliases: dict[str, str] = {}
        for projection in select_scope.expressions:
            if not isinstance(projection, exp.Alias):
                continue
            if self._expression_contains_yardstick_placeholder(projection.this, scope_placeholders):
                continue
            signature = self._expr_signature_without_tables(projection.this)
            projection_aliases[signature] = projection.alias

        having = select_scope.args.get("having")
        having_placeholders = (
            {column.name for column in self._columns_without_nested_scopes(having) if not column.table}
            if having
            else set()
        )
        replacement_sql: dict[str, str] = {}
        for placeholder in scope_placeholders:
            replacement_sql[placeholder] = self._build_yardstick_call_sql(
                call=call_map[placeholder],
                source_models=source_models,
                group_expressions=group_expressions,
                projection_aliases={} if placeholder in having_placeholders else projection_aliases,
                outer_where=outer_where,
                default_alias=default_alias,
                single_model_scope=single_model_scope,
                joined_visibility=joined_visibility,
            )

        replacement_expr_cache = {key: parse_fragment(value, self.dialect) for key, value in replacement_sql.items()}
        if scalar_aggregate:
            from sqlglot.optimizer.scope import build_scope

            outer_tables = self._yardstick_table_qualifiers(select_scope)
            for placeholder, expression in replacement_expr_cache.items():
                scope = build_scope(exp.select(expression.copy()))
                # SQLGlot also reports unqualified columns inside a defining
                # view as external. Only references to a consuming relation
                # require a per-row aggregate, which would lose empty counts.
                if scope and any(column.table.lower() in outer_tables for column in scope.external_columns):
                    # Correlated SET/CURRENT contexts may yield different values
                    # per row. Yardstick collapses them to their maximum. DuckDB
                    # 2.0 cannot bind MAX on a LIST-valued scalar subquery.
                    replacement_expr_cache[placeholder] = (
                        exp.Anonymous(this="LIST_MAX", expressions=[exp.ArrayAgg(this=expression)])
                        if self.dialect == "duckdb"
                        else exp.Max(this=expression)
                    )

        def replace_placeholder(node: exp.Expression) -> exp.Expression:
            if isinstance(node, exp.Column) and not node.table and node.name in replacement_expr_cache:
                return replacement_expr_cache[node.name].copy()
            return node

        rewritten = select_scope.transform(replace_placeholder)
        if scalar_aggregate:
            # A global aggregate has one row even when WHERE removes every
            # source row. DISTINCT loses that row; grouping the empty tuple
            # preserves it without ordering LIST/STRUCT-valued measures.
            rewritten.set("group", exp.Group(expressions=[exp.Tuple()]))
        rewritten = self._inline_yardstick_order_by_subquery_aliases(rewritten)
        rewritten = self._rewrite_source_model_relations(rewritten)
        if joined_visibility and not getattr(self, "_defer_fact_materialization", False):
            from sqlctx.sql.yardstick_visibility import materialize_facts

            models = [self.graph.get_model(name) for name in dict.fromkeys(source_models.values())]
            materialize_facts(rewritten, models)
        return rewritten

    def _separate_struct_fields(self, select: exp.Select, source_models: dict[str, str]) -> None:
        """Rewrite detail.field, which parses as table.column, to a field of the column ``detail``."""
        relations: set[str] = set()
        scope: exp.Expression | None = select
        while scope is not None:
            if isinstance(scope, exp.Select):
                holders = [
                    scope.args.get("from_"),
                    *(scope.args.get("joins") or []),
                    *(scope.args.get("laterals") or []),
                ]
                relations |= {holder.this.alias_or_name.lower() for holder in holders if holder is not None}
                relations |= {holder.alias_or_name.lower() for holder in holders if holder is not None}
            scope = scope.parent
        for column in self._columns_without_nested_scopes(select):
            field = self._struct_field(column, source_models, relations)
            if field is None:
                continue
            projection = column.parent is select and column.arg_key == "expressions"
            column.replace(exp.alias_(field, column.name, quoted=True) if projection else field)

    def _struct_field(
        self, column: exp.Column, source_models: dict[str, str], relations: Collection[str] = ()
    ) -> exp.Expression | None:
        """Return detail.field as a field access if ``detail`` is a measure view's column."""
        parts = column.parts
        if len(parts) < 2 or isinstance(column.this, exp.Star):
            return None
        qualified = parts[0].name.lower() in {*relations, *(name.lower() for name in source_models)}
        if qualified and len(parts) == 2:
            return None
        root, *fields = parts[1:] if qualified else parts
        if not any(
            root.name.lower() == name.lower()
            for model_name in set(source_models.values())
            for name in self._yardstick_source_columns(model_name) or []
        ):
            return None
        base = exp.column(root.copy(), table=parts[0].copy() if qualified else None)
        return exp.Dot.build([base, *(part.copy() for part in fields)])

    def _yardstick_source_columns(self, model_name: str) -> list[str] | None:
        """List a measure source's public columns, or None if a star hides them.

        A wildcard import needs catalog metadata to prove that a name is absent.
        """
        model = self.graph.get_model(model_name)
        if self.dialect == "duckdb" and self._yardstick_view_has_wildcard(model):
            metadata = model.metadata["yardstick"]
            if visible := metadata.get("visible_source_sql"):
                model = model.model_copy(update={"table": None, "sql": visible})
            columns = self._model_columns(model) if self._model_columns else []
            if not columns:
                return None
            return [col["column_name"] for col in columns if col["column_name"] != metadata.get("visible_facts")]
        return [dimension.name for dimension in model.dimensions]

    def _yardstick_alias_is_free(
        self,
        name: str,
        select_scope: exp.Select,
        source_models: dict[str, str],
        single_model_scope: bool,
        source_columns: Callable[[str], list[str] | None] | None = None,
    ) -> bool:
        """Return whether a name can only mean a SELECT alias. Physical columns take precedence."""
        source_columns = source_columns or self._yardstick_source_columns
        for model_name in source_models.values():
            names = source_columns(model_name)
            if names is None or name.lower() in {field.lower() for field in names}:
                return False
        if not single_model_scope:
            for relation in (select_scope.args["from_"].this, *(j.this for j in select_scope.args["joins"])):
                if relation.alias_or_name in source_models:
                    continue
                columns = relation.alias_column_names
                if not columns and isinstance(relation, exp.Subquery):
                    columns = relation.this.named_selects
                if not columns or "*" in columns or name.lower() in {column.lower() for column in columns}:
                    return False
        return True

    def _inline_yardstick_order_by_subquery_aliases(self, select_scope: exp.Select) -> exp.Select:
        """Inline subquery-backed SELECT aliases inside compound ORDER BY expressions.

        DuckDB accepts ``ORDER BY alias`` for a select item whose expression is a
        scalar subquery, but it rejects compound expressions such as
        ``ORDER BY metric_alias / total_alias`` when either alias expands to a
        scalar subquery. Yardstick upstream fixes this by inlining only the
        subquery-backed aliases in non-simple ORDER BY expressions.
        """
        order_clause = select_scope.args.get("order")
        if not order_clause:
            return select_scope

        aliases: dict[str, tuple[exp.Expression, bool]] = {}
        has_subquery_alias = False
        for projection in select_scope.expressions:
            if not isinstance(projection, exp.Alias) or not projection.alias:
                continue
            has_subquery = self._expression_has_subquery(projection.this)
            aliases[projection.alias.lower()] = (projection.this, has_subquery)
            has_subquery_alias = has_subquery_alias or has_subquery

        if not aliases or not has_subquery_alias:
            return select_scope

        table_qualifiers = self._yardstick_table_qualifiers(select_scope)
        for order_expr in order_clause.expressions:
            expr_obj = order_expr.this
            if self._is_simple_yardstick_order_alias_ref(expr_obj, aliases, table_qualifiers):
                continue
            if not self._yardstick_order_expr_references_subquery_alias(expr_obj, aliases, table_qualifiers):
                continue

            rewritten_expr, changed = self._inline_yardstick_order_alias_expr(
                expr_obj,
                aliases,
                table_qualifiers,
            )
            if changed:
                order_expr.set("this", rewritten_expr)

        return select_scope

    def _expression_has_subquery(self, expression: exp.Expression) -> bool:
        return any(isinstance(node, exp.Subquery) for node in expression.walk())

    def _yardstick_table_qualifiers(self, select_scope: exp.Select) -> set[str]:
        qualifiers: set[str] = set()

        def add_relation(relation: exp.Expression | None) -> None:
            if relation is None:
                return
            alias = relation.alias
            if alias:
                qualifiers.add(alias.lower())
                return
            if isinstance(relation, exp.Table):
                qualifiers.add(relation.name.lower())

        from_clause = select_scope.args.get("from_")
        if from_clause:
            add_relation(from_clause.this)

        for join in select_scope.args.get("joins") or []:
            add_relation(join.this)

        return qualifiers

    def _yardstick_order_alias_key(
        self,
        expression: exp.Expression,
        aliases: dict[str, tuple[exp.Expression, bool]],
        table_qualifiers: set[str],
    ) -> str | None:
        if not isinstance(expression, exp.Column):
            return None

        table = expression.table
        if table and not (table.lower() == "alias" and "alias" not in table_qualifiers):
            return None

        alias_key = expression.name.lower()
        if alias_key not in aliases:
            return None
        return alias_key

    def _is_simple_yardstick_order_alias_ref(
        self,
        expression: exp.Expression,
        aliases: dict[str, tuple[exp.Expression, bool]],
        table_qualifiers: set[str],
    ) -> bool:
        return self._yardstick_order_alias_key(expression, aliases, table_qualifiers) is not None

    def _yardstick_order_expr_references_subquery_alias(
        self,
        expression: exp.Expression,
        aliases: dict[str, tuple[exp.Expression, bool]],
        table_qualifiers: set[str],
    ) -> bool:
        if isinstance(expression, (exp.Select, exp.Subquery)):
            return False

        alias_key = self._yardstick_order_alias_key(expression, aliases, table_qualifiers)
        if alias_key is not None and aliases[alias_key][1]:
            return True

        for value in expression.args.values():
            if isinstance(value, exp.Expression):
                if self._yardstick_order_expr_references_subquery_alias(value, aliases, table_qualifiers):
                    return True
            elif isinstance(value, list):
                for item in value:
                    if isinstance(item, exp.Expression) and self._yardstick_order_expr_references_subquery_alias(
                        item,
                        aliases,
                        table_qualifiers,
                    ):
                        return True
        return False

    def _inline_yardstick_order_alias_expr(
        self,
        expression: exp.Expression,
        aliases: dict[str, tuple[exp.Expression, bool]],
        table_qualifiers: set[str],
    ) -> tuple[exp.Expression, bool]:
        if isinstance(expression, (exp.Select, exp.Subquery)):
            return expression, False

        alias_key = self._yardstick_order_alias_key(expression, aliases, table_qualifiers)
        if alias_key is not None and aliases[alias_key][1]:
            return aliases[alias_key][0].copy(), True

        rewritten = expression.copy()
        changed = False
        for arg_key, value in list(rewritten.args.items()):
            if isinstance(value, exp.Expression):
                child, child_changed = self._inline_yardstick_order_alias_expr(value, aliases, table_qualifiers)
                if child_changed:
                    rewritten.set(arg_key, child)
                    changed = True
            elif isinstance(value, list):
                new_values = []
                list_changed = False
                for item in value:
                    if isinstance(item, exp.Expression):
                        child, child_changed = self._inline_yardstick_order_alias_expr(item, aliases, table_qualifiers)
                        new_values.append(child)
                        list_changed = list_changed or child_changed
                    else:
                        new_values.append(item)
                if list_changed:
                    rewritten.set(arg_key, new_values)
                    changed = True

        if not changed:
            return expression, False
        return rewritten, True

    def _collect_yardstick_group_expressions(self, group_clause: exp.Group) -> list[exp.Expression]:
        expressions: list[exp.Expression] = []
        expressions.extend(group_clause.expressions)
        for group_key in ("rollup", "cube", "grouping_sets"):
            grouped_exprs = group_clause.args.get(group_key)
            if grouped_exprs:
                expressions.extend(grouped_exprs)
        return expressions

    def _alias_unaliased_yardstick_dimension_expressions(
        self,
        select_scope: exp.Select,
        placeholder_names: set[str],
    ) -> exp.Select:
        """Alias complex unaliased dimension expressions for stable correlation references."""
        existing_aliases = {
            projection.alias
            for projection in select_scope.expressions
            if isinstance(projection, exp.Alias) and projection.alias
        }
        alias_index = 0
        rewritten_projections: list[exp.Expression] = []

        for projection in select_scope.expressions:
            if isinstance(projection, exp.Alias):
                rewritten_projections.append(projection)
                continue

            if isinstance(projection, (exp.Column, exp.Literal, exp.Null, exp.Boolean, exp.Star)):
                rewritten_projections.append(projection)
                continue

            if self._expression_contains_yardstick_placeholder(projection, placeholder_names):
                rewritten_projections.append(projection)
                continue

            if not self._columns_without_nested_scopes(projection):
                rewritten_projections.append(projection)
                continue

            while True:
                alias_name = f"__ysdim_{alias_index}"
                alias_index += 1
                if alias_name not in existing_aliases:
                    existing_aliases.add(alias_name)
                    break

            rewritten_projections.append(exp.alias_(projection.copy(), alias_name, quoted=False))

        select_scope.set("expressions", rewritten_projections)
        return select_scope

    def _replace_yardstick_aggregate_calls(self, sql: str) -> tuple[str, list[_YardstickAggregateCall]]:
        """Strip optional SEMANTIC prefix and replace AGGREGATE...AT chains with placeholders."""
        tokens = sqlglot.tokenize(sql, read=self.dialect)
        calls: list[_YardstickAggregateCall] = []
        reserved = {token.text.lower() for token in tokens}

        def next_placeholder() -> str:
            name = f"__ysagg_{len(calls)}"
            while name in reserved:
                name += "_"
            return name

        segments: list[str] = []
        cursor = 0
        i = 0

        if tokens and tokens[0].text.upper() == "SEMANTIC":
            cursor = tokens[0].end + 1
            while cursor < len(sql) and sql[cursor].isspace():
                cursor += 1
            i = 1

        def text_at(index: int) -> str:
            return tokens[index].text.upper() if index < len(tokens) else ""

        def closing_parenthesis(index: int, message: str) -> int:
            depth = 0
            while index < len(tokens):
                if tokens[index].token_type == TokenType.L_PAREN:
                    depth += 1
                elif tokens[index].token_type == TokenType.R_PAREN:
                    depth -= 1
                    if depth == 0:
                        return index
                index += 1
            raise ValueError(message)

        def parse_at_chain(start_idx: int, default_end_idx: int) -> tuple[list[str], int]:
            modifiers: list[str] = []
            end_idx = default_end_idx
            k = start_idx
            while (
                k + 1 < len(tokens) and tokens[k].text.upper() == "AT" and tokens[k + 1].token_type == TokenType.L_PAREN
            ):
                m_open = k + 1
                m_close = closing_parenthesis(m_open, "Invalid AT (...) modifier: unclosed parenthesis")

                mod_start = tokens[m_open].end + 1
                mod_end = tokens[m_close].start
                modifiers.append(sql[mod_start:mod_end].strip())
                end_idx = m_close
                k = m_close + 1
            return modifiers, end_idx

        while i < len(tokens):
            token = tokens[i]
            if (
                token.text.upper() == "AGGREGATE"
                and i + 1 < len(tokens)
                and tokens[i + 1].token_type == TokenType.L_PAREN
            ):
                func_start = token.start
                if (
                    i >= 2
                    and tokens[i - 1].token_type == TokenType.DOT
                    and tokens[i - 2].token_type
                    in {
                        TokenType.VAR,
                        TokenType.SCHEMA,
                    }
                ):
                    # Support qualified function syntax like `schema.AGGREGATE(...)`.
                    # The qualifier is syntactic noise for Yardstick resolution.
                    func_start = tokens[i - 2].start
                j = closing_parenthesis(i + 1, "Invalid AGGREGATE() call: unclosed parenthesis")
                argument = self._parse_yardstick_aggregate_argument(sql[tokens[i + 1].end + 1 : tokens[j].start])
                if argument is None:
                    i = j + 1
                    continue
                argument_sql, distinct, order_sql = argument

                filter_sql = window_sql = None
                if text_at(j + 1) == "FILTER" and text_at(j + 2) == "(" and text_at(j + 3) == "WHERE":
                    close = closing_parenthesis(j + 2, "Invalid FILTER (...) clause: unclosed parenthesis")
                    filter_sql = sql[tokens[j + 3].end + 1 : tokens[close].start].strip()
                    j = close
                if text_at(j + 1) == "OVER":
                    close = j + 2
                    if text_at(close) == "(":
                        close = closing_parenthesis(close, "Invalid OVER (...) clause: unclosed parenthesis")
                    window_sql = sql[tokens[j + 2].start : tokens[close].end + 1]
                    j = close
                if text_at(j + 1) == "EXPORT_STATE":
                    raise YardstickBindingError(
                        "AGGREGATE(...) EXPORT_STATE requires the sqlctx DuckDB extension on DuckDB 2.0 or later"
                    )

                modifiers, end_idx = parse_at_chain(j + 1, j)

                placeholder = next_placeholder()
                calls.append(
                    _YardstickAggregateCall(
                        placeholder=placeholder,
                        argument_sql=argument_sql,
                        modifiers=modifiers,
                        include_visible_default=True,
                        distinct=distinct,
                        order_sql=order_sql,
                        filter_sql=filter_sql,
                        window_sql=window_sql,
                    )
                )

                segments.append(sql[cursor:func_start])
                segments.append(placeholder)
                cursor = tokens[end_idx].end + 1
                i = end_idx + 1
                continue

            # Support Yardstick's `measure AT (...)` syntax without AGGREGATE wrapper.
            # Examples: `avg_revenue AT (VISIBLE)`, `o.avg_revenue AT (WHERE ...)`.
            if self._is_yardstick_identifier_token(token):
                end = i
                if (
                    i + 2 < len(tokens)
                    and tokens[i + 1].token_type == TokenType.DOT
                    and self._is_yardstick_identifier_token(tokens[i + 2])
                ):
                    end = i + 2
                start, last = i, end
                while (
                    start > 0
                    and last + 1 < len(tokens)
                    and tokens[start - 1].token_type == TokenType.L_PAREN
                    and tokens[last + 1].token_type == TokenType.R_PAREN
                    and (start < 2 or not self._is_yardstick_identifier_token(tokens[start - 2]))
                ):
                    start -= 1
                    last += 1
                modifiers, end_idx = parse_at_chain(last + 1, last)
                if modifiers:
                    placeholder = next_placeholder()
                    calls.append(
                        _YardstickAggregateCall(
                            placeholder=placeholder,
                            argument_sql=sql[token.start : tokens[end].end + 1],
                            modifiers=modifiers,
                            include_visible_default=False,
                        )
                    )
                    segments.append(sql[cursor : tokens[start].start])
                    segments.append(placeholder)
                    cursor = tokens[end_idx].end + 1
                    i = end_idx + 1
                    continue

            i += 1

        segments.append(sql[cursor:])
        return "".join(segments), calls

    def _parse_yardstick_aggregate_argument(self, sql: str) -> tuple[str, bool, str | None] | None:
        """Split `[DISTINCT] measure [ORDER BY ...]`, or return None for DuckDB's list aggregate."""
        tokens = sqlglot.tokenize(sql, read=self.dialect)
        distinct = bool(tokens) and tokens[0].token_type == TokenType.DISTINCT
        start = tokens[0].end + 1 if distinct else 0
        order = next((token for token in tokens if token.token_type == TokenType.ORDER_BY), None)
        measure_sql = sql[start : order.start if order else len(sql)].strip()
        try:
            argument = parse_fragment(measure_sql, self.dialect)
        except SqlglotError:
            return None
        if not isinstance(argument, exp.Column):
            return None
        return measure_sql, distinct, sql[order.end + 1 :].strip() if order else None

    def _extract_source_models_from_select(self, select: exp.Select) -> dict[str, str]:
        """Map SQL source aliases to semantic model names."""
        alias_to_model: dict[str, str] = {}

        def add_table(table_expr: exp.Expression | None) -> None:
            if not isinstance(table_expr, exp.Table):
                return
            if is_cte_reference(table_expr):
                return
            model_name = table_expr.name
            if model_name not in self.graph.models:
                return
            alias = table_expr.alias_or_name
            alias_to_model[alias] = model_name

        from_clause = select.args.get("from_")
        if from_clause:
            add_table(from_clause.this)

        for join in select.args.get("joins") or []:
            if join.kind not in {"SEMI", "ANTI"}:
                add_table(join.this)

        return alias_to_model

    def _has_single_source_relation(self, select: exp.Select) -> bool:
        """Return True only when SELECT scope has exactly one FROM relation and no JOINs."""
        from_clause = select.args.get("from_")
        if not from_clause or from_clause.this is None:
            return False
        return len(select.args.get("joins") or []) == 0

    def _parse_relation_factor(self, relation_sql: str) -> exp.Expression:
        probe = parse_fragment(f"SELECT 1 FROM {relation_sql}", self.dialect)
        from_clause = probe.args.get("from_")
        if not from_clause:
            raise ValueError(f"Failed to parse relation: {relation_sql}")
        return from_clause.this

    def _rewrite_source_model_relations(self, select: exp.Select) -> exp.Select:
        """Replace semantic model names in FROM/JOIN with their physical source relation."""

        def replace_table(table_expr: exp.Expression | None) -> exp.Expression | None:
            if not isinstance(table_expr, exp.Table):
                return table_expr
            if is_cte_reference(table_expr):
                return table_expr

            model_name = table_expr.name
            if model_name not in self.graph.models:
                return table_expr

            model = self.graph.get_model(model_name)
            table_alias = table_expr.args.get("alias")
            alias = (table_alias.this if table_alias else table_expr.this).sql(dialect=self.dialect)
            if getattr(model, "has_untranslated_dax", False):
                raise ValueError(
                    f"Model '{model_name}' contains DAX table expression but has no SQL/table translation. "
                    "DAX table lowering is not available in this build."
                )
            visible = (model.metadata or {}).get("yardstick", {}).get("visible_source_sql")
            if visible and self.dialect == "duckdb":
                return self._parse_relation_factor(f"({visible}) AS {alias}")
            if model.sql:
                return self._parse_relation_factor(f"({model.sql}) AS {alias}")
            if model.table:
                return self._parse_relation_factor(f"{model.table} AS {alias}")
            return self._parse_relation_factor(f"{model_name} AS {alias}")

        from_clause = select.args.get("from_")
        if from_clause:
            from_clause.set("this", replace_table(from_clause.this))

        for join in select.args.get("joins") or []:
            join.set("this", replace_table(join.this))

        return select

    def _expression_contains_yardstick_placeholder(
        self, expression: exp.Expression, placeholder_names: set[str]
    ) -> bool:
        for column in self._columns_without_nested_scopes(expression):
            if not column.table and column.name in placeholder_names:
                return True
        return False

    def _columns_without_nested_scopes(self, expression: exp.Expression) -> list[exp.Column]:
        columns: list[exp.Column] = []

        def visit(node: exp.Expression, is_root: bool = False) -> None:
            if isinstance(node, exp.Column):
                columns.append(node)
                return

            if not is_root and isinstance(node, (exp.Select, exp.Subquery)):
                return

            for arg in node.args.values():
                if isinstance(arg, exp.Expression):
                    visit(arg)
                elif isinstance(arg, list):
                    for item in arg:
                        if isinstance(item, exp.Expression):
                            visit(item)

        visit(expression, is_root=True)
        return columns

    def _qualify_unaliased_columns(self, expression: exp.Expression, table_alias: str) -> exp.Expression:
        qualified = expression.copy()
        for column in self._columns_without_nested_scopes(qualified):
            if not column.table:
                column.set("table", exp.to_identifier(table_alias))
        return qualified

    def _rewrite_tables(
        self,
        expression: exp.Expression,
        table_mapping: dict[str, str],
        default_table: str | None = None,
    ) -> exp.Expression:
        rewritten = expression.copy()
        for column in self._columns_without_nested_scopes(rewritten):
            if column.table:
                if column.table in table_mapping:
                    column.set("table", exp.to_identifier(table_mapping[column.table]))
            elif default_table:
                column.set("table", exp.to_identifier(default_table))
        return rewritten

    def _expr_signature_without_tables(self, expression: exp.Expression) -> str:
        normalized = expression.copy()
        for column in normalized.find_all(exp.Column):
            column.set("table", None)
            if self.dialect == "duckdb" and isinstance(column.this, exp.Identifier) and column.name.isidentifier():
                # DuckDB resolves CURRENT v."year" and a grouped year to the
                # same key. Keep dots inside quoted identifiers intact.
                column.this.set("quoted", False)
        return normalized.sql(dialect=self.dialect, comments=False).lower()

    def _resolve_implicit_yardstick_measure_reference(
        self,
        column: exp.Column,
        source_models: dict[str, str],
        default_alias: str | None,
        single_model_scope: bool,
        placeholder_names: set[str],
    ) -> str | None:
        if not column.name or column.name in placeholder_names:
            return None

        if column.table:
            if column.table not in source_models:
                return None
            model_name = source_models[column.table]
            if not self._is_yardstick_model(model_name):
                return None
            model = self.graph.get_model(model_name)
            if not model.get_metric(column.name):
                return None
            return f"{column.table}.{column.name}"

        if default_alias and single_model_scope:
            model_name = source_models[default_alias]
            if not self._is_yardstick_model(model_name):
                return None
            model = self.graph.get_model(model_name)
            if model.get_metric(column.name):
                return column.name
            return None

        candidate_aliases = [
            alias
            for alias, model_name in source_models.items()
            if self._is_yardstick_model(model_name)
            and self.graph.get_model(model_name).get_metric(column.name) is not None
        ]
        if len(candidate_aliases) != 1:
            return None
        return f"{candidate_aliases[0]}.{column.name}"

    def _inject_implicit_yardstick_measure_calls(
        self,
        select_scope: exp.Select,
        source_models: dict[str, str],
        default_alias: str | None,
        single_model_scope: bool,
        call_map: dict[str, _YardstickAggregateCall],
        placeholder_names: set[str],
    ) -> exp.Select:
        rewritten = select_scope.copy()
        reserved = {identifier.name.lower() for identifier in rewritten.find_all(exp.Identifier)}

        def next_placeholder() -> str:
            idx = len(call_map)
            while True:
                placeholder = f"__ysagg_{idx}"
                if placeholder not in placeholder_names and placeholder not in reserved:
                    return placeholder
                idx += 1

        def register_implicit_measure_call(argument_sql: str) -> str:
            placeholder = next_placeholder()
            call_map[placeholder] = _YardstickAggregateCall(
                placeholder=placeholder,
                argument_sql=argument_sql,
                modifiers=[],
                include_visible_default=False,
            )
            placeholder_names.add(placeholder)
            return placeholder

        def maybe_replace_column(node: exp.Expression) -> exp.Expression:
            if not isinstance(node, exp.Column):
                return node

            argument_sql = self._resolve_implicit_yardstick_measure_reference(
                node,
                source_models=source_models,
                default_alias=default_alias,
                single_model_scope=single_model_scope,
                placeholder_names=placeholder_names,
            )
            if not argument_sql:
                return node

            placeholder = register_implicit_measure_call(argument_sql)
            return exp.column(placeholder)

        rewritten_projections: list[exp.Expression] = []
        for projection in rewritten.expressions:
            if projection.is_star:
                rewritten_projections.append(projection)
                continue

            if isinstance(projection, exp.Alias):
                projection.set("this", projection.this.transform(maybe_replace_column))
                rewritten_projections.append(projection)
                continue

            if isinstance(projection, exp.Column):
                argument_sql = self._resolve_implicit_yardstick_measure_reference(
                    projection,
                    source_models=source_models,
                    default_alias=default_alias,
                    single_model_scope=single_model_scope,
                    placeholder_names=placeholder_names,
                )
                if argument_sql:
                    placeholder = register_implicit_measure_call(argument_sql)
                    rewritten_projections.append(exp.alias_(exp.column(placeholder), projection.name, quoted=False))
                    continue

            rewritten_projections.append(projection.transform(maybe_replace_column))
        rewritten.set("expressions", rewritten_projections)

        having_clause = rewritten.args.get("having")
        if having_clause:
            having_clause.set("this", having_clause.this.transform(maybe_replace_column))

        order_clause = rewritten.args.get("order")
        if order_clause:
            for order_expr in order_clause.expressions:
                order_expr.set("this", order_expr.this.transform(maybe_replace_column))

        return rewritten

    def _resolve_yardstick_dimension_expression(
        self,
        column: exp.Column,
        source_models: dict[str, str],
        default_alias: str | None,
        placeholder_names: set[str],
    ) -> tuple[exp.Expression, str] | None:
        if not column.name or column.name in placeholder_names:
            return None

        alias_candidates: list[str] = []
        if column.table:
            if column.table not in source_models:
                return None
            alias_candidates = [column.table]
        elif default_alias:
            alias_candidates = [default_alias]
        else:
            alias_candidates = [
                alias
                for alias, model_name in source_models.items()
                if self.graph.get_model(model_name).get_dimension(column.name) is not None
            ]
            if len(alias_candidates) != 1:
                return None

        table_alias = alias_candidates[0]
        model_name = source_models[table_alias]
        model = self.graph.get_model(model_name)
        if self.dialect == "duckdb" and (model.metadata or {}).get("yardstick", {}).get("visible_source_sql"):
            return None
        dimension = model.get_dimension(column.name)
        if not dimension:
            return None

        dimension_sql = dimension.sql_expr.strip()

        # Replace {model} placeholder (used by LookML adapter) with table alias
        dimension_sql = dimension_sql.replace("{model}", table_alias)

        # If the resolved SQL is just the column name (possibly table-qualified),
        # no expansion is needed and the original column reference should be preserved
        if dimension_sql.lower() == column.name.lower():
            return None
        if dimension_sql.lower() == f"{table_alias}.{column.name}".lower():
            return None

        expr = parse_fragment(dimension_sql, self.dialect)
        expr = self._rewrite_tables(
            expr,
            table_mapping={model_name: table_alias},
            default_table=table_alias,
        )
        return expr, column.name

    def _yardstick_view_has_wildcard(self, model: Model) -> bool:
        view_sql = (model.metadata or {}).get("yardstick", {}).get("view_sql")
        return bool(view_sql and any(item.is_star for item in parse_fragment(view_sql, self.dialect).expressions))

    def _is_inline_yardstick_model(self, model_name: str) -> bool:
        return bool((self.graph.get_model(model_name).metadata or {}).get("yardstick", {}).get("inline"))

    def _expand_inline_measure_stars(
        self, select: exp.Select, source_models: dict[str, str], default_alias: str | None
    ) -> exp.Select:
        """List an inline declaration's fields and measures in place of a star."""
        projections = []
        for projection in select.expressions:
            star = projection.this if isinstance(projection, exp.Column) else projection
            alias = projection.table if isinstance(projection, exp.Column) else default_alias
            if not isinstance(star, exp.Star):
                projections.append(projection)
                continue
            names = self._yardstick_source_columns(source_models[alias]) if alias in source_models else None
            if alias in source_models and not self._is_inline_yardstick_model(source_models[alias]):
                projections.append(projection)
                continue
            if names is None or star.args.get("replace") or star.args.get("rename"):
                raise YardstickBindingError("Name the columns to select from an inline AS MEASURE query instead of *")
            excluded = {item.name.lower() for item in star.args.get("except_") or []}
            names = [*names, *(metric.name for metric in self.graph.get_model(source_models[alias]).metrics)]
            projections += [
                exp.column(name, table=alias, quoted=True) for name in names if name.lower() not in excluded
            ]
        select.set("expressions", projections)
        return select

    def _expand_yardstick_stars(
        self,
        select: exp.Select,
        source_models: dict[str, str],
        default_alias: str | None,
        source_columns: Callable[[str], list[str] | None],
    ) -> exp.Select:
        """Infer the caller's grain from public fields, never private membership IDs."""
        if self.dialect != "duckdb":
            return select

        projections = []
        for projection in select.expressions:
            star = projection.this if isinstance(projection, exp.Column) else projection
            if not isinstance(star, exp.Star):
                projections.append(projection)
                continue
            alias = projection.table if isinstance(projection, exp.Column) else default_alias
            if not alias or alias not in source_models or not self._is_yardstick_model(source_models[alias]):
                if not alias and any(
                    (self.graph.get_model(name).metadata or {}).get("yardstick", {}).get("visible_facts")
                    for name in source_models.values()
                ):
                    raise YardstickBindingError("Use qualified stars or explicit fields for a joined measure view")
                projections.append(projection)
                continue
            model = self.graph.get_model(source_models[alias])
            names = source_columns(model.name)
            if names is None or star.args.get("replace") or star.args.get("rename"):
                if model.metadata["yardstick"].get("visible_facts"):
                    raise YardstickBindingError("Cannot resolve measure view star. Select explicit fields.")
                projections.append(projection)
                continue
            excludes = {item.name.lower() for item in star.args.get("except_") or []}
            unknown = excludes - {name.lower() for name in names} - {metric.name.lower() for metric in model.metrics}
            if unknown:
                unknown_name = sorted(unknown)[0]
                raise ValueError(f'Binder Error: Column "{unknown_name}" in EXCLUDE list not found in {alias}')
            visible = [name for name in names if name.lower() not in excludes]
            if not visible:
                raise YardstickBindingError("Measure view star has no visible fields")
            projections.extend(exp.column(name, table=alias, quoted=True) for name in visible)

        select.set("expressions", projections)
        return select

    def _expand_yardstick_dimension_references(
        self,
        select_scope: exp.Select,
        source_models: dict[str, str],
        default_alias: str | None,
        placeholder_names: set[str],
    ) -> exp.Select:
        def replace_columns(node: exp.Expression) -> exp.Expression:
            if not isinstance(node, exp.Column):
                return node

            resolved = self._resolve_yardstick_dimension_expression(
                node,
                source_models=source_models,
                default_alias=default_alias,
                placeholder_names=placeholder_names,
            )
            if not resolved:
                return node
            replacement, _ = resolved
            if not isinstance(replacement, (exp.Column, exp.Paren, exp.Literal)):
                return exp.Paren(this=replacement)
            return replacement

        rewritten = select_scope.copy()
        rewritten_projections: list[exp.Expression] = []
        for projection in rewritten.expressions:
            if projection.is_star:
                rewritten_projections.append(projection)
                continue

            if isinstance(projection, exp.Alias):
                projection.set("this", projection.this.transform(replace_columns))
                rewritten_projections.append(projection)
                continue

            if isinstance(projection, exp.Column):
                resolved = self._resolve_yardstick_dimension_expression(
                    projection,
                    source_models=source_models,
                    default_alias=default_alias,
                    placeholder_names=placeholder_names,
                )
                if resolved:
                    replacement, output_name = resolved
                    rewritten_projections.append(exp.alias_(replacement, output_name))
                    continue

            rewritten_projections.append(projection.transform(replace_columns))

        rewritten.set("expressions", rewritten_projections)

        group_clause = rewritten.args.get("group")
        if group_clause:
            group_clause.set("expressions", [expr.transform(replace_columns) for expr in group_clause.expressions])

        where_clause = rewritten.args.get("where")
        if where_clause:
            where_clause.set("this", where_clause.this.transform(replace_columns))

        having_clause = rewritten.args.get("having")
        if having_clause:
            having_clause.set("this", having_clause.this.transform(replace_columns))

        order_clause = rewritten.args.get("order")
        if order_clause:
            for order_expr in order_clause.expressions:
                order_expr.set("this", order_expr.this.transform(replace_columns))

        return rewritten

    def _resolve_yardstick_measure_call(self, argument_sql: str, source_models: dict[str, str]) -> tuple[str, str, str]:
        """Resolve AGGREGATE(argument) to (model_alias, model_name, measure_name)."""
        try:
            arg_expr = parse_fragment(argument_sql, self.dialect)
        except SqlglotError as e:
            raise ValueError(f"Invalid AGGREGATE argument '{argument_sql}': {e}") from e

        if not isinstance(arg_expr, exp.Column):
            raise ValueError(f"AGGREGATE argument must be a metric/measure reference, got: {argument_sql}")

        measure_name = arg_expr.name
        source_alias = arg_expr.table

        if source_alias:
            matched_alias = next(
                (alias for alias in source_models if alias.lower() == source_alias.lower()),
                None,
            )
            if matched_alias is not None:
                model_name = source_models[matched_alias]
                model_alias = matched_alias
            else:
                matched_model = next(
                    (name for name in self.graph.models if name.lower() == source_alias.lower()),
                    None,
                )
                if matched_model is not None:
                    model_name = matched_model
                    aliases = [alias for alias, model in source_models.items() if model == model_name]
                    if not aliases:
                        raise YardstickBindingError(f"Model '{model_name}' is not present in query FROM/JOIN")
                    model_alias = aliases[0]
                else:
                    raise YardstickBindingError(
                        f"Unknown table/model alias '{source_alias}' in AGGREGATE({argument_sql})"
                    )

            model = self.graph.get_model(model_name)
            if not model.get_metric(measure_name):
                raise YardstickBindingError(f"Measure '{measure_name}' not found in model '{model_name}'")
            return model_alias, model_name, measure_name

        candidates: list[tuple[str, str]] = []
        for alias, model_name in source_models.items():
            model = self.graph.get_model(model_name)
            if model.get_metric(measure_name):
                candidates.append((alias, model_name))

        if not candidates:
            raise YardstickBindingError(f"Could not resolve AGGREGATE({measure_name}) to any model in query scope")
        if len(candidates) > 1:
            candidates_str = ", ".join(f"{alias}.{measure_name}" for alias, _ in candidates)
            raise YardstickBindingError(f"Ambiguous AGGREGATE({measure_name}); use a qualifier: {candidates_str}")

        model_alias, model_name = candidates[0]
        return model_alias, model_name, measure_name

    def _build_yardstick_call_sql(
        self,
        call: _YardstickAggregateCall,
        source_models: dict[str, str],
        group_expressions: list[exp.Expression],
        projection_aliases: dict[str, str],
        outer_where: exp.Where | None,
        default_alias: str | None,
        single_model_scope: bool,
        joined_visibility: YardstickVisibility | None = None,
    ) -> str:
        model_alias, model_name, measure_name = self._resolve_yardstick_measure_call(call.argument_sql, source_models)
        if call.filter_sql is not None and joined_visibility and joined_visibility.joins:
            condition = parse_fragment(call.filter_sql, self.dialect)
            if not call.modifiers:
                # The condition can read any joined relation. It selects matching
                # rows before each contributing fact is counted once.
                scope = self._expand_yardstick_dimension_references(
                    exp.select("1").where(condition), source_models, default_alias, placeholder_names=set()
                )
                outer_where = exp.Where(this=exp.and_(outer_where and outer_where.this, scope.args["where"].this))
                call = replace(call, filter_sql=None)
            elif not joined_visibility.owns(condition, model_alias):
                raise YardstickBindingError(
                    f"FILTER with AT (...) on a joined measure can only read columns of '{model_alias}'"
                )
        return self._build_yardstick_measure_sql(
            model_alias=model_alias,
            model_name=model_name,
            measure_name=measure_name,
            modifiers=call.modifiers,
            include_visible_default=call.include_visible_default,
            source_models=source_models,
            group_expressions=group_expressions,
            projection_aliases=projection_aliases,
            outer_where=outer_where,
            default_alias=default_alias,
            single_model_scope=single_model_scope,
            visiting=set(),
            joined_visibility=joined_visibility,
            decoration=call if call.decorated else None,
        )

    def _build_yardstick_measure_sql(
        self,
        model_alias: str,
        model_name: str,
        measure_name: str,
        modifiers: list[str],
        include_visible_default: bool,
        source_models: dict[str, str],
        group_expressions: list[exp.Expression],
        projection_aliases: dict[str, str],
        outer_where: exp.Where | None,
        default_alias: str | None,
        single_model_scope: bool,
        visiting: set[tuple[str, str]],
        joined_visibility: YardstickVisibility | None = None,
        inline_aggregate: exp.Expression | None = None,
        decoration: _YardstickAggregateCall | None = None,
        facts_predicate: str | None = None,
    ) -> str:
        """Render one measure as a scalar subquery over its source rows.

        ``facts_predicate`` selects source rows directly and replaces the usual
        grouping, visibility and AT context.
        """
        model = self.graph.get_model(model_name)
        measure = model.get_metric(measure_name)
        if not measure:
            raise YardstickBindingError(f"Measure '{measure_name}' not found in model '{model_name}'")

        visit_key = (model_name, measure_name)
        if inline_aggregate is None and visit_key in visiting:
            raise ValueError(f"Circular derived measure reference detected for '{model_name}.{measure_name}'")

        is_derived_formula = measure.type == "derived" or (
            not measure.type and not measure.agg and measure.sql and not sql_has_aggregate(measure.sql, self.dialect)
        )
        if inline_aggregate is None and is_derived_formula and measure.sql:
            visiting.add(visit_key)
            # Replace {model} placeholder (used by LookML adapter) with model alias
            formula_sql, shifts = self._replace_yardstick_aggregate_calls(measure.sql.replace("{model}", model_alias))
            shifted = {call.placeholder: call for call in shifts}
            formula_expr = parse_fragment(formula_sql, self.dialect)
            if shifts and facts_predicate is not None:
                raise YardstickBindingError(
                    f"Measure '{measure_name}' uses AT (...), so it cannot be evaluated over a window frame"
                )

            def replace_measure_refs(node: exp.Expression) -> exp.Expression:
                # A subquery owns its column names. Aggregate leaves read
                # facts at the declaration's grain, before caller fanout.
                if isinstance(node, exp.Query):
                    return node.copy()
                if self._is_yardstick_model(model_name) and (
                    isinstance(node, (exp.AggFunc, exp.Filter, exp.WithinGroup, exp.Window))
                    or isinstance(node, (exp.Anonymous, exp.List))
                    and expression_has_aggregate(node)
                ):
                    return dependency(measure_name, aggregate=node)
                if not isinstance(node, exp.Column):
                    return node
                shift = shifted.get(node.name) if not node.table else None
                reference = parse_fragment(shift.argument_sql, self.dialect) if shift else node
                if reference.table and reference.table not in {model_alias, model_name}:
                    return node
                ref_name = reference.name
                if ref_name == measure_name and not shift:
                    return node
                if not model.get_metric(ref_name):
                    if shift:
                        raise YardstickBindingError(f"Measure '{ref_name}' not found in model '{model_name}'")
                    return node
                return dependency(ref_name, shift)

            def dependency(
                ref_name: str, shift: _YardstickAggregateCall | None = None, aggregate: exp.Expression | None = None
            ) -> exp.Expression:
                dep_sql = self._build_yardstick_measure_sql(
                    model_alias=model_alias,
                    model_name=model_name,
                    measure_name=ref_name,
                    # The caller wraps the declaration's AT chain. The modifier
                    # renderer applies the outermost context first.
                    modifiers=[*shift.modifiers, *modifiers] if shift else modifiers,
                    include_visible_default=include_visible_default,
                    source_models=source_models,
                    group_expressions=group_expressions,
                    projection_aliases=projection_aliases,
                    outer_where=outer_where,
                    default_alias=default_alias,
                    single_model_scope=single_model_scope,
                    visiting=visiting.copy(),
                    joined_visibility=joined_visibility,
                    inline_aggregate=aggregate,
                    decoration=decoration,
                    facts_predicate=facts_predicate,
                )
                return parse_fragment(dep_sql, self.dialect)

            rewritten_formula = formula_expr.transform(replace_measure_refs)
            return f"({rewritten_formula.sql(dialect=self.dialect)})"

        if inline_aggregate is None:
            agg_expr = self._build_yardstick_aggregation_expr(
                measure=measure,
                model_alias=model_alias,
                model_name=model_name,
            )
        else:
            agg_expr = self._rewrite_yardstick_measure_expression(
                inline_aggregate.sql(dialect=self.dialect), model_alias, model_name, "_inner"
            )

        call_predicates: list[str] = []
        if decoration is not None:
            agg_expr, call_predicates = self._decorate_yardstick_aggregation(
                agg_expr, decoration, model_alias, model_name
            )

        is_window_measure = (
            bool(inline_aggregate.find(exp.Window))
            if inline_aggregate is not None
            else bool(measure.sql and not measure.agg and self._is_window_measure_expression(measure.sql))
        )
        if facts_predicate is not None:
            if is_window_measure:
                raise YardstickBindingError(f"Window measure '{measure_name}' cannot be evaluated over another window")
            predicates = [facts_predicate, *self._yardstick_measure_filters(measure, model_alias, model_name)]
            facts_sql = model.metadata["yardstick"]["fact_source_sql"]
            return f"(SELECT {agg_expr} FROM ({facts_sql}) AS _inner WHERE {' AND '.join(predicates)})"

        context_dimensions = (
            joined_visibility.dimensions(model_alias, group_expressions)
            if joined_visibility
            else self._build_yardstick_context_dimensions(
                group_expressions=group_expressions,
                model_alias=model_alias,
                model_name=model_name,
                default_alias=default_alias,
                source_models=source_models,
                projection_aliases=projection_aliases,
                single_model_scope=single_model_scope,
            )
        )
        (
            active_dimensions,
            where_modifier_predicates,
            set_modifier_predicates,
        ) = self._apply_yardstick_modifiers(
            measure_name=measure_name,
            modifiers=modifiers,
            context_dimensions=context_dimensions,
            source_models=source_models,
            model_alias=model_alias,
            model_name=model_name,
            default_alias=default_alias,
            single_model=single_model_scope,
            include_visible_default=include_visible_default,
            outer_where=outer_where,
            joined_visibility=joined_visibility,
        )

        correlation_predicates: list[str] = []
        for dim in active_dimensions:
            equality = f"({dim['inner_sql']}) IS NOT DISTINCT FROM ({dim['outer_sql']})"
            if grouping_sql := dim.get("grouping_sql"):
                equality = f"(GROUPING({grouping_sql}) = 1 OR ({equality}))"
            correlation_predicates.append(equality)

        base_predicates = [*where_modifier_predicates, *call_predicates]

        for measure_filter in measure.filters or []:
            # Replace {model} placeholder (used by LookML adapter) with inner alias
            _filter_sql = measure_filter.replace("{model}", "_inner")
            filter_expr = parse_fragment(_filter_sql, self.dialect)
            if default_alias and single_model_scope:
                filter_expr = self._qualify_unaliased_columns(filter_expr, default_alias)
            filter_expr = self._rewrite_tables(
                filter_expr,
                table_mapping={model_alias: "_inner", model_name: "_inner"},
                default_table="_inner" if single_model_scope else None,
            )
            base_predicates.append(exp.Paren(this=filter_expr).sql(dialect=self.dialect))

        predicates = list(base_predicates) + list(set_modifier_predicates) + list(correlation_predicates)
        where_clause = f" WHERE {' AND '.join(predicates)}" if predicates else ""
        source_sql = f"({model.sql})" if model.sql else model.table
        if joined_visibility and joined_visibility.projected(model_alias):
            source_sql = f"({model.metadata['yardstick']['fact_source_sql']})"

        if is_window_measure:
            pre_where_clause = f" WHERE {' AND '.join(base_predicates)}" if base_predicates else ""
            post_predicates = list(set_modifier_predicates) + list(correlation_predicates)
            post_where_clause = f" WHERE {' AND '.join(post_predicates)}" if post_predicates else ""
            window_value_subquery = (
                f"SELECT _inner.*, {agg_expr} AS __ys_window_value FROM {source_sql} AS _inner{pre_where_clause}"
            )
            escaped_measure_name = measure_name.replace("'", "''")
            return (
                "(SELECT CASE "
                "WHEN COUNT(*) = 0 THEN NULL "
                "WHEN COUNT(DISTINCT __ys_window_value) + MAX(CASE WHEN __ys_window_value IS NULL THEN 1 ELSE 0 END) = 1 "
                "THEN MIN(__ys_window_value) "
                f"ELSE error('Window measure {escaped_measure_name} returned multiple values for the evaluation context') END "
                f"FROM ({window_value_subquery}) AS _inner{post_where_clause})"
            )

        return f"(SELECT {agg_expr} FROM {source_sql} AS _inner{where_clause})"

    def _yardstick_measure_filters(self, measure, model_alias: str, model_name: str) -> list[str]:
        """Bind a measure's declared FILTER conditions to its source rows."""
        predicates = []
        for measure_filter in measure.filters or []:
            condition = parse_fragment(measure_filter.replace("{model}", "_inner"), self.dialect)
            condition = self._rewrite_tables(condition, {model_alias: "_inner", model_name: "_inner"}, "_inner")
            predicates.append(exp.Paren(this=condition).sql(dialect=self.dialect))
        return predicates

    def _decorate_yardstick_aggregation(
        self, aggregation_sql: str, call: _YardstickAggregateCall, model_alias: str, model_name: str
    ) -> tuple[str, list[str]]:
        """Return the decorated aggregation and the predicates its source rows must satisfy."""
        from sqlctx.sql.yardstick_decorations import bind_source_columns, decorate_aggregates

        model = self.graph.get_model(model_name)

        def resolve(column: exp.Column) -> exp.Expression:
            dimension = model.get_dimension(column.name)
            if dimension is None:
                return exp.column(column.this.copy(), table="_inner")
            definition = parse_fragment(dimension.sql_expr.replace("{model}", "_inner"), self.dialect)
            if expression_has_aggregate(definition) or definition.find(exp.Window):
                raise YardstickBindingError(
                    f"AGGREGATE decorations cannot read '{column.name}' because it is computed from several source rows"
                )
            definition = self._rewrite_tables(definition, {model_alias: "_inner", model_name: "_inner"}, "_inner")
            return exp.Paren(this=definition) if isinstance(definition, exp.Binary) else definition

        def bind(expression: exp.Expression) -> exp.Expression:
            return bind_source_columns(expression, {model_alias.lower(), model_name.lower()}, resolve)

        predicates = []
        if call.filter_sql is not None:
            condition = parse_fragment(call.filter_sql, self.dialect)
            if expression_has_aggregate(condition):
                raise YardstickBindingError("AGGREGATE FILTER conditions cannot contain aggregate functions")
            predicates.append(exp.Paren(this=bind(condition)).sql(dialect=self.dialect))
        order = []
        if call.order_sql is not None:
            order = parse_fragment(f"SELECT 1 ORDER BY {call.order_sql}", self.dialect).args["order"].expressions
        decorated = decorate_aggregates(
            parse_fragment(aggregation_sql, self.dialect), distinct=call.distinct, order=[bind(item) for item in order]
        )
        return decorated.sql(dialect=self.dialect), predicates

    def _build_yardstick_aggregation_expr(self, measure, model_alias: str, model_name: str) -> str:
        if measure.agg:
            agg = measure.agg.lower()
            if agg == "count":
                if not measure.sql or measure.sql == "*":
                    return "COUNT(*)"
                count_expr = self._rewrite_yardstick_measure_expression(
                    measure.sql, model_alias=model_alias, model_name=model_name, target_alias="_inner"
                )
                return f"COUNT({count_expr})"

            expr_sql = self._rewrite_yardstick_measure_expression(
                measure.sql_expr, model_alias=model_alias, model_name=model_name, target_alias="_inner"
            )

            if agg == "count_distinct":
                return f"COUNT(DISTINCT {expr_sql})"

            agg_map = {
                "sum": "SUM",
                "avg": "AVG",
                "min": "MIN",
                "max": "MAX",
                "median": "MEDIAN",
                "stddev": "STDDEV",
                "stddev_pop": "STDDEV_POP",
                "variance": "VARIANCE",
                "variance_pop": "VAR_POP",
            }
            if agg not in agg_map:
                raise ValueError(f"Unsupported Yardstick aggregation '{measure.agg}'")
            return f"{agg_map[agg]}({expr_sql})"

        if measure.sql:
            return self._rewrite_yardstick_measure_expression(
                measure.sql, model_alias=model_alias, model_name=model_name, target_alias="_inner"
            )

        raise ValueError(f"Measure '{measure.name}' cannot be aggregated")

    def _rewrite_yardstick_measure_expression(
        self, sql_expr: str, model_alias: str, model_name: str, target_alias: str
    ) -> str:
        # Replace {model} placeholder (used by LookML adapter) with target alias
        sql_expr = sql_expr.replace("{model}", target_alias)
        parsed = parse_fragment(sql_expr, self.dialect)
        parsed = self._rewrite_tables(
            parsed,
            table_mapping={
                model_alias: target_alias,
                model_name: target_alias,
                f"{model_name}_cte": target_alias,
            },
            default_table=target_alias,
        )
        return parsed.sql(dialect=self.dialect)

    def _is_window_measure_expression(self, sql_expr: str) -> bool:
        # Strip {model} placeholder to avoid parse errors
        parsed = parse_fragment(sql_expr.replace("{model}", "__model"), self.dialect)
        return any(isinstance(node, exp.Window) for node in parsed.walk())

    def _build_yardstick_context_dimensions(
        self,
        group_expressions: list[exp.Expression],
        model_alias: str,
        model_name: str,
        default_alias: str | None,
        source_models: dict[str, str],
        projection_aliases: dict[str, str],
        single_model_scope: bool,
    ) -> list[dict[str, str]]:
        context_dimensions: list[dict[str, str]] = []
        model = self.graph.get_model(model_name)
        seen_signatures: set[tuple[str, str]] = set()

        for raw_group_expr in group_expressions:
            expanded_group_expressions = self._expand_group_expression_for_yardstick_context(raw_group_expr)
            for group_expr, optional in expanded_group_expressions:
                outer_base_expr = group_expr.copy()
                expr_obj = group_expr.copy()
                if default_alias and single_model_scope:
                    expr_obj = self._qualify_unaliased_columns(expr_obj, default_alias)

                columns = list(expr_obj.find_all(exp.Column))
                if not columns:
                    continue

                inner_base_expr = expr_obj.copy()
                tables = {column.table for column in columns if column.table}
                if tables and not tables.issubset({model_alias, model_name}):
                    # Multi-fact join case: if grouped by another alias's same-named dimensions,
                    # map those columns onto this model alias so each measure correlates correctly.
                    if not all(model.get_dimension(column.name) for column in columns):
                        continue
                    for column in inner_base_expr.find_all(exp.Column):
                        column.set("table", exp.to_identifier(model_alias))
                if not tables and not single_model_scope:
                    continue

                outer_expr = self._rewrite_tables(outer_base_expr, table_mapping={model_name: model_alias})
                inner_expr = self._rewrite_tables(
                    inner_base_expr,
                    table_mapping={model_alias: "_inner", model_name: "_inner"},
                    default_table="_inner" if single_model_scope else None,
                )
                signature = self._expr_signature_without_tables(inner_base_expr)
                outer_sql = outer_expr.sql(dialect=self.dialect)
                # GROUPING distinguishes a subtotal (dimension omitted) from
                # a detail row with a real NULL grouping key.
                grouping_sql = outer_sql if optional else ""
                context_key = (signature, grouping_sql)
                if context_key in seen_signatures:
                    continue
                seen_signatures.add(context_key)

                # Never correlate via a bare SELECT alias (fails on PostgreSQL
                # and when a measure precedes the aliased dimension in DuckDB).
                if self.dialect == "duckdb" and not isinstance(outer_expr, exp.Column):
                    outer_sql = f"ANY_VALUE({outer_sql})"

                context_dimensions.append(
                    {
                        "signature": signature,
                        "outer_sql": outer_sql,
                        "inner_sql": inner_expr.sql(dialect=self.dialect),
                        "grouping_sql": grouping_sql,
                    }
                )

        return context_dimensions

    def _expand_group_expression_for_yardstick_context(
        self, group_expr: exp.Expression, optional: bool = False
    ) -> list[tuple[exp.Expression, bool]]:
        if isinstance(group_expr, (exp.Rollup, exp.Cube, exp.GroupingSets)):
            return [
                item
                for child in group_expr.expressions
                for item in self._expand_group_expression_for_yardstick_context(child, optional=True)
            ]
        if isinstance(group_expr, exp.Tuple):
            return [
                item
                for child in group_expr.expressions
                for item in self._expand_group_expression_for_yardstick_context(child, optional)
            ]
        if isinstance(group_expr, exp.Paren):
            return self._expand_group_expression_for_yardstick_context(group_expr.this, optional)
        return [(group_expr, optional)]

    def _split_set_modifier(self, modifier_sql: str) -> tuple[str, str]:
        tokens = sqlglot.tokenize(modifier_sql, read=self.dialect)
        if not tokens or tokens[0].text.upper() != "SET":
            raise ValueError(f"Invalid SET modifier: {modifier_sql}")

        depth = 0
        eq_token = None
        for token in tokens[1:]:
            if token.token_type == TokenType.L_PAREN:
                depth += 1
            elif token.token_type == TokenType.R_PAREN:
                depth -= 1
            elif token.token_type == TokenType.EQ and depth == 0:
                eq_token = token
                break

        if not eq_token:
            raise ValueError(f"SET modifier must contain '=': {modifier_sql}")

        left_sql = modifier_sql[tokens[0].end + 1 : eq_token.start].strip()
        right_sql = modifier_sql[eq_token.end + 1 :].strip()
        return left_sql, right_sql

    def _split_compound_yardstick_modifier(self, modifier_sql: str) -> list[str]:
        tokens = sqlglot.tokenize(modifier_sql, read=self.dialect)
        if not tokens:
            return []

        modifier_heads = {TokenType.ALL, TokenType.SET, TokenType.WHERE}
        split_indexes = [0]
        depth = 0

        for idx, token in enumerate(tokens):
            if token.token_type == TokenType.L_PAREN:
                depth += 1
            elif token.token_type == TokenType.R_PAREN:
                depth -= 1

            if idx == 0 or depth != 0:
                continue

            if token.token_type in modifier_heads or (
                token.token_type == TokenType.VAR and token.text.upper() == "VISIBLE"
            ):
                split_indexes.append(idx)

        parts: list[str] = []
        for i, start_idx in enumerate(split_indexes):
            end_idx = split_indexes[i + 1] - 1 if i + 1 < len(split_indexes) else len(tokens) - 1
            start_pos = tokens[start_idx].start
            end_pos = tokens[end_idx].end + 1
            part = modifier_sql[start_pos:end_pos].strip()
            if part:
                parts.append(part)

        return parts

    def _split_all_modifier_targets(self, modifier_sql: str) -> list[str]:
        """Split `ALL` modifier targets, supporting single-clause multi-dimension syntax."""
        tokens = sqlglot.tokenize(modifier_sql, read=self.dialect)
        if not tokens or tokens[0].text.upper() != "ALL":
            return []
        if len(tokens) == 1:
            return []

        raw_targets = modifier_sql[tokens[1].start :].strip()

        # For complex arithmetic/boolean expressions, keep legacy single-expression behavior.
        unsafe_top_level_ops = {"+", "-", "*", "/", "%", "AND", "OR", "=", "<>", "!=", "<", ">", "<=", ">="}
        depth = 0
        for token in tokens[1:]:
            if token.token_type == TokenType.L_PAREN:
                depth += 1
                continue
            if token.token_type == TokenType.R_PAREN:
                depth -= 1
                continue
            if depth == 0 and token.text.upper() in unsafe_top_level_ops:
                return [raw_targets]

        targets: list[str] = []
        idx = 1
        while idx < len(tokens):
            if tokens[idx].token_type == TokenType.COMMA:
                idx += 1
                continue

            start_idx = idx
            if idx + 1 < len(tokens) and tokens[idx + 1].token_type == TokenType.L_PAREN:
                # Function-style dimension (e.g., MONTH(order_date)).
                depth = 0
                idx += 1
                while idx < len(tokens):
                    if tokens[idx].token_type == TokenType.L_PAREN:
                        depth += 1
                    elif tokens[idx].token_type == TokenType.R_PAREN:
                        depth -= 1
                        if depth == 0:
                            idx += 1
                            break
                    idx += 1
                if depth != 0:
                    return [raw_targets]
            else:
                # Identifier-style dimension, optionally qualified (table.column).
                idx += 1
                while idx + 1 < len(tokens) and tokens[idx].token_type == TokenType.DOT:
                    idx += 2

            end_idx = idx - 1
            target_sql = modifier_sql[tokens[start_idx].start : tokens[end_idx].end + 1].strip()
            if target_sql:
                targets.append(target_sql)

            if idx < len(tokens) and tokens[idx].token_type != TokenType.COMMA:
                next_text = tokens[idx].text
                # Allow space-separated target lists when next token looks like an expression start.
                if not (next_text[:1].isalpha() or next_text[:1] in {"_", '"', "`"}):
                    return [raw_targets]

        return targets or [raw_targets]

    def _yardstick_conjuncts(self, expression: exp.Expression) -> list[exp.Expression]:
        while isinstance(expression, exp.Paren):
            expression = expression.this
        if isinstance(expression, exp.And):
            return self._yardstick_conjuncts(expression.this) + self._yardstick_conjuncts(expression.expression)
        return [expression]

    def _is_repeatable_yardstick_filter(self, expression: exp.Expression) -> bool:
        # The semantic graph cannot prove stability for SQL functions or subqueries.
        if isinstance(expression, (exp.Column, exp.Literal, exp.Null, exp.Boolean)):
            return True
        if isinstance(expression, (exp.Paren, exp.Not)):
            return self._is_repeatable_yardstick_filter(expression.this)
        if isinstance(
            expression,
            (
                exp.And,
                exp.Or,
                exp.EQ,
                exp.NEQ,
                exp.LT,
                exp.LTE,
                exp.GT,
                exp.GTE,
                exp.NullSafeEQ,
                exp.NullSafeNEQ,
                exp.Is,
            ),
        ):
            return self._is_repeatable_yardstick_filter(expression.this) and self._is_repeatable_yardstick_filter(
                expression.expression
            )
        return False

    def _factor_yardstick_filter(self, expression: exp.Expression, negated: bool = False) -> exp.Expression:
        """Push NOT through known predicates and factor shared OR conjuncts without distributing."""
        expression = expression.unnest()
        if isinstance(expression, exp.Not):
            return self._factor_yardstick_filter(expression.this, not negated)
        if not isinstance(expression, (exp.And, exp.Or)):
            return exp.not_(expression) if negated else expression

        left = self._factor_yardstick_filter(expression.this, negated)
        right = self._factor_yardstick_filter(expression.expression, negated)
        if isinstance(expression, exp.And) != negated:
            return exp.and_(left, right)

        left_terms = self._yardstick_conjuncts(left)
        right_terms = self._yardstick_conjuncts(right)
        shared = set(left_terms).intersection(right_terms)
        if not shared:
            return exp.or_(left, right)
        common = exp.and_(*(term for term in left_terms if term in shared))
        left_terms = [term for term in left_terms if term not in shared]
        right_terms = [term for term in right_terms if term not in shared]
        if not left_terms or not right_terms:
            # C OR (C AND P) = C, including when C or P is UNKNOWN.
            return common
        return exp.and_(common, exp.or_(exp.and_(*left_terms), exp.and_(*right_terms)))

    def _rewrite_current_keyword(
        self,
        sql_expr: str,
        capture: Callable[[exp.Expression], str] | None = None,
        source_aliases: set[str] | None = None,
    ) -> str:
        """Replace CURRENT references with their effective context values."""
        tokens = sqlglot.tokenize(sql_expr, read=self.dialect)
        if not tokens:
            return sql_expr

        parts: list[str] = []
        cursor = 0
        i = 0
        while i + 1 < len(tokens):
            token = tokens[i]
            following = tokens[i + 1].token_type
            if token.token_type == TokenType.L_PAREN and following in {
                TokenType.SELECT,
                TokenType.WITH,
                TokenType.FROM,
                TokenType.VALUES,
            }:
                # A nested query can define its own current column or macro.
                depth = 1
                i += 1
                while i < len(tokens) and depth:
                    if tokens[i].token_type == TokenType.L_PAREN:
                        depth += 1
                    elif tokens[i].token_type == TokenType.R_PAREN:
                        depth -= 1
                    i += 1
                continue
            prev_type = tokens[i - 1].token_type if i > 0 else None
            if prev_type == TokenType.DOT:
                i += 1
                continue
            quoted_call = token.token_type == TokenType.IDENTIFIER and following == TokenType.L_PAREN
            if token.text.upper() != "CURRENT" or (token.token_type != TokenType.VAR and not quoted_call):
                i += 1
                continue
            if following not in (TokenType.L_PAREN, TokenType.VAR, TokenType.IDENTIFIER) and (
                following is None
                or following
                in {
                    TokenType.EQ,
                    TokenType.NEQ,
                    TokenType.GT,
                    TokenType.GTE,
                    TokenType.LT,
                    TokenType.LTE,
                    TokenType.NULLSAFE_EQ,
                    TokenType.PLUS,
                    TokenType.DASH,
                    TokenType.STAR,
                    TokenType.SLASH,
                    TokenType.MOD,
                    TokenType.DPIPE,
                    TokenType.DCOLON,
                    TokenType.COMMA,
                    TokenType.R_PAREN,
                    TokenType.SEMICOLON,
                    TokenType.AND,
                    TokenType.OR,
                    TokenType.IS,
                    TokenType.IN,
                    TokenType.NOT,
                    TokenType.LIKE,
                    TokenType.ILIKE,
                    TokenType.BETWEEN,
                    TokenType.ALIAS,
                    TokenType.FROM,
                    TokenType.WHERE,
                    TokenType.GROUP_BY,
                    TokenType.HAVING,
                    TokenType.ORDER_BY,
                    TokenType.LIMIT,
                    TokenType.OFFSET,
                    TokenType.WHEN,
                    TokenType.THEN,
                    TokenType.ELSE,
                    TokenType.END,
                    TokenType.DOT,
                    TokenType.R_BRACKET,
                }
            ):
                i += 1
                continue

            start_idx = i + 1
            end_idx = start_idx
            parenthesized = tokens[start_idx].token_type == TokenType.L_PAREN

            if parenthesized or (start_idx + 1 < len(tokens) and tokens[start_idx + 1].token_type == TokenType.L_PAREN):
                depth = 0
                j = start_idx if parenthesized else start_idx + 1
                while j < len(tokens):
                    if tokens[j].token_type == TokenType.L_PAREN:
                        depth += 1
                    elif tokens[j].token_type == TokenType.R_PAREN:
                        depth -= 1
                        if depth == 0:
                            end_idx = j
                            break
                    j += 1
            else:
                end_idx = start_idx
                while end_idx + 2 < len(tokens) and tokens[end_idx + 1].token_type == TokenType.DOT:
                    end_idx += 2

            target_sql = (
                sql_expr[tokens[start_idx].end + 1 : tokens[end_idx].start]
                if parenthesized
                else sql_expr[tokens[start_idx].start : tokens[end_idx].end + 1]
            ).strip()

            replacement = "NULL"
            try:
                target_expr = parse_fragment(target_sql, self.dialect)
                if capture and (
                    source_aliases is None
                    or all(not c.table or c.table.lower() in source_aliases for c in target_expr.find_all(exp.Column))
                ):
                    replacement = f"({capture(target_expr)})"
            except SqlglotError:
                replacement = "NULL"

            parts.extend([sql_expr[cursor : token.start], replacement])
            cursor = tokens[end_idx].end + 1
            i = end_idx + 1

        parts.append(sql_expr[cursor:])
        return "".join(parts)

    def _apply_yardstick_modifiers(
        self,
        measure_name: str,
        modifiers: list[str],
        context_dimensions: list[dict[str, str]],
        source_models: dict[str, str],
        model_alias: str,
        model_name: str,
        default_alias: str | None,
        single_model: bool,
        include_visible_default: bool,
        outer_where: exp.Where | None,
        joined_visibility: YardstickVisibility | None = None,
    ) -> tuple[list[dict[str, str]], list[str], list[str]]:
        # Compound modifiers run in written order; a later AT wraps the
        # preceding clause and transforms its input context first.
        expanded_modifiers = [
            part for clause in reversed(modifiers) for part in self._split_compound_yardstick_modifier(clause)
        ]
        if not expanded_modifiers and include_visible_default:
            expanded_modifiers = ["VISIBLE"]

        active_dimensions = list(context_dimensions)
        filters: list[_YardstickContextFilter] = []
        set_predicates: dict[str, exp.Expression] = {}
        set_errors: dict[str, str] = {}
        source_aliases = {model_alias.lower(), model_name.lower(), "_inner"}

        def signature_for_source(expression: exp.Expression) -> str | None:
            columns = self._columns_without_nested_scopes(expression)
            if columns and all(not c.table or c.table.lower() in source_aliases for c in columns):
                return self._expr_signature_without_tables(expression)
            return None

        def resolve_dimension(
            expression: exp.Expression, *, outer_target: str | None = None, bindings: dict[str, str] | None = None
        ) -> exp.Expression:
            def resolve(node: exp.Expression) -> exp.Expression:
                if isinstance(node, (exp.Query, exp.Values)):
                    return node.copy()
                if isinstance(node, exp.Column):
                    if bindings and node.name in bindings:
                        return node
                    replacement = self._resolve_yardstick_dimension_expression(
                        node, source_models, default_alias, placeholder_names=set()
                    )
                    if replacement:
                        expr = replacement[0]
                        return (
                            exp.Paren(this=expr) if not isinstance(expr, (exp.Column, exp.Paren, exp.Literal)) else expr
                        )
                    if outer_target is not None:
                        if node.table == model_name:
                            node.set("table", exp.to_identifier(model_alias))
                        elif not node.table:
                            if default_alias and single_model:
                                node.set("table", exp.to_identifier(model_alias))
                            elif joined_visibility is not None:
                                owner = joined_visibility._owner(node)
                                if owner:
                                    node.set(
                                        "table",
                                        exp.to_identifier(model_alias if owner == model_alias.lower() else owner),
                                    )
                                elif (
                                    signature_for_source(node) == outer_target
                                    or node.name.lower() in joined_visibility.merged_keys
                                    or self.graph.get_model(model_name).get_dimension(node.name) is not None
                                    or self._yardstick_view_has_wildcard(self.graph.get_model(model_name))
                                ):
                                    node.set("table", exp.to_identifier(model_alias))
                return node

            return expression.transform(resolve)

        def inner_dimension(expression: exp.Expression) -> exp.Expression:
            return self._rewrite_tables(
                expression,
                table_mapping={model_alias: "_inner", model_name: "_inner"},
                default_table="_inner" if single_model or joined_visibility is not None else None,
            )

        initial_where = outer_where
        invalidated: set[str] = set()

        def current_value(target: exp.Expression) -> str:
            from sqlctx.sql.yardstick_current import current_value_sql

            dimension = resolve_dimension(parse_context(target.sql(dialect=self.dialect)))
            signature = self._expr_signature_without_tables(dimension)
            grouping = None
            for dim in active_dimensions:
                if dim["signature"] == signature:
                    grouping = dim["outer_sql"]
                    # A projected expression uses ANY_VALUE for correlation.
                    # On a subtotal it would return an arbitrary detail key.
                    if optional := dim.get("grouping_sql"):
                        grouping = f"CASE WHEN GROUPING({optional}) = 0 THEN {grouping} END"
                    break
            applicable = [term for term in filters if signature not in term.excluded_dimensions]
            predicates = [
                (part, term.bindings) for term in applicable for part in self._yardstick_conjuncts(term.predicate)
            ]
            if (
                initial_where is not None
                and signature not in invalidated
                and grouping is None
                and not any(term.visible for term in applicable)
            ):
                predicates.extend((part, {}) for part in self._yardstick_conjuncts(initial_where.this))
            collation = None
            if isinstance(dimension, exp.Column) and joined_visibility and joined_visibility.projected(model_alias):
                declared = self.graph.get_model(model_name).get_dimension(dimension.name)
                if declared and declared.sql:
                    definition = parse_fragment(declared.sql, self.dialect)
                    if isinstance(definition, exp.Collate):
                        collation = definition.expression.sql(dialect=self.dialect)
            return current_value_sql(
                dialect=self.dialect,
                dimension=inner_dimension(dimension),
                matches=lambda node: signature_for_source(node) == signature,
                predicates=predicates,
                restore=restore_current,
                grouping=grouping,
                assignment=set_predicates.get(signature),
                collation=collation,
            )

        next_current = 0

        def parse_context(sql: str) -> exp.Expression:
            root = exp.Paren(this=parse_fragment(sql, self.dialect))
            if self.dialect == "duckdb":
                for column in self._columns_without_nested_scopes(root):
                    if (field := self._struct_field(column, source_models)) is not None:
                        column.replace(field)
            return root.this.pop()

        def parse_with_current(sql: str) -> tuple[exp.Expression, dict[str, str]]:
            if "CURRENT" not in sql.upper():
                return parse_context(sql), {}
            bindings = {}

            def capture(target: exp.Expression) -> str:
                nonlocal next_current
                marker = f"__yardstick_at_current_{next_current}"
                next_current += 1
                while marker.lower() in sql.lower():
                    marker = f"__yardstick_at_current_{next_current}"
                    next_current += 1
                bindings[marker] = current_value(target)
                return marker

            return parse_context(self._rewrite_current_keyword(sql, capture, source_aliases)), bindings

        def restore_current(expression: exp.Expression, bindings: dict[str, str]) -> exp.Expression:
            def restore(node: exp.Expression) -> exp.Expression:
                if isinstance(node, exp.Column) and node.name in bindings:
                    return exp.Paren(this=parse_fragment(bindings[node.name], self.dialect))
                return node

            return expression.transform(restore)

        def clear_context() -> None:
            nonlocal initial_where
            active_dimensions.clear()
            filters.clear()
            set_predicates.clear()
            set_errors.clear()
            initial_where = None

        def remove_dimension(target: str) -> None:
            active_dimensions[:] = [dim for dim in active_dimensions if dim["signature"] != target]
            set_predicates.pop(target, None)
            set_errors.pop(target, None)
            invalidated.add(target)
            for term in filters:
                term.excluded_dimensions.add(target)

        def project_filter(term: _YardstickContextFilter) -> list[exp.Expression]:
            if not term.excluded_dimensions:
                return [term.predicate]

            def dependencies(expression: exp.Expression) -> tuple[bool, bool]:
                removed, other = False, False

                def prune(node: exp.Expression) -> bool:
                    nonlocal removed, other
                    if isinstance(node, (exp.Select, exp.Subquery)):
                        other = True
                        return True
                    if signature_for_source(node) in term.excluded_dimensions:
                        removed = True
                        return True
                    if isinstance(node, exp.Column) and node.name not in term.bindings:
                        other = True
                    return False

                for _ in expression.walk(prune=prune):
                    pass
                return removed, other

            retained = []
            for conjunct in self._yardstick_conjuncts(term.predicate):
                removed, _ = dependencies(conjunct)
                if not removed:
                    retained.append(conjunct)
                    continue
                if conjunct.find(exp.And, exp.Or):
                    if not self._is_repeatable_yardstick_filter(conjunct):
                        raise YardstickBindingError(
                            "AT dimension replacement cannot safely normalize a volatile or unproven predicate; "
                            "use an explicit AT WHERE predicate"
                        )
                    conjunct = self._factor_yardstick_filter(conjunct)

                for part in self._yardstick_conjuncts(conjunct):
                    removed, other = dependencies(part)
                    if removed and other:
                        raise YardstickBindingError(
                            "AT dimension replacement cannot separate a mixed "
                            f"{'VISIBLE' if term.visible else 'WHERE'} predicate; use an explicit AT WHERE predicate"
                        )
                    if not removed:
                        retained.append(part)
            return retained

        for modifier in expanded_modifiers:
            tokens = sqlglot.tokenize(modifier, read=self.dialect)
            if not tokens:
                continue
            modifier_type = tokens[0].text.upper()
            if modifier_type == "ALL":
                if len(tokens) == 1:
                    clear_context()
                else:
                    for target_sql in self._split_all_modifier_targets(modifier):
                        target = resolve_dimension(parse_context(target_sql))
                        remove_dimension(self._expr_signature_without_tables(target))
                continue

            if modifier_type == "VISIBLE":
                if outer_where is not None:
                    filters.append(_YardstickContextFilter(outer_where.this, visible=True))
                elif joined_visibility is not None:
                    filters.append(_YardstickContextFilter(exp.true(), visible=True))
                continue

            if modifier_type == "WHERE":
                condition, bindings = parse_with_current(modifier[tokens[0].end + 1 :].strip())
                clear_context()
                filters.append(_YardstickContextFilter(condition, visible=False, bindings=bindings))
                continue

            if modifier_type != "SET":
                raise ValueError(f"Unsupported AT modifier: {modifier}")

            try:
                left_sql, right_sql = self._split_set_modifier(modifier)
            except ValueError:
                predicate, bindings = parse_with_current(modifier[tokens[0].end + 1 :].strip())
                if not isinstance(predicate, exp.In):
                    raise ValueError(f"Unsupported SET modifier: {modifier}") from None
                predicate.set("this", resolve_dimension(predicate.this))
                target = self._expr_signature_without_tables(predicate.this)
                remove_dimension(target)
                predicate.set("this", inner_dimension(predicate.this))
                predicate.set(
                    "expressions",
                    [
                        resolve_dimension(value, outer_target=target, bindings=bindings)
                        for value in predicate.expressions
                    ],
                )
                set_predicates[target] = restore_current(predicate, bindings)
                continue

            left_expr = parse_context(left_sql)
            resolved_left = resolve_dimension(left_expr)
            target = self._expr_signature_without_tables(resolved_left)
            error = None
            if isinstance(left_expr, exp.Column):
                # Plain SET self-references use the outer grouping, even
                # after ALL removed that dimension from the measure context.
                direct_value = parse_fragment(self._rewrite_current_keyword(right_sql), self.dialect)
                if (
                    not isinstance(direct_value, (exp.Query, exp.Values))
                    and any(
                        self._expr_signature_without_tables(resolve_dimension(column)) == target
                        for column in self._columns_without_nested_scopes(direct_value)
                    )
                    and not any(dim["signature"] == target for dim in context_dimensions)
                ):
                    error = (
                        f"AT (SET {left_sql} = {right_sql}) references {left_expr.name}, "
                        f"but the query does not group by {left_expr.name}. "
                        f"Add {left_expr.name} to SELECT/GROUP BY or use a constant SET value."
                    )
            right_expr, bindings = parse_with_current(right_sql)
            left_inner = inner_dimension(resolved_left)
            right_outer = resolve_dimension(right_expr, outer_target=target, bindings=bindings)
            right_outer = restore_current(right_outer, bindings)
            remove_dimension(target)
            if error is not None:
                set_errors[target] = error
            set_predicates[target] = exp.NullSafeEQ(this=left_inner, expression=right_outer)

        if set_errors:
            raise YardstickBindingError(next(iter(set_errors.values())))

        where_predicates = []
        include_visible = False
        membership_applied = False
        projected_source = joined_visibility is not None and joined_visibility.projected(model_alias)
        projected_predicates = []
        retained_filters = []
        for term in filters:
            retained = project_filter(term)
            retained_filters.extend(retained)
            if term.visible and (not term.excluded_dimensions or retained == self._yardstick_conjuncts(term.predicate)):
                include_visible = True
            if joined_visibility is not None and term.visible:
                projected = exp.and_(*(predicate.copy() for predicate in retained)) if retained else None
                where_predicates.append(
                    joined_visibility.membership(
                        model_alias,
                        active_dimensions,
                        predicate=projected,
                        excluded=term.excluded_dimensions,
                        replay_join=True,
                    )
                )
                membership_applied = True
                continue
            names = {model_name: "_inner"}
            if term.visible:
                names[model_alias] = "_inner"
            for predicate in retained:
                predicate = self._rewrite_tables(
                    predicate,
                    table_mapping=names,
                    default_table="_inner" if single_model or projected_source else None,
                )
                if term.visible and self.dialect == "duckdb" and predicate.find(exp.Query):
                    from sqlctx.sql.yardstick_decorations import bind_source_columns

                    # Correlated subqueries must read the recomputed row, not the caller's.
                    predicate = bind_source_columns(
                        predicate,
                        {name.lower() for name in names},
                        lambda column: exp.column(column.this.copy(), table="_inner")
                        if column.table
                        else column.copy(),
                    )
                predicate = restore_current(predicate, term.bindings)
                if projected_source:
                    projected_predicates.append(predicate)
                else:
                    where_predicates.append(exp.Paren(this=predicate).sql(dialect=self.dialect))

        # Check the logical filters before lowering them to membership
        # subqueries, where the contributing dimension names are hidden.
        self._warn_yardstick_dropped_filters(
            measure_name,
            modifiers,
            outer_where,
            active_dimensions,
            retained_filters,
            list(set_predicates.values()),
            include_visible,
            model_alias,
            model_name,
        )

        # A caller may remove its own filters, but a defining view's row
        # selection and grouping always constrain the eligible facts.
        # SET and WHERE apply to the declared rows, so even a computed key
        # like MAX(x) filters a whole group before we collect its facts.
        if projected_source:
            projected_predicates.extend(set_predicates.values())
            set_predicates.clear()
        if joined_visibility and projected_source and (not membership_applied or projected_predicates):
            where_predicates.append(
                joined_visibility.membership(
                    model_alias,
                    active_dimensions,
                    predicate=exp.and_(*projected_predicates) if projected_predicates else None,
                    excluded=set(),
                    replay_join=False,
                )
            )
            membership_applied = True
        return (
            [] if membership_applied else [dim for dim in active_dimensions if dim.get("local", True)],
            where_predicates,
            [predicate.sql(dialect=self.dialect) for predicate in set_predicates.values()],
        )

    def _warn_yardstick_dropped_filters(
        self,
        measure_name: str,
        modifiers: list[str],
        outer_where: exp.Where | None,
        active_dimensions: list[dict[str, str]],
        where_predicates: list[exp.Expression],
        set_predicates: list[exp.Expression],
        include_visible: bool,
        model_alias: str,
        model_name: str,
    ) -> None:
        """Report lost source filters using the effective modifier context.

        Yardstick's warning_for_at_all_ungrouped_where_with_qualifiers ignores
        nested queries and other joined sources. A SET expression only encodes
        its input columns when that expression occurs in the outer predicate;
        SET MONTH(date)=2 does not preserve an arbitrary filter on date.
        """
        if outer_where is None or include_visible:
            return
        tokens = [
            sqlglot.tokenize(part, read=self.dialect)
            for modifier in modifiers
            for part in self._split_compound_yardstick_modifier(modifier)
        ]
        has_all = any(part[0].token_type == TokenType.ALL for part in tokens)
        has_all_global = any(len(part) == 1 and part[0].token_type == TokenType.ALL for part in tokens)
        if not has_all and not any(part[0].token_type == TokenType.SET for part in tokens):
            return

        model = self.graph.get_model(model_name)
        source_names = {dimension.name.lower() for dimension in model.dimensions}
        for dimension in model.dimensions:
            if dimension.sql:
                expression = parse_fragment(dimension.sql.replace("{model}", model_alias), self.dialect)
                source_names.update(column.name.lower() for column in expression.find_all(exp.Column))
        qualifiers = {model_alias.lower(), model_name.lower(), "_inner"}

        def source_columns(expression: exp.Expression) -> set[str]:
            return {
                column.name.lower()
                for column in self._columns_without_nested_scopes(expression)
                if column.name.lower() in source_names and (not column.table or column.table.lower() in qualifiers)
            }

        outer_columns = source_columns(outer_where.this)
        if not outer_columns:
            return
        encoded: set[str] = set()
        for dimension in active_dimensions:
            expression = parse_fragment(dimension["inner_sql"], self.dialect)
            if isinstance(expression, exp.Column):
                encoded.update(source_columns(expression))
        for predicate in where_predicates if not has_all_global else []:
            encoded.update(source_columns(predicate))

        outer_expressions = {
            self._expr_signature_without_tables(node)
            for node in outer_where.this.walk(prune=lambda node: isinstance(node, (exp.Select, exp.Subquery)))
        }
        for expression in set_predicates if not has_all_global else []:
            target = expression.this
            while isinstance(target, exp.Paren):
                target = target.this
            if isinstance(target, exp.Column) or self._expr_signature_without_tables(target) in outer_expressions:
                encoded.update(source_columns(target))

        dropped = sorted(outer_columns - encoded)
        if dropped:
            modifier, advice = (
                (
                    "ALL",
                    "Add the filter dimension(s) to SELECT/GROUP BY or use an explicit AT modifier that encodes the intended denominator.",
                )
                if has_all
                else (
                    "SET",
                    "Use AT (VISIBLE SET ...) to keep them, or add the filter dimension(s) to SELECT/GROUP BY.",
                )
            )
            warnings.warn(
                f"AT ({modifier} ...) on AGGREGATE({measure_name}) does not preserve outer WHERE filter(s) "
                f"on ungrouped dimension(s): {', '.join(dropped)}. {advice}",
                YardstickWarning,
                stacklevel=4,
            )

    def _has_subquery_in_from(self, select: exp.Select) -> bool:
        """Check if FROM clause contains a subquery."""
        from_clause = select.args.get("from_")
        if not from_clause:
            return False

        return isinstance(from_clause.this, exp.Subquery)

    def _rewrite_with_ctes_or_subqueries(self, parsed: exp.Select) -> str:
        rewritten_sql, _semantic_islands, _rejected_rules, _warnings = (
            self._rewrite_with_ctes_or_subqueries_and_islands(parsed)
        )
        return rewritten_sql

    def _rewrite_with_ctes_or_subqueries_and_islands(
        self, parsed: exp.Select
    ) -> tuple[str, list[_SemanticIslandRewrite], dict[str, str], list[str]]:
        """Rewrite query that contains CTEs or subqueries.

        Recursively walks the query tree bottom-up, rewriting any
        SELECT whose FROM target resolves to a semantic model.
        Outer queries are left as plain SQL, so post-processing
        (CASE, window functions, arithmetic, etc.) works naturally.
        """
        optimization, _rejected_rules = self._optimize_wrapped_semantic_query(parsed)
        if optimization is not None:
            return self._generate_from_plan(optimization.plan, parsed), [], _rejected_rules, []

        semantic_islands, rejected_rules, warnings = self._rewrite_select_tree(parsed)

        # If the root SELECT itself references a semantic model, it must
        # still go through _rewrite_simple_query (which enforces the
        # explicit JOIN guard and performs semantic rewriting).
        if self._references_semantic_model(parsed):
            # Save user-defined CTEs before _rewrite_simple_query replaces
            # the entire query with fresh generator output.
            original_with = parsed.args.get("with_")

            rewritten_sql = self._rewrite_simple_query(parsed)

            if original_with:
                # Merge user CTEs into the generated SQL so references
                # from filters/expressions (e.g. IN (SELECT ... FROM cte))
                # remain valid.
                rewritten = parse_fragment(rewritten_sql, self.dialect)
                gen_with = rewritten.args.get("with_")
                if gen_with:
                    # Check for CTE name collisions between user and generated CTEs (case-insensitive)
                    user_names = {cte.alias.lower() for cte in original_with.expressions}
                    for gen_cte in gen_with.expressions:
                        if gen_cte.alias.lower() in user_names:
                            raise ValueError(
                                f"CTE name '{gen_cte.alias}' conflicts with an internally "
                                f"generated name. Please choose a different CTE name."
                            )

                    user_ctes = [cte.copy() for cte in original_with.expressions]
                    gen_with.set("expressions", user_ctes + list(gen_with.expressions))
                    # Preserve WITH RECURSIVE from the original query
                    if original_with.args.get("recursive"):
                        gen_with.set("recursive", True)
                else:
                    rewritten.set("with_", original_with.copy())
                return rewritten.sql(dialect=self.dialect), semantic_islands, rejected_rules, warnings

            return rewritten_sql, semantic_islands, rejected_rules, warnings

        return parsed.sql(dialect=self.dialect), semantic_islands, rejected_rules, warnings

    def _rewrite_set_operation(self, parsed: exp.SetOperation) -> str:
        rewritten_sql, _semantic_islands, _rejected_rules, _warnings = self._rewrite_set_operation_with_islands(parsed)
        return rewritten_sql

    def _rewrite_set_operation_with_islands(
        self, parsed: exp.SetOperation
    ) -> tuple[str, list[_SemanticIslandRewrite], dict[str, str], list[str]]:
        semantic_islands, rejected_rules, warnings = self._rewrite_set_operation_tree(parsed)
        return parsed.sql(dialect=self.dialect), semantic_islands, rejected_rules, warnings

    def _select_tree_references_semantic_model(self, select: exp.Select) -> bool:
        if self._references_semantic_model(select):
            return True

        for nested_select in select.find_all(exp.Select):
            if nested_select is select:
                continue
            if self._references_semantic_model(nested_select):
                return True

        return False

    def _expression_tree_references_semantic_model(self, expression: exp.Expression) -> bool:
        for nested_select in expression.find_all(exp.Select):
            if self._references_semantic_model(nested_select):
                return True
        return False

    def _raise_on_user_cte_name_collision(self, expression: exp.Expression) -> None:
        with_clause = expression.args.get("with_")
        if not with_clause:
            return

        reserved_names = {name.lower() for name in self._generated_cte_names_for_select_tree(expression)}
        for cte in with_clause.expressions:
            if cte.alias.lower() in reserved_names:
                raise ValueError(
                    f"CTE name '{cte.alias}' conflicts with an internally "
                    f"generated name. Please choose a different CTE name."
                )

    def _generated_cte_names_for_select_tree(self, expression: exp.Expression) -> set[str]:
        reserved_names: set[str] = set()
        for nested_select in expression.find_all(exp.Select):
            if not self._references_semantic_model(nested_select):
                continue
            reserved_names.update(self._generated_cte_names_for_semantic_select(nested_select))
        return reserved_names

    def _generated_cte_names_for_semantic_select(self, select: exp.Select) -> set[str]:
        had_inferred_table = hasattr(self, "inferred_table")
        previous_inferred_table = getattr(self, "inferred_table", None)
        had_table_aliases = hasattr(self, "table_aliases")
        previous_table_aliases = getattr(self, "table_aliases", None)
        try:
            self.inferred_table = self._extract_from_table(select)
            self.table_aliases = self._source_aliases(select)
            metrics, dimensions, _aliases = self._extract_metrics_and_dimensions(select)
            filters = self._extract_filters(select)
            model_names = self.generator._find_required_models(metrics, dimensions, filters)
            return {
                self.generator._cte_name(model_name) for model_name in model_names if model_name in self.graph.models
            }
        except _EXPECTED_REWRITE_FAILURES:
            return set()
        finally:
            if had_inferred_table:
                self.inferred_table = previous_inferred_table
            elif hasattr(self, "inferred_table"):
                del self.inferred_table
            if had_table_aliases:
                self.table_aliases = previous_table_aliases
            elif hasattr(self, "table_aliases"):
                del self.table_aliases

    def _rewrite_select_tree(
        self, select: exp.Select
    ) -> tuple[list[_SemanticIslandRewrite], dict[str, str], list[str]]:
        """Recursively rewrite semantic subqueries and CTEs (bottom-up).

        At each level: recurse into children first, then rewrite this
        node if it directly references a semantic model.
        """
        semantic_islands: list[_SemanticIslandRewrite] = []
        rejected_rules: dict[str, str] = {}
        warnings: list[str] = []

        # Recurse into CTEs
        if select.args.get("with_"):
            for cte in select.args["with_"].expressions:
                cte_query = cte.this
                if isinstance(cte_query, (exp.Select, exp.SetOperation)):
                    replacement, child_islands, child_rejected, child_warnings = self._rewrite_query_island(
                        cte_query,
                        name=cte.alias or "cte",
                        source_kind="cte",
                    )
                    cte.set("this", replacement)
                    semantic_islands.extend(child_islands)
                    rejected_rules.update(child_rejected)
                    warnings.extend(child_warnings)

        # Recurse into FROM subquery
        from_clause = select.args.get("from_")
        if from_clause and isinstance(from_clause.this, exp.Subquery):
            subquery = from_clause.this
            subquery_select = subquery.this
            if isinstance(subquery_select, (exp.Select, exp.SetOperation)):
                replacement, child_islands, child_rejected, child_warnings = self._rewrite_query_island(
                    subquery_select,
                    name=subquery.alias_or_name or "subquery",
                    source_kind="subquery",
                )
                subquery.set("this", replacement)
                self._annotate_conditional_aggregate_islands(select, child_islands, child_rejected)
                semantic_islands.extend(child_islands)
                rejected_rules.update(child_rejected)
                warnings.extend(child_warnings)

        # Recurse into JOIN subqueries
        for join in select.args.get("joins") or []:
            join_expr = join.this
            if isinstance(join_expr, exp.Subquery):
                join_select = join_expr.this
                if isinstance(join_select, (exp.Select, exp.SetOperation)):
                    replacement, child_islands, child_rejected, child_warnings = self._rewrite_query_island(
                        join_select,
                        name=join_expr.alias_or_name or "join_subquery",
                        source_kind="join_subquery",
                    )
                    join_expr.set("this", replacement)
                    self._annotate_conditional_aggregate_islands(select, child_islands, child_rejected)
                    semantic_islands.extend(child_islands)
                    rejected_rules.update(child_rejected)
                    warnings.extend(child_warnings)

        for clause_subquery in self._current_select_clause_subqueries(select):
            subquery_select = clause_subquery.this
            if isinstance(subquery_select, (exp.Select, exp.SetOperation)):
                replacement, child_islands, child_rejected, child_warnings = self._rewrite_query_island(
                    subquery_select,
                    name=clause_subquery.alias_or_name or "clause_subquery",
                    source_kind="clause_subquery",
                )
                clause_subquery.set("this", replacement)
                semantic_islands.extend(child_islands)
                rejected_rules.update(child_rejected)
                warnings.extend(child_warnings)

        for exists in self._current_select_clause_exists(select):
            exists_select = exists.this
            if isinstance(exists_select, (exp.Select, exp.SetOperation)):
                replacement, child_islands, child_rejected, child_warnings = self._rewrite_query_island(
                    exists_select,
                    name="exists_subquery",
                    source_kind="clause_subquery",
                )
                exists.set("this", replacement)
                semantic_islands.extend(child_islands)
                rejected_rules.update(child_rejected)
                warnings.extend(child_warnings)

        return semantic_islands, rejected_rules, warnings

    def _current_select_clause_expressions(self, select: exp.Select) -> list[exp.Expression]:
        clauses: list[exp.Expression] = list(select.expressions)
        for key in ("where", "having", "qualify"):
            clause = select.args.get(key)
            if clause is not None:
                clauses.append(clause.this)
        for key in ("group", "order"):
            clause = select.args.get(key)
            if clause is not None:
                clauses.extend(list(clause.expressions))
        return clauses

    def _current_select_clause_subqueries(self, select: exp.Select) -> list[exp.Subquery]:
        clauses = self._current_select_clause_expressions(select)
        subqueries: list[exp.Subquery] = []
        seen: set[int] = set()
        for clause in clauses:
            for subquery in clause.find_all(exp.Subquery):
                identity = id(subquery)
                if identity not in seen:
                    subqueries.append(subquery)
                    seen.add(identity)
        return subqueries

    def _current_select_clause_exists(self, select: exp.Select) -> list[exp.Exists]:
        clauses = self._current_select_clause_expressions(select)
        exists_nodes: list[exp.Exists] = []
        seen: set[int] = set()
        for clause in clauses:
            for exists in clause.find_all(exp.Exists):
                identity = id(exists)
                if identity not in seen:
                    exists_nodes.append(exists)
                    seen.add(identity)
        return exists_nodes

    def _annotate_conditional_aggregate_islands(
        self,
        select: exp.Select,
        semantic_islands: list[_SemanticIslandRewrite],
        rejected_rules: dict[str, str],
    ) -> None:
        if not semantic_islands:
            return
        valid = False
        rejection: str | None = None
        for island in semantic_islands:
            valid, rejection = self._conditional_aggregate_wrapper_is_safe(select, island.plan)
            if valid:
                island.applied_rules = self._dedupe([*island.applied_rules, "conditional_aggregate_wrapper"])
        if not valid and rejection:
            rejected_rules["conditional_aggregate_wrapper"] = rejection

    def _conditional_aggregate_wrapper_is_safe(
        self,
        select: exp.Select,
        plan: SemanticQueryPlan,
    ) -> tuple[bool, str | None]:
        conditional_sums: list[exp.Sum] = []
        for projection in select.expressions:
            expression = self._projection_expression(projection)
            if isinstance(expression, exp.Sum) and isinstance(expression.this, exp.Case):
                conditional_sums.append(expression)
            conditional_sums.extend(
                sum_expr
                for sum_expr in expression.find_all(exp.Sum)
                if isinstance(sum_expr.this, exp.Case) and sum_expr is not expression
            )
        if not conditional_sums:
            return False, None

        output_name_to_ref = self._plan_output_name_to_ref(plan)
        dimension_refs = set(plan.dimensions)
        metric_refs = set(plan.metrics)

        for sum_expr in conditional_sums:
            case_expr = sum_expr.this
            if not isinstance(case_expr, exp.Case):
                return False, "conditional aggregate input is not CASE"
            default = case_expr.args.get("default")
            if default is not None and not (
                isinstance(default, exp.Literal) and not default.is_string and str(default.this) in {"0", "0.0"}
            ):
                return False, "conditional aggregate CASE default is not zero"
            if case_expr.args.get("this") is not None:
                return False, "simple CASE conditional aggregates are not supported"

            ifs = case_expr.args.get("ifs") or []
            if not ifs:
                return False, "conditional aggregate CASE has no predicates"
            for if_expr in ifs:
                metric_input = if_expr.args.get("true")
                if not isinstance(metric_input, exp.Column):
                    return False, "conditional aggregate result is not a metric column"
                metric_ref = output_name_to_ref.get(metric_input.name)
                if metric_ref not in metric_refs:
                    return False, "conditional aggregate result is not an inner metric"
                metric, _model_context = self._resolve_metric(metric_ref)
                if metric is None or metric.agg not in {"sum", "count"}:
                    return False, "conditional aggregate metric is not additive"

                predicate = if_expr.this
                for column in predicate.find_all(exp.Column):
                    ref = output_name_to_ref.get(column.name)
                    if ref not in dimension_refs:
                        return False, "conditional aggregate predicate references a non-dimension"

        return True, None

    def _rewrite_query_island(
        self,
        query: exp.Expression,
        name: str,
        source_kind: str,
        *,
        as_set_branch: bool = False,
    ) -> tuple[exp.Expression, list[_SemanticIslandRewrite], dict[str, str], list[str]]:
        if isinstance(query, exp.SetOperation):
            semantic_islands, rejected_rules, warnings = self._rewrite_set_operation_tree(query)
            return query, semantic_islands, rejected_rules, warnings

        if not isinstance(query, exp.Select):
            return query, [], {}, []

        if not self._select_tree_references_semantic_model(query):
            return query, [], {}, []

        replacement, island, rejected_rules = self._try_optimize_select_as_island(
            query,
            name=name,
            source_kind=source_kind,
            as_set_branch=as_set_branch,
        )
        if island is not None and replacement is not None:
            return replacement, [island], rejected_rules, []

        child_islands, child_rejected, child_warnings = self._rewrite_select_tree(query)
        rejected_rules.update(child_rejected)
        return query, child_islands, rejected_rules, child_warnings

    def _rewrite_set_operation_tree(
        self, expression: exp.SetOperation
    ) -> tuple[list[_SemanticIslandRewrite], dict[str, str], list[str]]:
        semantic_islands: list[_SemanticIslandRewrite] = []
        rejected_rules: dict[str, str] = {}
        warnings: list[str] = []

        set_rejection = self._set_operation_branch_rejection(expression)
        if set_rejection is not None:
            rejected_rules["set_operation_branch_optimization"] = set_rejection

        with_clause = expression.args.get("with_")
        if with_clause:
            for cte in with_clause.expressions:
                cte_query = cte.this
                if isinstance(cte_query, (exp.Select, exp.SetOperation)):
                    replacement, child_islands, child_rejected, child_warnings = self._rewrite_query_island(
                        cte_query,
                        name=cte.alias or "cte",
                        source_kind="cte",
                    )
                    cte.set("this", replacement)
                    semantic_islands.extend(child_islands)
                    rejected_rules.update(child_rejected)
                    warnings.extend(child_warnings)

        for arg_name, branch_name in (("this", "left_branch"), ("expression", "right_branch")):
            branch = expression.args.get(arg_name)
            if not isinstance(branch, (exp.Select, exp.SetOperation)):
                continue
            replacement, child_islands, child_rejected, child_warnings = self._rewrite_query_island(
                branch,
                name=branch_name,
                source_kind="set_operation_branch",
                as_set_branch=True,
            )
            expression.set(arg_name, replacement)
            semantic_islands.extend(child_islands)
            rejected_rules.update(child_rejected)
            warnings.extend(child_warnings)

        return semantic_islands, rejected_rules, warnings

    def _set_operation_branch_rejection(self, expression: exp.SetOperation) -> str | None:
        branch_selects = [
            branch
            for branch in (expression.args.get("this"), expression.args.get("expression"))
            if isinstance(branch, exp.Select)
        ]
        for branch in branch_selects:
            if branch.args.get("order"):
                return "branch-level ORDER BY is not safe to optimize inside a set operation"

        known_arities = [
            len(branch.expressions)
            for branch in branch_selects
            if not (len(branch.expressions) == 1 and isinstance(branch.expressions[0], exp.Star))
        ]
        if known_arities and any(arity != known_arities[0] for arity in known_arities):
            return "set operation branch projections do not align"
        return None

    def _try_optimize_select_as_island(
        self,
        select: exp.Select,
        name: str,
        source_kind: str,
        *,
        as_set_branch: bool,
    ) -> tuple[exp.Expression | None, _SemanticIslandRewrite | None, dict[str, str]]:
        rejected_rules: dict[str, str] = {}
        source_sql = select.sql(dialect=self.dialect)

        if self._current_select_references_outer_scope(select):
            rejected_rules["semantic_island_optimization"] = "semantic island references outer query scope"
            return None, None, rejected_rules

        optimization, wrapped_rejected = self._optimize_wrapped_semantic_query(select.copy())
        rejected_rules.update(wrapped_rejected)
        if optimization is not None:
            plan = optimization.plan
            if as_set_branch and not self._set_branch_output_is_compatible(select, plan):
                rejected_rules["set_operation_branch_optimization"] = (
                    "branch output columns would not align after rewrite"
                )
                return None, None, rejected_rules
            rewritten_sql = self._generate_from_plan(plan, select)
            replacement = self._parse_island_replacement(rewritten_sql, name=name, as_set_branch=as_set_branch)
            return (
                replacement,
                _SemanticIslandRewrite(
                    name=name,
                    source_kind=source_kind,
                    source_sql=source_sql,
                    rewritten_sql=rewritten_sql,
                    plan=plan,
                    applied_rules=self._dedupe(["semantic_island_optimization", *optimization.applied_rules]),
                    rejected_rules=rejected_rules,
                ),
                rejected_rules,
            )

        if not self._references_semantic_model(select):
            return None, None, rejected_rules

        original_with = select.args.get("with_")
        if original_with is not None:
            # Rewrite any semantic islands inside nested CTEs before preserving WITH.
            for cte in original_with.expressions:
                cte_query = cte.this
                if isinstance(cte_query, (exp.Select, exp.SetOperation)):
                    cte_replacement, _ci, _cr, _cw = self._rewrite_query_island(
                        cte_query,
                        name=cte.alias or "cte",
                        source_kind="cte",
                    )
                    cte.set("this", cte_replacement)

        if self._needs_expression_postprocess(select):
            self.inferred_table = self._extract_from_table(select)
            self.table_aliases = self._source_aliases(select)
            join_filters = self._validate_explicit_semantic_joins(select) if select.args.get("joins") else []
            plan = SemanticQueryPlan(
                source_sql=source_sql,
                source_kind=self._source_kind_for_table(self.inferred_table),
                candidate_kind="semantic_plus_postprocess",
            )
            rewritten_sql = self._rewrite_expression_query(select, extra_filters=join_filters, island_plan=plan)
        else:
            try:
                plan = self._plan_simple_query(select.copy())
            except _EXPECTED_REWRITE_FAILURES as e:
                rejected_rules["semantic_island_optimization"] = f"semantic island cannot be planned: {e}"
                return None, None, rejected_rules

            if as_set_branch and not self._set_branch_output_is_compatible(select, plan):
                rejected_rules["set_operation_branch_optimization"] = (
                    "branch output columns would not align after rewrite"
                )
                return None, None, rejected_rules

            rewritten_sql = self._generate_from_plan(plan, select)

        if original_with is not None:
            rewritten_ast = parse_fragment(rewritten_sql, self.dialect)
            gen_with = rewritten_ast.args.get("with_")
            if gen_with is not None:
                user_names = {cte.alias.lower() for cte in original_with.expressions}
                for gen_cte in gen_with.expressions:
                    if gen_cte.alias.lower() in user_names:
                        raise ValueError(
                            f"CTE name '{gen_cte.alias}' conflicts with an internally "
                            f"generated name. Please choose a different CTE name."
                        )
                gen_with.set(
                    "expressions", [cte.copy() for cte in original_with.expressions] + list(gen_with.expressions)
                )
                if original_with.args.get("recursive"):
                    gen_with.set("recursive", True)
            else:
                rewritten_ast.set("with_", original_with.copy())
            rewritten_sql = rewritten_ast.sql(dialect=self.dialect)

        replacement = self._parse_island_replacement(rewritten_sql, name=name, as_set_branch=as_set_branch)
        return (
            replacement,
            _SemanticIslandRewrite(
                name=name,
                source_kind=source_kind,
                source_sql=source_sql,
                rewritten_sql=rewritten_sql,
                plan=plan,
                applied_rules=self._dedupe(["semantic_island_optimization", *plan.applied_rules]),
                rejected_rules=rejected_rules,
            ),
            rejected_rules,
        )

    def _parse_island_replacement(self, rewritten_sql: str, name: str, *, as_set_branch: bool) -> exp.Expression:
        if not as_set_branch:
            return parse_fragment(rewritten_sql, self.dialect)

        alias = self._safe_internal_alias(f"{name}_semantic")
        return parse_fragment(
            f"SELECT * FROM (\n{rewritten_sql}\n) AS {alias}",
            self.dialect,
        )

    def _safe_internal_alias(self, name: str) -> str:
        return "".join(char if char.isalnum() or char == "_" else "_" for char in name) or "semantic_branch"

    def _set_branch_output_is_compatible(self, select: exp.Select, plan: SemanticQueryPlan) -> bool:
        if len(select.expressions) == 1 and isinstance(select.expressions[0], exp.Star):
            return True
        original_names = list(select.named_selects)
        planned_names = list(self._plan_output_name_to_ref(plan))
        # _generate_from_plan restores the SELECT's exact output column order,
        # including metric-first projections like SELECT revenue, region FROM orders.
        return len(original_names) == len(planned_names) and set(original_names) == set(planned_names)

    def _current_select_references_outer_scope(self, select: exp.Select) -> bool:
        local_names = self._current_select_relation_names(select)
        local_lower = {name.lower() for name in local_names}
        clauses: list[exp.Expression] = list(select.expressions)
        for key in ("where", "having", "qualify"):
            clause = select.args.get(key)
            if clause is not None:
                clauses.append(clause.this)
        for key in ("group", "order"):
            clause = select.args.get(key)
            if clause is not None:
                clauses.extend(list(clause.expressions))

        for clause in clauses:
            for column in self._columns_without_nested_scopes(clause):
                if (
                    column.table
                    and column.table.lower() not in local_lower
                    and self._resolve_model_name(column.args["table"]) is None
                ):
                    return True
        return False

    def _current_select_relation_names(self, select: exp.Select) -> set[str]:
        names: set[str] = set()
        from_clause = select.args.get("from_")
        if from_clause is not None:
            self._add_relation_names(from_clause.this, names)
        for join in select.args.get("joins") or []:
            self._add_relation_names(join.this, names)
        with_clause = select.args.get("with_")
        if with_clause:
            for cte in with_clause.expressions:
                if cte.alias:
                    names.add(cte.alias)
        return names

    def _add_relation_names(self, relation: exp.Expression, names: set[str]) -> None:
        if isinstance(relation, exp.Table):
            names.add(relation.name)
            if relation.alias:
                names.add(relation.alias)
            return
        if isinstance(relation, exp.Subquery):
            if relation.alias_or_name:
                names.add(relation.alias_or_name)

    def _table_is_semantic_model(self, table_expr: exp.Expression | None) -> bool:
        if not isinstance(table_expr, exp.Table) or is_cte_reference(table_expr):
            return False
        resolved = self._resolve_model_name(table_expr.this)
        if resolved is None:
            return False
        if resolved == "metrics":
            return not table_expr.db and not table_expr.catalog
        model = self.graph.models.get(resolved)
        if model is not None and (model.metadata or {}).get("ossie_scope_name"):
            from sqlctx.interchange.ossie.identifier import normalize_identifier

            if table_expr.catalog:
                return False
            if table_expr.db:
                return normalize_identifier(table_expr.args["db"].sql()) == normalize_identifier(
                    model.metadata["ossie_scope_name"]
                )
        return model is not None

    def _references_semantic_model(self, select: exp.Select) -> bool:
        """Check if a SELECT statement references any semantic models in FROM or JOINs."""
        from_clause = select.args.get("from_")
        if from_clause and self._table_is_semantic_model(from_clause.this):
            return True
        for join in select.args.get("joins") or []:
            if self._table_is_semantic_model(join.this):
                return True
        return False

    def _rewrite_simple_query(self, parsed: exp.Select) -> str:
        """Rewrite a simple semantic layer query (no CTEs/subqueries).

        Args:
            parsed: Parsed SELECT statement

        Returns:
            Rewritten SQL using semantic layer
        """
        explicit_join_filters = []
        if parsed.args.get("joins"):
            explicit_join_filters = self._validate_explicit_semantic_joins(parsed)

        self.inferred_table = self._extract_from_table(parsed)
        self.table_aliases = self._source_aliases(parsed)

        if self._needs_expression_postprocess(parsed):
            return self._rewrite_expression_query(parsed, extra_filters=explicit_join_filters)

        plan = self._plan_simple_query(parsed, include_candidate_details=False)
        return self._generate_from_plan(plan, parsed)

    def _validate_subquery_correlations(self, expression: exp.Expression, semantic_sources: dict[str, str]) -> None:
        """Reject dangling semantic qualifiers without rebinding nested SQL scopes."""

        def visit(node: exp.Expression, local_sources: set[str], nested: bool) -> None:
            if isinstance(node, exp.Select):
                local_sources = local_sources.copy()
                from_clause = node.args.get("from_")
                sources = ([from_clause.this] if from_clause else []) + [
                    join.this for join in node.args.get("joins") or []
                ]
                local_sources.update(source.alias_or_name for source in sources if source.alias_or_name)
                nested = True
            if isinstance(node, exp.Column) and nested:
                if node.table in semantic_sources and node.table not in local_sources:
                    raise ValueError(
                        f"Correlated subquery references semantic source '{node.table}'; "
                        "correlated semantic subqueries are not supported"
                    )
            for child in node.iter_expressions():
                visit(child, local_sources, nested)

        visit(expression, set(), False)

    def _validate_explicit_semantic_joins(self, select: exp.Select) -> list[str]:
        """Allow explicit joins only when they point at modeled semantic relationships."""
        from_clause = select.args.get("from_")
        if not from_clause or not isinstance(from_clause.this, exp.Table):
            raise ValueError("Explicit JOIN syntax is only supported from a semantic model table")

        base_model = self._resolve_model_name(from_clause.this.this)
        if base_model is None or base_model not in self.graph.models:
            if any(self._table_is_semantic_model(join.this) for join in (select.args.get("joins") or [])):
                raise ValueError(
                    "Explicit JOINs involving semantic models require a semantic model in FROM or a semantic subquery."
                )
            return []

        source_aliases = self._source_aliases(select)
        known_aliases = {
            from_clause.this.alias_or_name: base_model,
            from_clause.this.name: base_model,
            base_model: base_model,
        }
        join_filters = []

        for join in select.args.get("joins") or []:
            if not isinstance(join.this, exp.Table):
                raise ValueError(
                    "Explicit JOINs from semantic models only support direct model tables. "
                    "Use a semantic subquery first when joining arbitrary SQL."
                )

            joined_model = self._resolve_model_name(join.this.this)
            if joined_model is None or joined_model not in self.graph.models or is_cte_reference(join.this):
                raise ValueError(
                    "Explicit JOINs from semantic models only support modeled semantic tables. "
                    "Use a semantic subquery first when joining arbitrary SQL."
                )

            method = (join.args.get("method") or "").upper()
            if method == "NATURAL":
                raise ValueError(
                    f"NATURAL JOIN between semantic models '{base_model}' and '{joined_model}' is not supported; "
                    "use an explicit ON clause matching the declared relationship"
                )

            joined_alias = join.this.alias_or_name
            on_expr = join.args.get("on")
            using_cols = join.args.get("using")
            if using_cols:
                using_pairs = {
                    (col.name, col.name) for col in using_cols if isinstance(col, (exp.Column, exp.Identifier))
                }
                matched_using = any(
                    using_pairs == self._direct_relationship_key_pairs(other_model, joined_model)
                    for other_model in set(known_aliases.values())
                )
                if not using_pairs or not matched_using:
                    raise ValueError(
                        f"Explicit JOIN ... USING from semantic model '{base_model}' to '{joined_model}' "
                        "does not match a declared relationship"
                    )
            elif on_expr and not self._join_on_matches_relationship(
                on_expr, joined_model, source_aliases, known_aliases
            ):
                raise ValueError(
                    f"Explicit JOIN from semantic model '{base_model}' to '{joined_model}' does not match a declared relationship"
                )
            elif not on_expr:
                # No ON clause: still require that a modeled path exists.
                try:
                    self.graph.find_relationship_path(base_model, joined_model)
                except ValueError as exc:
                    raise ValueError(
                        f"Explicit JOIN from semantic model '{base_model}' to '{joined_model}' has no declared relationship path"
                    ) from exc

            known_aliases[joined_alias] = joined_model
            known_aliases[join.this.name] = joined_model
            known_aliases[joined_model] = joined_model
            join_filters.extend(self._explicit_join_filters(join, joined_model))

        return join_filters

    def _explicit_join_filters(self, join: exp.Join, joined_model: str) -> list[str]:
        side = (join.args.get("side") or "").upper()
        kind = (join.args.get("kind") or "").upper()

        if side and side != "LEFT":
            raise ValueError("Explicit semantic JOINs support INNER and LEFT joins only")
        if kind and kind not in ("INNER", "OUTER"):
            raise ValueError("Explicit semantic JOINs support INNER and LEFT joins only")
        if side == "LEFT":
            return []

        model = self.graph.get_model(joined_model)
        return [f"{joined_model}.{column} IS NOT NULL" for column in model.primary_key_columns]

    def _join_on_matches_relationship(
        self,
        on_expr: exp.Expression,
        joined_model: str,
        source_aliases: dict[str, str],
        known_aliases: dict[str, str],
    ) -> bool:
        pairs = self._extract_join_equality_pairs(on_expr)
        if not pairs:
            return False

        other_model: str | None = None
        actual_pairs: set[tuple[str, str]] = set()
        for left_col, right_col in pairs:
            if not left_col.table or not right_col.table:
                return False
            left_model = source_aliases.get(left_col.table)
            right_model = source_aliases.get(right_col.table)
            if not left_model or not right_model:
                return False
            if joined_model not in {left_model, right_model}:
                return False

            current_other_model = right_model if left_model == joined_model else left_model
            if current_other_model not in known_aliases.values():
                return False
            if other_model and current_other_model != other_model:
                return False
            other_model = current_other_model

            if left_model == joined_model:
                actual_pairs.add((right_col.name, left_col.name))
            else:
                actual_pairs.add((left_col.name, right_col.name))

        if not other_model:
            return False

        expected_pairs = self._direct_relationship_key_pairs(other_model, joined_model)
        return actual_pairs == expected_pairs

    def _extract_join_equality_pairs(self, expression: exp.Expression) -> list[tuple[exp.Column, exp.Column]]:
        pairs: list[tuple[exp.Column, exp.Column]] = []
        expression = self._unwrap_join_predicate(expression)

        for part in expression.flatten() if isinstance(expression, exp.And) else [expression]:
            part = self._unwrap_join_predicate(part)
            if not isinstance(part, exp.EQ):
                return []
            left = part.left
            right = part.right
            if not isinstance(left, exp.Column) or not isinstance(right, exp.Column):
                return []
            pairs.append((left, right))

        return pairs

    def _unwrap_join_predicate(self, expression: exp.Expression) -> exp.Expression:
        while isinstance(expression, exp.Paren) and isinstance(expression.this, exp.Expression):
            expression = expression.this
        return expression

    def _direct_relationship_key_pairs(
        self,
        from_model: str,
        to_model: str,
    ) -> set[tuple[str, str]]:
        try:
            path = self.graph.find_relationship_path(from_model, to_model)
        except ValueError:
            return set()
        if len(path) != 1:
            return set()
        hop = path[0]
        return set(zip(hop.from_columns, hop.to_columns, strict=False))

    def _expand_semantic_stars(self, query: exp.Expression) -> None:
        """Bind star modifiers to declared fields before selecting the query grain."""
        for select in query.find_all(exp.Select):
            if not any(item.is_star for item in select.expressions) or not self._references_semantic_model(select):
                continue
            sources = self._source_aliases(select)
            expanded = []
            for item in select.expressions:
                if not item.is_star or not isinstance(item, (exp.Column, exp.Star)):
                    expanded.append(item)
                    continue
                star = item.this if isinstance(item, exp.Column) else item
                owner = sources.get(item.table) if isinstance(item, exp.Column) else self._extract_from_table(select)
                if owner == "metrics":
                    raise QueryValidationError("SELECT * is not supported with FROM metrics")
                if owner not in self.graph.models:
                    raise QueryValidationError(f"Unknown star source '{item.table}'")
                if star.args.get("ilike"):
                    raise QueryValidationError("Semantic stars do not support ILIKE")
                model = self.graph.models[owner]
                declared = [*model.dimensions, *model.metrics]
                fields = {field.name.lower(): exp.column(field.name, table=owner) for field in declared}
                if len(fields) != len(declared):
                    raise QueryValidationError(f"Ambiguous star fields on '{owner}'")
                for modifier in ("except_", "replace", "rename"):
                    seen = set()
                    for entry in star.args.get(modifier) or []:
                        target = entry.this if modifier == "rename" else entry
                        name = target.alias_or_name.lower()
                        if name not in fields or name in seen or (isinstance(target, exp.Column) and target.table):
                            raise QueryValidationError(
                                f"Unknown, excluded or duplicate star field '{name}' on '{owner}'"
                            )
                        seen.add(name)
                        if modifier == "except_":
                            del fields[name]
                        elif modifier == "replace":
                            # Preserve the output position even for a reference
                            # to another already selected field.
                            fields[name] = exp.Alias(
                                this=exp.Paren(this=entry.this.copy()), alias=entry.args["alias"].copy()
                            )
                        else:
                            fields[name] = exp.Alias(
                                this=self._projection_expression(fields[name]), alias=entry.args["alias"].copy()
                            )
                if not fields:
                    raise QueryValidationError("Star excludes all semantic fields")
                expanded.extend(fields.values())
                select.meta["semantic_star"] = True
            select.set("expressions", expanded)

    def _needs_expression_postprocess(self, select: exp.Select) -> bool:
        if select.args.get("qualify") is not None:
            return True
        if select.args.get("distinct") is not None:
            return True
        if having := select.args.get("having"):
            # An identity alias leaves the metric directly addressable by HAVING.
            # Keep that SELECT eligible for the semantic CTE planner, EXCEPT when
            # HAVING has no column references (e.g. HAVING 1 = 0 must filter the
            # post-aggregation row, not WHERE).
            having_cols = list(self._columns_without_nested_scopes(having))
            if not having_cols:
                return True
            aliases = {
                item.alias
                for item in select.expressions
                if isinstance(item, exp.Alias)
                and not (isinstance(item.this, exp.Column) and not item.this.table and item.this.name == item.alias)
            }
            if having.find(exp.AggFunc) or any(not column.table and column.name in aliases for column in having_cols):
                return True
        for projection in select.expressions:
            node = projection.this if isinstance(projection, exp.Alias) else projection
            if isinstance(node, (exp.Column, exp.Star)):
                continue
            return True
        # Sorting on an unprojected semantic field needs an inner dependency
        # and an outer projection, just like a computed SELECT expression.
        if order := select.args.get("order"):
            for item in order.expressions:
                key = item.this if isinstance(item, exp.Ordered) else item
                if isinstance(key, exp.Literal):
                    continue
                if isinstance(key, exp.Column) and self._projected_order_key(select, key) is not None:
                    continue
                return True
        return False

    def _projected_order_key(self, select: exp.Select, key: exp.Column) -> str | None:
        """Resolve aliases and original names without dropping a mismatched qualifier."""
        if not key.table and key.name in select.named_selects:
            return key.name
        matches = {}
        for projection in select.expressions:
            source = projection.this if isinstance(projection, exp.Alias) else projection
            if isinstance(source, exp.Star):
                if not key.table or self.table_aliases.get(key.table, key.table) == self.inferred_table:
                    return key.name
            if not isinstance(source, exp.Column) or source.name != key.name:
                continue
            if key.table or self.inferred_table != "metrics":
                if self._resolve_column(source) != self._resolve_column(key):
                    continue
            matches[self._resolve_column(source)] = projection.alias_or_name
        if len(matches) > 1:
            raise QueryValidationError(f"Field '{key.name}' is ambiguous; use a qualified semantic field")
        return next(iter(matches.values()), None)

    def _expression_group_keys(
        self, parsed: exp.Select, graph: SemanticGraph
    ) -> tuple[dict[exp.Expression, str], exp.Select | None]:
        """Bind scalar GROUP BY keys as query-local dimensions before computing aggregates."""
        from sqlctx.core.dimension import Dimension

        group = parsed.args.get("group")
        if not group:
            return {}, None
        projections = [self._projection_expression(item) for item in parsed.expressions]
        expression_query = any(not isinstance(item, (exp.Star, exp.Column)) for item in projections)
        base = graph.models.get(self.inferred_table)
        group_all = group.args.get("all") is True
        if group_all and not expression_query:
            raise QueryValidationError("GROUP BY modifiers are not supported for semantic queries")
        output_aliases = {item.alias: item.this for item in parsed.expressions if isinstance(item, exp.Alias)}
        keys: dict[exp.Expression, str] = {}
        resolved = []
        for key in projections if group_all else group.expressions:
            expression = self._resolve_group_expression_position(parsed, key) if expression_query else key
            if expression is None:
                raise QueryValidationError("GROUP BY position is outside the SELECT list")
            # GROUP BY prefers an input column over a projection alias.
            if isinstance(key, exp.Column) and not key.table and not (base and base.get_dimension(key.name)):
                expression = output_aliases.get(expression.name, expression)
            if isinstance(expression, exp.Column):
                resolved.append(self._normalize_source_aliases(expression))
                continue
            if expression not in projections or expression.find(exp.AggFunc, exp.Select, exp.Subquery):
                if group_all:
                    continue
                raise QueryValidationError("GROUP BY requires a selected scalar dimension expression")
            replacements = {}
            refs = []
            for column in expression.find_all(exp.Column):
                ref = self._resolve_column(column)
                if not ref or self._projection_is_metric(ref):
                    if group_all:
                        replacements.clear()
                        break
                    raise QueryValidationError("GROUP BY requires a dimension")
                owner, field = ref.split(".", 1)
                dimension = graph.get_model(owner).get_dimension(field)
                if not dimension or dimension.window or (refs and owner != refs[0].split(".", 1)[0]):
                    raise QueryValidationError("GROUP BY expressions require row-level dimensions from one model")
                sql = dimension.with_granularity(dimension.granularity) if dimension.granularity else dimension.sql_expr
                replacements[column] = parse_fragment(f"({sql.replace('{model}.', '')})", self.dialect)
                refs.append(ref)
            if not replacements:
                continue
            if self.enforce_visibility:
                from sqlctx.core.security import enforce_field_visibility

                enforce_field_visibility(graph, refs, None)
            if expression not in keys:
                source = expression.transform(lambda node: replacements[node].copy() if node in replacements else node)
                owner = refs[0].split(".", 1)[0]
                model = graph.get_model(owner)
                index = len(keys)
                while model.get_dimension(name := f"sd_group_key_{index}") or model.get_metric(name):
                    index += 1
                dimension = Dimension(name=name, type="categorical", sql=source.sql(dialect=self.dialect))
                graph.models[model.name] = model.model_copy(update={"dimensions": [*model.dimensions, dimension]})
                keys[expression] = f"{owner}.{name}"
            resolved.append(self._column_expression_for_ref(keys[expression]))
        if group_all:
            return keys, None
        normalized = parsed.copy()
        normalized.set("group", exp.Group(expressions=resolved))
        return keys, normalized

    def _rewrite_expression_query(
        self,
        parsed: exp.Select,
        extra_filters: list[str] | None = None,
        *,
        island_plan: SemanticQueryPlan | None = None,
    ) -> str:
        """Compile semantic dependencies, then evaluate SQL expressions over the result."""
        from copy import copy

        from sqlctx.core.metric import Metric

        # Never publish temporary dimensions or metrics on the shared graph.
        graph = copy(self.graph)
        graph.models = self.graph.models.copy()
        group_keys, normalized_group = self._expression_group_keys(parsed, graph)

        metrics: list[str] = []
        dimensions: list[str] = []
        aliases: dict[str, str] = {}
        ref_aliases: dict[str, str] = {}
        projection_aliases: dict[str, exp.Expression] = {}
        alias_index = 0
        adhoc_index = 0

        def next_alias(prefix: str = "__sd_expr") -> str:
            nonlocal alias_index
            value = f"{prefix}_{alias_index}"
            alias_index += 1
            return value

        def add_ref(ref: str) -> str:
            if ref not in ref_aliases:
                ref_aliases[ref] = next_alias("__sd_field")
                aliases[ref] = ref_aliases[ref]
                if ref not in group_keys.values() and self._projection_is_metric(ref):
                    metrics.append(ref)
                else:
                    dimensions.append(ref)
            return ref_aliases[ref]

        def normalize_adhoc_metric_sql(node: exp.Expression, model_name: str) -> str:
            metric_expr = node.copy()
            for column in metric_expr.find_all(exp.Column):
                if column.table:
                    resolved_model = getattr(self, "table_aliases", {}).get(column.table, column.table)
                    if resolved_model == model_name:
                        column.set("table", None)
            return metric_expr.sql(dialect=self.dialect)

        def ad_hoc_metric_model(node: exp.Expression) -> str:
            if not self.inferred_table or self.inferred_table == "metrics":
                raise ValueError("Ad hoc aggregate expressions require a single semantic model in FROM")

            referenced_models = set()
            for column in node.find_all(exp.Column):
                if column.table:
                    referenced_models.add(getattr(self, "table_aliases", {}).get(column.table, column.table))
                else:
                    referenced_models.add(self.inferred_table)

            if not referenced_models:
                return self.inferred_table

            if len(referenced_models) != 1:
                raise ValueError("Ad hoc aggregate expressions can only reference one semantic model")

            model_name = next(iter(referenced_models))
            if model_name != self.inferred_table:
                raise ValueError(
                    "Ad hoc aggregate expressions can only reference columns from the base semantic model. "
                    f"Define a metric on '{model_name}' to aggregate joined-model columns."
                )

            return model_name

        def add_adhoc_metric(node: exp.Expression) -> str:
            nonlocal adhoc_index
            model_name = ad_hoc_metric_model(node)

            # The generated temporary metric name is always public, so the
            # generator's normal visibility check cannot see fields referenced
            # inside its SQL. Validate those original semantic references before
            # replacing the aggregate with a temporary metric.
            if self.enforce_visibility:
                from sqlctx.core.security import enforce_field_visibility

                referenced_fields = [
                    ref for column in node.find_all(exp.Column) if (ref := self._resolve_column(column)) is not None
                ]
                enforce_field_visibility(self.graph, referenced_fields, None)

            metric_name = f"__adhoc_metric_{adhoc_index}"
            adhoc_index += 1
            metric = Metric(name=metric_name, sql=normalize_adhoc_metric_sql(node, model_name))
            if isinstance(node, exp.Filter) or not metric.agg:
                # Filtered aggregates and aggregates without a shorthand (e.g.
                # COVAR_POP) still consume physical columns, even when a computed
                # dimension has the same name. Keep the whole aggregate on that path.
                metric.sql_is_complete = True
            model = graph.get_model(model_name)
            graph.models[model.name] = model.model_copy(update={"metrics": [*model.metrics, metric]})
            ref = f"{model_name}.{metric_name}"
            metrics.append(ref)
            alias = next_alias("__sd_metric")
            aliases[ref] = alias
            return alias

        def transform_for_outer(
            expression: exp.Expression, *, ordering: bool = False, having: bool = False
        ) -> exp.Expression:
            rewritten = expression.copy()

            def replace_node(node: exp.Expression) -> exp.Expression:
                if isinstance(node, (exp.Select, exp.Subquery)):
                    # A replacement copy stops SQLGlot's transform from entering
                    # the nested scope, whose physical bindings must survive.
                    return node.copy()
                if isinstance(node, exp.Window):
                    # Window functions evaluate over the outer post-aggregation
                    # result, so their function head (e.g. SUM(...) OVER (...))
                    # must NOT be rewritten into an ad-hoc inner aggregate.
                    win = node.copy()
                    head = win.this
                    # FILTER decorates the window aggregate. Its predicate reads
                    # grouped values just like the function arguments.
                    if isinstance(head, exp.Filter):
                        head.set("expression", transform_for_outer(head.expression, ordering=ordering, having=having))
                        head = head.this
                    for child in list(head.iter_expressions()):
                        child.replace(transform_for_outer(child, ordering=ordering, having=having))
                    for arg_key in ("partition_by", "order"):
                        arg_val = win.args.get(arg_key)
                        if isinstance(arg_val, exp.Expression):
                            win.set(arg_key, transform_for_outer(arg_val, ordering=ordering, having=having))
                        elif isinstance(arg_val, list):
                            win.set(
                                arg_key,
                                [
                                    transform_for_outer(v, ordering=ordering, having=having)
                                    if isinstance(v, exp.Expression)
                                    else v
                                    for v in arg_val
                                ],
                            )
                    return win
                if isinstance(node, exp.Filter) and isinstance(node.this, exp.AggFunc):
                    return exp.column(add_adhoc_metric(node))
                if isinstance(node, exp.AggFunc):
                    return exp.column(add_adhoc_metric(node))
                if group_keys and node in group_keys:
                    return exp.column(add_ref(group_keys[node]))
                if isinstance(node, exp.Column):
                    if having and not node.table and node.name in projection_aliases:
                        return exp.Paren(this=projection_aliases[node.name].copy())
                    if ordering and not node.table and node.name in projection_aliases:
                        return node
                    ref = self._resolve_column(node)
                    if not ref:
                        raise ValueError(f"Cannot resolve column: {node.sql(dialect=self.dialect)}")
                    return exp.column(add_ref(ref))
                return node

            return rewritten.transform(replace_node)

        outer_projections: list[exp.Expression] = []
        for projection in parsed.expressions:
            node = self._projection_expression(projection)
            if isinstance(node, exp.Star):
                raise ValueError("SELECT * is not supported in semantic expression queries")
            outer_expr = transform_for_outer(node)
            alias = projection.alias
            if not alias and isinstance(node, exp.Column):
                alias = node.name
            if not alias and isinstance(node, exp.AggFunc):
                alias = node.key.lower()
            if alias:
                projection_aliases[alias] = outer_expr
                outer_expr = exp.alias_(outer_expr, alias)
            outer_projections.append(outer_expr)

        if normalized_group is not None:
            self._validate_root_group_by(normalized_group, dimensions, {})
        selected_dimensions = len(dimensions)
        order = parsed.args.get("order")
        outer_order = transform_for_outer(order, ordering=True) if order else None
        if parsed.args.get("group") and len(dimensions) != selected_dimensions:
            raise QueryValidationError("ORDER BY cannot introduce dimensions outside GROUP BY")

        filters = [*self._extract_filters(parsed), *(extra_filters or [])]
        outer_filter = None
        if having := parsed.args.get("having"):
            having_columns = list(self._columns_without_nested_scopes(having))
            if (
                not parsed.args.get("group")
                or not having_columns
                or group_keys
                or having.find(exp.AggFunc)
                or any(not column.table and column.name in projection_aliases for column in having_columns)
            ):
                before = len(dimensions)
                outer_filter = transform_for_outer(having.this, having=True)
                if len(dimensions) != before:
                    raise QueryValidationError("HAVING cannot introduce dimensions outside GROUP BY")
            else:
                normalized_having = self._normalize_source_aliases(having.this.copy())
                filters.extend(self._filters_from_expression(self._qualify_root_filter_expression(normalized_having)))

        outer_qualify = None
        if qualify := parsed.args.get("qualify"):
            outer_qualify = transform_for_outer(qualify.this, having=True)

        distinct_clause = ""
        if distinct_node := parsed.args.get("distinct"):
            if isinstance(distinct_node, exp.Distinct) and distinct_node.args.get("on"):
                on_expr = transform_for_outer(distinct_node.args["on"], ordering=True)
                distinct_clause = f" DISTINCT ON ({on_expr.sql(dialect=self.dialect)})"
            else:
                distinct_clause = " DISTINCT"

        generator = SQLGenerator(
            graph,
            dialect=self.dialect,
            enforce_visibility=self.enforce_visibility,
            allow_non_additive_unsafe=self.allow_non_additive_unsafe,
        )
        inner_sql = generator.generate(
            metrics=metrics,
            dimensions=dimensions,
            filters=filters,
            aliases=aliases,
            user_attributes=getattr(self, "_rewrite_user_attributes", None),
            _query_ctes=self._query_ctes_in_scope(parsed),
            _explicit_projection=True,
        )

        if island_plan is not None:
            island_plan.metrics = metrics
            island_plan.dimensions = dimensions
            island_plan.filters = filters
            island_plan.row_filters, island_plan.aggregate_filters = self._stage_semantic_filters(filters)
        projection_sql = ",\n  ".join(projection.sql(dialect=self.dialect) for projection in outer_projections)
        outer_sql = f"SELECT{distinct_clause}\n  {projection_sql}\nFROM (\n{inner_sql}\n) AS __sdq"
        if outer_filter is not None:
            outer_sql += "\nWHERE " + outer_filter.sql(dialect=self.dialect)
        if outer_qualify is not None:
            outer_sql += "\nQUALIFY " + outer_qualify.sql(dialect=self.dialect)
        if outer_order:
            outer_sql += "\n" + outer_order.sql(dialect=self.dialect)
        if parsed.args.get("limit") or parsed.args.get("offset"):
            return self._restore_pagination(outer_sql, parsed)
        return outer_sql

    def _projection_is_metric(self, ref: str) -> bool:
        """Bind a SELECT or ORDER BY field. Only dimensions can have a time grain."""
        if ref in self.graph.metrics:
            return True
        if "." not in ref:
            raise QueryValidationError(f"Field '{ref}' not found as a graph-level metric")
        name, field = ref.split(".", 1)
        try:
            model = self.graph.get_model(name)
        except KeyError as error:
            raise QueryValidationError(f"Model '{name}' not found") from error
        if model.get_metric(field):
            return True
        base, _, grain = field.rpartition("__")
        if base and grain in DATE_GRANULARITIES | {"second", "minute", "hour"}:
            field = base
        if model.get_dimension(field):
            return False
        raise QueryValidationError(
            f"Field '{ref}' not found. Must be a metric, measure, or dimension in model '{name}'"
        )

    def _extract_metrics_and_dimensions(self, select: exp.Select) -> tuple[list[str], list[str], dict[str, str]]:
        """Extract metrics and dimensions from SELECT clause.

        Args:
            select: Parsed SELECT statement

        Returns:
            Tuple of (metrics, dimensions, aliases)
            where aliases is a dict mapping field reference to custom alias
        """
        metrics = []
        dimensions = []
        aliases = {}

        for projection in select.expressions:
            # Handle SELECT *
            if isinstance(projection, exp.Star):
                # Expand to all fields from the inferred table
                if not self.inferred_table:
                    raise ValueError("SELECT * requires a FROM clause with a single table")

                # FROM metrics: expand to all metrics/dimensions from all models
                if self.inferred_table == "metrics":
                    raise ValueError(
                        "SELECT * is not supported with FROM metrics.\n"
                        "You must explicitly select fields, e.g.:\n"
                        "  SELECT orders.revenue, customers.region FROM metrics"
                    )

                model = self.graph.get_model(self.inferred_table)

                # Add all dimensions
                for dim in model.dimensions:
                    dimensions.append(f"{self.inferred_table}.{dim.name}")

                # Add all measures as metrics
                for measure in model.metrics:
                    metrics.append(f"{self.inferred_table}.{measure.name}")

                continue

            # Get column name and alias
            custom_alias = None
            if isinstance(projection, exp.Alias):
                column = projection.this
                custom_alias = projection.alias
            else:
                column = projection

            # Skip literal values
            if isinstance(column, exp.Literal):
                raise ValueError(
                    "Literal values in SELECT are not supported in semantic layer queries.\n"
                    "Only metrics and dimensions can be selected."
                )

            # Extract table.column reference
            ref = self._resolve_column(column)
            if not ref:
                raise ValueError(f"Cannot resolve column: {column.sql(dialect=self.dialect)}")

            # Store custom alias if provided
            if custom_alias:
                aliases[ref] = custom_alias

            if self._projection_is_metric(ref):
                metrics.append(ref)
            else:
                dimensions.append(ref)

        return metrics, dimensions, aliases

    def _extract_filters(self, select: exp.Select) -> list[str]:
        """Extract filters from WHERE clause.

        Args:
            select: Parsed SELECT statement

        Returns:
            List of filter expressions
        """
        if not select.args.get("where"):
            return []

        where = self._normalize_source_aliases(select.args["where"].this.copy())
        where = self._qualify_root_filter_expression(where)

        # Handle compound conditions (AND/OR)
        if isinstance(where, (exp.And, exp.Or)):
            return self._extract_compound_filters(where)

        # Single condition
        return [where.sql(dialect=self.dialect)]

    def _qualify_root_filter_expression(self, expression: exp.Expression) -> exp.Expression:
        default_model = getattr(self, "inferred_table", None)
        if default_model not in self.graph.models:
            return expression

        model = self.graph.get_model(default_model)

        def qualify(node: exp.Expression) -> exp.Expression:
            if isinstance(node, exp.Select):
                return node
            if isinstance(node, exp.Subquery):
                return node
            if isinstance(node, exp.Column) and not node.table:
                field_name = node.name
                base_field_name = field_name.rsplit("__", 1)[0] if "__" in field_name else field_name
                if model.get_dimension(base_field_name) or model.get_metric(base_field_name):
                    node.set("table", exp.to_identifier(default_model))
                return node

            for key, value in list(node.args.items()):
                if isinstance(value, exp.Expression):
                    node.set(key, qualify(value))
                elif isinstance(value, list):
                    node.set(
                        key,
                        [qualify(item) if isinstance(item, exp.Expression) else item for item in value],
                    )
            return node

        return qualify(expression)

    def _stage_semantic_filters(self, filters: list[str]) -> tuple[list[str], list[str]]:
        row_filters: list[str] = []
        aggregate_filters: list[str] = []
        for filter_expr in filters:
            if self._semantic_filter_references_metric(filter_expr):
                aggregate_filters.append(filter_expr)
            else:
                row_filters.append(filter_expr)
        return row_filters, aggregate_filters

    def _semantic_filter_references_metric(self, filter_expr: str) -> bool:
        if not self._filter_may_reference_metric(filter_expr):
            return False

        try:
            parsed = parse_fragment(filter_expr, self.dialect)
        except SqlglotError:
            return False

        for column in parsed.find_all(exp.Column):
            table_name = column.table.replace("_cte", "") if column.table else None
            field_name = column.name.rsplit("__", 1)[0] if "__" in column.name else column.name
            if table_name and table_name in self.graph.models:
                model = self.graph.get_model(table_name)
                if model.get_metric(field_name):
                    return True
            elif not table_name:
                if field_name in self.graph.metrics:
                    return True
                inferred_table = getattr(self, "inferred_table", None)
                if inferred_table in self.graph.models:
                    model = self.graph.get_model(inferred_table)
                    if model.get_metric(field_name):
                        return True
        return False

    def _filter_may_reference_metric(self, filter_expr: str) -> bool:
        lower_filter = filter_expr.lower()
        for metric_name in self.graph.metrics:
            if metric_name.lower() in lower_filter:
                return True
        for model in self.graph.models.values():
            for metric in model.metrics:
                if metric.name.lower() in lower_filter:
                    return True
        return False

    def _extract_compound_filters(self, condition: exp.Expression) -> list[str]:
        """Extract filters from compound AND/OR conditions.

        Args:
            condition: Compound condition (AND/OR)

        Returns:
            List of filter expressions
        """
        filters = []

        if isinstance(condition, exp.And):
            # Split AND into separate filters
            for expr in [condition.left, condition.right]:
                if isinstance(expr, (exp.And, exp.Or)):
                    filters.extend(self._extract_compound_filters(expr))
                else:
                    filters.append(expr.sql(dialect=self.dialect))
        elif isinstance(condition, exp.Or):
            # OR must stay together as single filter
            filters.append(condition.sql(dialect=self.dialect))
        else:
            filters.append(condition.sql(dialect=self.dialect))

        return filters

    @staticmethod
    def _semantic_order_field(name: str, order: exp.Ordered) -> str:
        descending = bool(order.args.get("desc"))
        suffix = "DESC" if descending else "ASC"
        # SQLGlot resolves the source dialect's default. Structured queries
        # sort NULL low, so preserve SQL ordering when those defaults differ.
        nulls_first = order.args.get("nulls_first")
        if nulls_first is not None and nulls_first == descending:
            suffix += " NULLS FIRST" if nulls_first else " NULLS LAST"
        return f"{name} {suffix}"

    def _extract_order_by(self, select: exp.Select) -> list[str] | None:
        """Bind projected sort keys without losing qualifiers on other fields."""
        if not select.args.get("order"):
            return None

        order_expressions = []
        for order_expr in select.args["order"].expressions:
            expression = order_expr.this if isinstance(order_expr, exp.Ordered) else order_expr
            if isinstance(expression, exp.Column):
                col_name = self._projected_order_key(select, expression)
                if col_name is None:
                    raise QueryValidationError(f"Unbound ORDER BY field '{expression.name}'")
            else:
                col_name = self._normalize_source_aliases(expression).sql(dialect=self.dialect)
            if isinstance(order_expr, exp.Ordered):
                col_name = self._semantic_order_field(col_name, order_expr)
            order_expressions.append(col_name)

        return order_expressions if order_expressions else None

    @staticmethod
    def _pagination_integer(clause: exp.Expression | None) -> int | None:
        """Only simple integer bounds can be pushed to the structured planner."""
        if clause is None:
            return None
        options = clause.args.get("limit_options")
        if options and (options.args.get("percent") or options.args.get("with_ties")):
            return None
        value = clause.args.get("count") if isinstance(clause, exp.Fetch) else clause.expression
        return int(value.this) if isinstance(value, exp.Literal) and value.is_int else None

    def _extract_limit(self, select: exp.Select) -> int | None:
        return self._pagination_integer(select.args.get("limit"))

    def _extract_offset(self, select: exp.Select) -> int | None:
        return self._pagination_integer(select.args.get("offset"))

    def _has_expression_pagination(self, select: exp.Select) -> bool:
        return any(
            clause is not None and self._pagination_integer(clause) is None
            for clause in (select.args.get("limit"), select.args.get("offset"))
        )

    def _restore_pagination(self, sql: str, select: exp.Select) -> str:
        # SQL bounds can be expressions, including invalid values that the
        # database must reject. Never turn such queries into unbounded reads.
        generated = parse_fragment(sql, self.dialect)
        for key in ("limit", "offset"):
            if clause := select.args.get(key):
                generated.set(key, clause.copy())
        return generated.sql(dialect=self.dialect)

    def _extract_from_table(self, select: exp.Select) -> str | None:
        """Extract table name from FROM clause if there's only one table.

        Args:
            select: Parsed SELECT statement

        Returns:
            Table name or None if multiple tables or no FROM.
            Returns "metrics" if FROM metrics (special generic semantic layer table)
        """
        from_clause = select.args.get("from_")
        if not from_clause:
            return None

        # Get the table expression
        table_expr = from_clause.this
        if isinstance(table_expr, exp.Table):
            table_name = table_expr.name
            resolved = self._resolve_model_name(table_expr.this)
            return resolved if resolved is not None else table_name

        return None

    def _resolve_column(self, column: exp.Expression) -> str | None:
        """Resolve column reference to model.field format.

        Args:
            column: Column expression

        Returns:
            Reference like "orders.revenue" or "orders.order_date__day" or None
        """
        if isinstance(column, exp.Column):
            table = column.table
            name = column.name

            if table:
                table = getattr(self, "table_aliases", {}).get(table, table)
                # Explicit table.column (may include __granularity suffix)
                return f"{table}.{name}"
            else:
                # Try to infer from single FROM table
                if self.inferred_table:
                    # FROM metrics allows unqualified top-level metrics
                    if self.inferred_table == "metrics":
                        # Check if this is a top-level/graph metric
                        if name in self.graph.metrics:
                            # Top-level metric, return as-is (no model prefix)
                            return name
                        else:
                            raise ValueError(
                                f"Column '{name}' must be fully qualified when using FROM metrics.\n"
                                f"Use model.{name} for model-level metrics, or define '{name}' as a graph-level metric.\n\n"
                                f"Example: SELECT orders.revenue, total_orders FROM metrics"
                            )
                    # Column name may include __granularity suffix (e.g., order_date__day)
                    return f"{self.inferred_table}.{name}"
                else:
                    raise ValueError(f"Column '{name}' must have table prefix (e.g., orders.{name})")

        # Handle aggregate functions - must be pre-defined as measures
        if isinstance(column, exp.Func):
            func_sql = column.sql(dialect=self.dialect)
            func_name = column.key.upper()

            # Extract the expression being aggregated
            if column.args.get("this"):
                arg = column.args["this"]
                # Handle both expression objects and strings
                if isinstance(arg, str):
                    arg_sql = arg
                elif isinstance(arg, exp.Star):
                    arg_sql = "*"
                else:
                    arg_sql = arg.sql(dialect=self.dialect)
            else:
                arg_sql = "*"

            # Provide helpful error with YAML example (use wording expected by docs/tests)
            raise ValueError(
                f"Aggregate functions must be defined as a metric.\n\n"
                f"To use {func_sql}, add to your model:\n\n"
                f"measures:\n"
                f"  - name: my_metric\n"
                f"    agg: {func_name.lower()}\n"
                f"    expr: {arg_sql}\n\n"
                f"Then query with: SELECT my_metric FROM {self.inferred_table or 'your_model'}"
            )

        return None
