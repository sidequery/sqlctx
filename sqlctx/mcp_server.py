"""MCP server for sqlctx semantic layer."""

import json
import re
from contextvars import ContextVar
from datetime import UTC, date, datetime, time
from decimal import Decimal
from functools import wraps
from pathlib import Path
from time import perf_counter
from typing import Any, Literal

from mcp.server.fastmcp import FastMCP

from sqlctx.core.semantic_layer import SemanticLayer
from sqlctx.loaders import load_from_directory
from sqlctx.server.common import (
    check_response_size,
    execute_bounded,
    native_server_module,
    normalize_sql_query,
    run_bounded_task,
    run_query_in_worker,
)
from sqlctx.server.common import validate_filter_expression as _validate_filter

SQLCTX_MCP_INSTRUCTIONS = """
sqlctx is the authoritative semantic layer for analytical questions. Discover
and reuse existing metrics, dimensions, and segments before constructing equivalent
logic. Start with search_semantic_catalog, inspect relevant definitions with
explain_metric or get_models, and prefer run_query over run_sql when the structured
query can express the request.

Promote durable, reusable business meaning into the semantic model; keep one-off
filters, groupings, and exploratory calculations in the query. If the requested
business concept is not modeled, do not silently recreate it in SQL. Return a
semantic_gap object with requested_concept, why_missing, reusable,
recommended_action (model_metric, query_only, or clarify), and an optional
proposed_definition. Coding clients may then update the source_file reported by
get_models, validate the model, and retry the semantic query.
""".strip()

# Global semantic layer instance
_layer: SemanticLayer | None = None
_apps_enabled: bool = False
# Static identity belongs only to local stdio. HTTP tools use request-local
# context, including an explicit None identity for unauthenticated attributes.
_user_attributes: dict | None = None
_request_context: ContextVar[tuple[SemanticLayer, dict | None] | None] = ContextVar("mcp_request", default=None)


def initialize_layer(
    directory: str,
    db_path: str | None = None,
    connection: str | None = None,
    init_sql: list[str] | None = None,
    user_attributes: dict | None = None,
    enforce_visibility: bool = False,
) -> SemanticLayer:
    """Initialize the semantic layer with models from directory."""
    global _layer, _user_attributes

    # Use explicit connection string, or build one from db_path
    if connection is None and db_path:
        if db_path == ":memory:":
            connection = "duckdb:///:memory:"
        else:
            from sqlctx.paths import duckdb_file_url

            connection = duckdb_file_url(Path(db_path).absolute())

    _layer = SemanticLayer(
        connection=connection,
        init_sql=init_sql,
        enforce_visibility=enforce_visibility,
    )
    load_from_directory(_layer, directory)
    _user_attributes = user_attributes
    return _layer


def get_layer() -> SemanticLayer:
    """Get the initialized semantic layer."""
    context = _request_context.get()
    if context is not None:
        return context[0]
    if _layer is None:
        raise RuntimeError(
            "Semantic layer not initialized. The MCP server must be started via "
            "'sqlctx server mcp <directory>' which loads models before serving."
        )
    return _layer


def get_user_attributes() -> dict | None:
    """Return HTTP request attributes, or the static local stdio identity."""
    context = _request_context.get()
    return context[1] if context is not None else _user_attributes


def _convert_to_json_compatible(value: Any) -> Any:
    """Convert value to JSON-compatible type.

    Handles Decimal, date, datetime, and other non-JSON-serializable types
    from database results.
    """
    if isinstance(value, Decimal):
        return float(value)
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, time):
        return value.isoformat()
    return value


def _freeze_current_timestamp(filter_str: str, dialect: str | None = None, *, native=None) -> str:
    """Replace CURRENT_TIMESTAMP in an MCP filter with one UTC timestamp literal.

    Iceberg readers can prune timestamp partitions when the boundary is a literal,
    while some readers plan ``CURRENT_TIMESTAMP - INTERVAL ...`` as a runtime
    expression and scan every manifest. Freezing the stable function at request
    compilation time preserves query-start semantics and exposes a constant to the
    storage planner.
    """
    if "current_timestamp" not in filter_str.lower():
        return filter_str

    frozen_at = datetime.now(UTC)
    if native is not None:
        prefix = "SELECT 1 WHERE "
        rewritten = native.freeze_current_time(
            prefix + filter_str, dialect or "duckdb", frozen_at.isoformat(), None, timestamp_only=True
        )
        return rewritten.removeprefix(prefix)

    import sqlglot
    from sqlglot import exp

    parsed = sqlglot.parse_one(filter_str, dialect=dialect)
    literal = exp.cast(
        exp.Literal.string(frozen_at.isoformat(sep=" ", timespec="microseconds")),
        exp.DataType.Type.TIMESTAMPTZ,
    )
    rewritten = parsed.transform(lambda node: literal.copy() if isinstance(node, exp.CurrentTimestamp) else node)
    return rewritten.sql(dialect=dialect)


def _format_join_condition(model_name: str, rel, models: dict[str, Any]) -> str | None:
    related_name = rel.name
    related_model = models.get(rel.related_model)
    if not related_model:
        return None

    if rel.type == "many_to_one":
        fk = rel.foreign_key
        pk = rel.primary_key or related_model.primary_key
        return _format_join_key_pairs(model_name, _key_columns(fk), related_name, _key_columns(pk))

    if rel.type in ("one_to_many", "one_to_one"):
        if not rel.foreign_key:
            return None
        pk = rel.primary_key or models[model_name].primary_key
        return _format_join_key_pairs(related_name, _key_columns(rel.foreign_key), model_name, _key_columns(pk))

    if rel.type == "many_to_many":
        if rel.through:
            junction_model = models.get(rel.through)
            if not junction_model:
                return None
            junction_self_fk, junction_related_fk = rel.junction_keys()
            if not junction_self_fk or not junction_related_fk:
                return None
            base_pk = models[model_name].primary_key
            related_pk = rel.primary_key or related_model.primary_key
            base_condition = _format_join_key_pairs(
                model_name,
                _key_columns(base_pk),
                rel.through,
                _key_columns(junction_self_fk),
            )
            related_condition = _format_join_key_pairs(
                rel.through,
                _key_columns(junction_related_fk),
                related_name,
                _key_columns(related_pk),
            )
            if not base_condition or not related_condition:
                return None
            return f"{base_condition} AND {related_condition}"
        if rel.foreign_key:
            base_pk = models[model_name].primary_key
            return _format_join_key_pairs(
                model_name, _key_columns(base_pk), related_name, _key_columns(rel.foreign_key)
            )

    return None


def _key_columns(value: Any) -> list[str]:
    if value is None:
        return []
    if isinstance(value, list):
        return [str(column) for column in value]
    return [str(value)]


def _format_join_key_pairs(
    left_model: str,
    left_columns: list[str],
    right_model: str,
    right_columns: list[str],
) -> str | None:
    if not left_columns or len(left_columns) != len(right_columns):
        return None
    return " AND ".join(
        f"{left_model}.{left_column} = {right_model}.{right_column}"
        for left_column, right_column in zip(left_columns, right_columns, strict=True)
    )


# Create MCP server
mcp = FastMCP("sqlctx", instructions=SQLCTX_MCP_INSTRUCTIONS)


MAX_CATALOG_QUERY_CHARS = 1024
MAX_CATALOG_QUERY_TOKENS = 32
MAX_MODEL_NAMES = 200


def _is_http_request() -> bool:
    """Return True when serving a remote HTTP-mounted MCP request rather than local stdio."""
    return _request_context.get() is not None


def _visible_dimension_name(
    model: Any, name: str | list[str] | None, enforce_visibility: bool
) -> str | list[str] | None:
    from sqlctx.core.introspection import visible_key_value

    return visible_key_value(model, name, enforce_visibility)


@mcp.tool(structured_output=False)
def search_semantic_catalog(
    query: str,
    kinds: list[Literal["model", "dimension", "metric", "segment"]] = [],
    limit: int = 20,
) -> dict[str, Any]:
    """Search models and fields before constructing a semantic query.

    Performs case-insensitive lexical search across names, qualified names, labels,
    descriptions, tables, and SQL definitions. Results include enough metadata to
    choose relevant models; use get_models for complete definitions before querying.

    Args:
        query: Words or a phrase to find, such as "repayment rate" or "revenue".
        kinds: Optional result kinds to include. Empty includes all kinds.
        limit: Maximum number of ranked results to return (1-100).

    Returns:
        Ranked catalog results with kind, name, qualified_name, model, description,
        and source metadata when available.
    """
    from sqlctx.core.introspection import (
        _expression_references_hidden,
        accessible_model_names,
        metric_is_accessible,
    )

    if len(query) > MAX_CATALOG_QUERY_CHARS:
        raise ValueError(f"query exceeds maximum length of {MAX_CATALOG_QUERY_CHARS} characters")

    def normalize(value: str) -> str:
        return " ".join(re.findall(r"[^\W_]+", value.lower()))

    def token_matches(query_token: str, candidate_token: str) -> bool:
        """Match whole tokens and useful prefixes, never arbitrary substrings."""
        return candidate_token == query_token or candidate_token.startswith(query_token)

    def phrase_matches(query_tokens: list[str], candidate_tokens: list[str]) -> bool:
        """Return whether query tokens match a contiguous candidate phrase."""
        phrase_length = len(query_tokens)
        for start in range(len(candidate_tokens) - phrase_length + 1):
            window = candidate_tokens[start : start + phrase_length]
            if all(
                token_matches(query_token, candidate_token)
                for query_token, candidate_token in zip(query_tokens, window)
            ):
                return True
        return False

    normalized_query = normalize(query)
    if not normalized_query:
        raise ValueError("query must contain at least one non-whitespace character")
    tokens = normalized_query.split()
    if len(tokens) > MAX_CATALOG_QUERY_TOKENS:
        raise ValueError(f"query exceeds maximum of {MAX_CATALOG_QUERY_TOKENS} search tokens")
    if not 1 <= limit <= 100:
        raise ValueError("limit must be between 1 and 100")

    allowed_kinds = {"model", "dimension", "metric", "segment"}
    requested_kinds = set(kinds) if kinds else allowed_kinds
    invalid_kinds = requested_kinds - allowed_kinds
    if invalid_kinds:
        invalid = ", ".join(sorted(invalid_kinds))
        raise ValueError(f"Unknown catalog kinds: {invalid}")

    layer = get_layer()
    accessible = accessible_model_names(layer.graph, get_user_attributes())
    include_source_file = not _is_http_request()
    candidates: list[dict[str, Any]] = []

    def add_candidate(
        *,
        kind: str,
        name: str,
        qualified_name: str,
        model_name: str | None = None,
        description: str | None = None,
        label: str | None = None,
        sql: str | None = None,
        field_type: str | None = None,
        source_file: str | None = None,
        source_format: str | None = None,
        table: str | None = None,
    ) -> None:
        if kind not in requested_kinds:
            return

        searchable_values = [qualified_name, name, model_name, description, label, sql, table]
        normalized_values = [normalize(str(value)) for value in searchable_values if value]
        searchable_tokens = [token for value in normalized_values for token in value.split()]
        matched_tokens = [
            token
            for token in tokens
            if any(token_matches(token, candidate_token) for candidate_token in searchable_tokens)
        ]
        if not matched_tokens:
            return

        normalized_name = normalize(name)
        normalized_qualified = normalize(qualified_name)
        score = sum(
            sum(token_matches(token, candidate_token) for candidate_token in searchable_tokens)
            for token in matched_tokens
        )
        score += len(matched_tokens) * 5
        score += round(20 * len(matched_tokens) / len(tokens))
        if normalized_query == normalized_qualified:
            score += 100
        elif normalized_query == normalized_name:
            score += 80
        elif normalized_name.startswith(normalized_query):
            score += 40
        if any(phrase_matches(tokens, value.split()) for value in normalized_values):
            score += 20

        result: dict[str, Any] = {
            "kind": kind,
            "name": name,
            "qualified_name": qualified_name,
            "score": score,
            "matched_tokens": matched_tokens,
        }
        if model_name:
            result["model"] = model_name
        if description:
            result["description"] = description
        if label:
            result["label"] = label
        if field_type:
            result["type"] = field_type
        if table:
            result["table"] = table
        if include_source_file and source_file:
            result["source_file"] = source_file
        if source_format:
            result["source_format"] = source_format
        candidates.append(result)

    for model_name, model in layer.graph.models.items():
        if model_name not in accessible:
            continue
        source_file = getattr(model, "_source_file", None)
        source_format = getattr(model, "_source_format", None)
        add_candidate(
            kind="model",
            name=model_name,
            qualified_name=model_name,
            description=model.description,
            table=model.table,
            sql=model.sql,
            source_file=source_file,
            source_format=source_format,
        )
        for dimension in model.dimensions:
            if layer.enforce_visibility and not getattr(dimension, "public", True):
                continue
            add_candidate(
                kind="dimension",
                name=dimension.name,
                qualified_name=f"{model_name}.{dimension.name}",
                model_name=model_name,
                description=dimension.description,
                label=dimension.label,
                sql=dimension.sql,
                field_type=dimension.type,
                source_file=source_file,
                source_format=source_format,
            )
        for metric in model.metrics:
            if layer.enforce_visibility and not getattr(metric, "public", True):
                continue
            metric_sql = metric.sql
            if metric_sql and _expression_references_hidden(
                metric_sql,
                layer.graph,
                default_model=model_name,
                enforce_visibility=layer.enforce_visibility,
                accessible_models=accessible,
            ):
                metric_sql = None
            add_candidate(
                kind="metric",
                name=metric.name,
                qualified_name=f"{model_name}.{metric.name}",
                model_name=model_name,
                description=metric.description,
                label=metric.label,
                sql=metric_sql,
                field_type=metric.type or metric.agg,
                source_file=source_file,
                source_format=source_format,
            )
        for segment in model.segments:
            if layer.enforce_visibility and not getattr(segment, "public", True):
                continue
            seg_sql = (
                None
                if (
                    segment.sql
                    and _expression_references_hidden(
                        segment.sql,
                        layer.graph,
                        default_model=model_name,
                        enforce_visibility=layer.enforce_visibility,
                        accessible_models=accessible,
                    )
                )
                else segment.sql
            )
            add_candidate(
                kind="segment",
                name=segment.name,
                qualified_name=f"{model_name}.{segment.name}",
                model_name=model_name,
                description=segment.description,
                sql=seg_sql,
                source_file=source_file,
                source_format=source_format,
            )

    model_metric_ids = {id(metric) for model in layer.graph.models.values() for metric in model.metrics}
    for metric_name, metric in layer.graph.metrics.items():
        # Conversion/retention metrics attached to a model are also registered on
        # the graph for query resolution. Search should surface their qualified
        # model entry once, not a second unqualified duplicate.
        if id(metric) in model_metric_ids:
            continue
        if layer.enforce_visibility and not getattr(metric, "public", True):
            continue
        if not metric_is_accessible(metric, layer.graph, accessible):
            continue
        metric_sql = metric.sql
        if metric_sql and _expression_references_hidden(
            metric_sql,
            layer.graph,
            enforce_visibility=layer.enforce_visibility,
            accessible_models=accessible,
        ):
            metric_sql = None
        add_candidate(
            kind="metric",
            name=metric_name,
            qualified_name=metric_name,
            description=metric.description,
            label=metric.label,
            sql=metric_sql,
            field_type=metric.type,
        )

    exact_candidates = [
        candidate
        for candidate in candidates
        if candidate["kind"] != "model"
        and (
            normalize(candidate["qualified_name"]) == normalized_query
            or normalize(candidate["name"]) == normalized_query
        )
    ]
    if exact_candidates:
        candidates = exact_candidates
    candidates.sort(key=lambda result: (-result["score"], result["kind"], result["qualified_name"]))
    total = len(candidates)
    response = {
        "query": query,
        "kinds": sorted(requested_kinds),
        "results": candidates[:limit],
        "result_count": min(total, limit),
        "total_matches": total,
        "truncated": total > limit,
    }
    check_response_size(response)
    return response


def _resolve_metric_dependency(
    dependency: str,
    *,
    model_name: str | None,
    layer: SemanticLayer,
) -> tuple[str | None, Any] | None:
    """Resolve a dependency using its metric's model before graph-level names."""
    graph = layer.graph
    if "." in dependency:
        try:
            return graph.resolve_metric_reference(dependency)
        except KeyError:
            return None

    if model_name:
        model = graph.models.get(model_name)
        metric = model.get_metric(dependency) if model else None
        if metric:
            return model_name, metric

    try:
        return graph.resolve_metric_reference(dependency)
    except KeyError:
        return None


def _qualified_metric_name(model_name: str | None, metric: Any, fallback: str) -> str:
    return f"{model_name}.{metric.name}" if model_name else fallback


def _recover_model_metric_owner(metric: Any, layer: SemanticLayer) -> str | None:
    """Return the model that owns a graph-registered model metric, if any."""
    for candidate_model_name, model in layer.graph.models.items():
        if any(candidate is metric for candidate in model.metrics):
            return candidate_model_name
    return None


def _metric_expression(metric: Any) -> str | None:
    """Return a concise human-readable expression without compiling a query."""
    if metric.type == "ratio" and metric.numerator and metric.denominator:
        return f"{metric.numerator} / {metric.denominator}"
    if metric.sql:
        if metric.agg:
            return metric.to_sql()
        return metric.sql
    if metric.agg:
        return metric.to_sql()
    return None


@mcp.tool(structured_output=False)
def explain_metric(metric_name: str) -> dict[str, Any]:
    """Explain one metric's definition, dependencies, and source provenance.

    Use after search_semantic_catalog to confirm that an existing metric matches
    the requested business concept before querying it. Dependencies are returned
    as canonical qualified names when resolvable, and source_models includes the
    transitive model lineage of graph-level or derived metrics.

    Args:
        metric_name: Qualified model metric or graph-level metric name.

    Returns:
        Metric definition, direct dependencies, source models, and source metadata.
    """
    from sqlctx.core.introspection import (
        accessible_model_names,
        canonical_model_name,
        filter_visible_filters,
        metric_is_accessible,
    )

    layer = get_layer()
    accessible = accessible_model_names(layer.graph, get_user_attributes())
    try:
        model_name, metric = layer.graph.resolve_metric_reference(metric_name)
    except KeyError as exc:
        raise ValueError(f"Metric '{metric_name}' not found") from exc

    if model_name is None:
        model_name = _recover_model_metric_owner(metric, layer)

    if layer.enforce_visibility and not getattr(metric, "public", True):
        raise ValueError(f"Metric '{metric_name}' not found")
    if not metric_is_accessible(metric, layer.graph, accessible, owner_model=model_name):
        raise ValueError(f"Metric '{metric_name}' not found")

    direct_dependencies = metric.get_dependencies(layer.graph, model_name)
    canonical_dependencies: list[str] = []
    source_models: set[str] = {model_name} if model_name else set()
    hidden_dependency_count = 0

    def collect_sources(
        dependency_name: str,
        dependency_model: str | None,
        dependency_metric: Any,
        visited: set[tuple[str | None, int]],
    ) -> None:
        nonlocal hidden_dependency_count
        identity = (dependency_model, id(dependency_metric))
        if identity in visited:
            return
        visited.add(identity)
        if (dependency_model is not None and canonical_model_name(layer.graph, dependency_model) not in accessible) or (
            layer.enforce_visibility and not getattr(dependency_metric, "public", True)
        ):
            hidden_dependency_count += 1
            return
        if dependency_model:
            source_models.add(dependency_model)
        for nested_name in dependency_metric.get_dependencies(layer.graph, dependency_model):
            nested = _resolve_metric_dependency(nested_name, model_name=dependency_model, layer=layer)
            if nested:
                nested_model, nested_metric = nested
                collect_sources(nested_name, nested_model, nested_metric, visited)

    for dependency in sorted(direct_dependencies):
        resolved = _resolve_metric_dependency(dependency, model_name=model_name, layer=layer)
        if not resolved:
            canonical_dependencies.append(dependency)
            continue
        dependency_model, dependency_metric = resolved
        if (dependency_model is not None and canonical_model_name(layer.graph, dependency_model) not in accessible) or (
            layer.enforce_visibility and not getattr(dependency_metric, "public", True)
        ):
            hidden_dependency_count += 1
            continue
        canonical_dependencies.append(_qualified_metric_name(dependency_model, dependency_metric, dependency))
        collect_sources(dependency, dependency_model, dependency_metric, set())

    result: dict[str, Any] = {
        "metric": _qualified_metric_name(model_name, metric, metric_name),
        "name": metric.name,
        "depends_on": canonical_dependencies,
        "source_models": sorted(source_models),
    }
    if model_name:
        result["model"] = model_name
    if metric.type:
        result["type"] = metric.type
    if metric.agg:
        result["agg"] = metric.agg
    if not hidden_dependency_count:
        if expression := _metric_expression(metric):
            result["expression"] = expression
    if metric.description:
        result["description"] = metric.description
    if metric.label:
        result["label"] = metric.label
    visible_filters = filter_visible_filters(
        metric.filters,
        layer.graph,
        default_model=model_name,
        enforce_visibility=layer.enforce_visibility,
        accessible_models=accessible,
    )
    if visible_filters:
        result["filters"] = visible_filters
    if metric.numerator and not hidden_dependency_count:
        result["numerator"] = metric.numerator
    if metric.denominator and not hidden_dependency_count:
        result["denominator"] = metric.denominator
    if metric.base_metric and not hidden_dependency_count:
        result["base_metric"] = metric.base_metric
    if metric.comparison_type:
        result["comparison_type"] = metric.comparison_type
    if metric.format:
        result["format"] = metric.format
    if metric.value_format_name:
        result["value_format_name"] = metric.value_format_name
    if hidden_dependency_count:
        result["hidden_dependency_count"] = hidden_dependency_count

    source_owner = layer.graph.get_model(model_name) if model_name else metric
    if source_format := getattr(source_owner, "_source_format", None):
        result["source_format"] = source_format
    if not _is_http_request():
        if source_file := getattr(source_owner, "_source_file", None):
            result["source_file"] = source_file
    check_response_size(result)
    return result


@mcp.tool(structured_output=False)
def get_models(model_names: list[str]) -> dict[str, Any]:
    """Get detailed information about one or more models.

    Returns full definitions including all dimensions (with types, SQL, granularity),
    metrics (with aggregation, SQL, filters), segments, relationships with join
    conditions, and model metadata. Use get_semantic_graph first to discover model
    names, then this tool to get the details you need for query construction.

    Args:
        model_names: List of model names to retrieve details for

    Returns:
        Detailed information for each requested model, including dimensions,
        metrics, segments, relationships, and metadata.
    """
    from sqlctx.core.introspection import (
        _expression_references_hidden,
        accessible_model_names,
        filter_visible_drill_fields,
        filter_visible_filters,
        metric_ref_is_visible,
        redact_relationship_keys,
        relationship_is_visible,
    )

    if len(model_names) > MAX_MODEL_NAMES:
        raise ValueError(f"model_names exceeds maximum of {MAX_MODEL_NAMES} entries")

    layer = get_layer()
    accessible = accessible_model_names(layer.graph, get_user_attributes())
    include_source_file = not _is_http_request()
    unique_model_names = list(dict.fromkeys(model_names))

    details = []
    for model_name in unique_model_names:
        if model_name not in layer.graph.models or model_name not in accessible:
            continue

        model = layer.graph.models[model_name]

        # Get dimension details (enriched)
        dims = []
        for dim in model.dimensions:
            if layer.enforce_visibility and not getattr(dim, "public", True):
                continue
            dim_info: dict[str, Any] = {
                "name": dim.name,
                "type": dim.type,
                "sql": dim.sql,
            }
            if dim.description:
                dim_info["description"] = dim.description
            if dim.label:
                dim_info["label"] = dim.label
            if dim.granularity:
                dim_info["granularity"] = dim.granularity
            if dim.supported_granularities:
                dim_info["supported_granularities"] = dim.supported_granularities
            if dim.parent:
                hierarchy = model.get_hierarchy_path(dim.name)
                if not layer.enforce_visibility or all(
                    _visible_dimension_name(model, ancestor, True) is not None for ancestor in hierarchy
                ):
                    dim_info["parent"] = dim.parent
                    dim_info["hierarchy_path"] = hierarchy
            if dim.format:
                dim_info["format"] = dim.format
            if dim.value_format_name:
                dim_info["value_format_name"] = dim.value_format_name
            if dim.meta:
                dim_info["meta"] = dim.meta
            dims.append(dim_info)

        # Get metric details (enriched)
        metrics = []
        for metric in model.metrics:
            if layer.enforce_visibility and not getattr(metric, "public", True):
                continue
            metric_sql = metric.sql
            if metric_sql and _expression_references_hidden(
                metric_sql,
                layer.graph,
                default_model=model_name,
                enforce_visibility=layer.enforce_visibility,
                accessible_models=accessible,
            ):
                metric_sql = None
            metric_info: dict[str, Any] = {
                "name": metric.name,
                "sql": metric_sql,
            }
            if metric.agg:
                metric_info["agg"] = metric.agg
            if metric.type:
                metric_info["type"] = metric.type
            if metric.description:
                metric_info["description"] = metric.description
            if metric.label:
                metric_info["label"] = metric.label
            visible_filters = filter_visible_filters(
                metric.filters,
                layer.graph,
                default_model=model_name,
                enforce_visibility=layer.enforce_visibility,
                accessible_models=accessible,
            )
            if visible_filters:
                metric_info["filters"] = visible_filters
            if metric.format:
                metric_info["format"] = metric.format
            if metric.value_format_name:
                metric_info["value_format_name"] = metric.value_format_name
            # Ratio fields
            if metric.numerator and metric_ref_is_visible(
                layer.graph,
                metric.numerator,
                default_model=model_name,
                enforce_visibility=layer.enforce_visibility,
                accessible_models=accessible,
            ):
                metric_info["numerator"] = metric.numerator
            if metric.denominator and metric_ref_is_visible(
                layer.graph,
                metric.denominator,
                default_model=model_name,
                enforce_visibility=layer.enforce_visibility,
                accessible_models=accessible,
            ):
                metric_info["denominator"] = metric.denominator
            # Cumulative fields
            if metric.window:
                metric_info["window"] = metric.window
            if metric.grain_to_date:
                metric_info["grain_to_date"] = metric.grain_to_date
            # Time comparison fields
            if metric.base_metric and metric_ref_is_visible(
                layer.graph,
                metric.base_metric,
                default_model=model_name,
                enforce_visibility=layer.enforce_visibility,
                accessible_models=accessible,
            ):
                metric_info["base_metric"] = metric.base_metric
            if metric.comparison_type:
                metric_info["comparison_type"] = metric.comparison_type
            # Conversion fields
            if metric.entity:
                metric_info["entity"] = metric.entity
            if metric.base_event:
                metric_info["base_event"] = metric.base_event
            if metric.conversion_event:
                metric_info["conversion_event"] = metric.conversion_event
            visible_drills = filter_visible_drill_fields(
                metric.drill_fields,
                layer.graph,
                default_model=model_name,
                enforce_visibility=layer.enforce_visibility,
                accessible_models=accessible,
            )
            if visible_drills:
                metric_info["drill_fields"] = visible_drills
            if metric.non_additive_dimension:
                nad_name = (
                    metric.non_additive_dimension.get("name")
                    if isinstance(metric.non_additive_dimension, dict)
                    else getattr(metric.non_additive_dimension, "name", str(metric.non_additive_dimension))
                )
                if not layer.enforce_visibility or _visible_dimension_name(model, nad_name, True) is not None:
                    metric_info["non_additive_dimension"] = metric.non_additive_dimension
            if metric.meta:
                metric_info["meta"] = metric.meta
            metrics.append(metric_info)

        # Get segment details
        segments = []
        for seg in model.segments:
            if layer.enforce_visibility and not getattr(seg, "public", True):
                continue
            seg_sql = (
                None
                if (
                    seg.sql
                    and _expression_references_hidden(
                        seg.sql,
                        layer.graph,
                        default_model=model_name,
                        enforce_visibility=layer.enforce_visibility,
                        accessible_models=accessible,
                    )
                )
                else seg.sql
            )
            seg_info: dict[str, Any] = {
                "name": seg.name,
                "sql": seg_sql,
            }
            if seg.description:
                seg_info["description"] = seg.description
            if not seg.public:
                seg_info["public"] = False
            segments.append(seg_info)

        # Get relationship details
        rels = []
        for rel in model.relationships:
            if not relationship_is_visible(rel, layer.graph, accessible_models=accessible):
                continue
            keys = redact_relationship_keys(rel, model, layer.graph, enforce_visibility=layer.enforce_visibility)
            keys_redacted = (
                (rel.foreign_key and keys["foreign_key"] is None)
                or (rel.primary_key and keys["primary_key"] is None)
                or (rel.through_foreign_key and keys["through_foreign_key"] is None)
                or (rel.related_foreign_key and keys["related_foreign_key"] is None)
            )
            rel_info: dict[str, Any] = {
                "name": rel.name,
                "type": rel.type,
            }
            if keys["foreign_key"]:
                rel_info["foreign_key"] = keys["foreign_key"]
            if keys["primary_key"]:
                rel_info["primary_key"] = keys["primary_key"]
            if keys["through"]:
                rel_info["through"] = keys["through"]
            if keys["through_foreign_key"]:
                rel_info["through_foreign_key"] = keys["through_foreign_key"]
            if keys["related_foreign_key"]:
                rel_info["related_foreign_key"] = keys["related_foreign_key"]
            if not keys_redacted:
                related_model = layer.graph.models.get(rel.related_model)
                pk_visible = (
                    not layer.enforce_visibility
                    or (
                        _visible_dimension_name(model, model.primary_key, True) is not None
                        if model.primary_key
                        else True
                    )
                ) and (
                    not layer.enforce_visibility
                    or related_model is None
                    or (
                        _visible_dimension_name(related_model, related_model.primary_key, True) is not None
                        if related_model.primary_key
                        else True
                    )
                )
                if pk_visible:
                    join_condition = _format_join_condition(model_name, rel, layer.graph.models)
                    if join_condition:
                        rel_info["join_condition"] = join_condition
            rels.append(rel_info)

        detail: dict[str, Any] = {
            "name": model_name,
            "table": model.table,
            "dimensions": dims,
            "metrics": metrics,
            "relationships": rels,
        }
        if primary_key := _visible_dimension_name(model, model.primary_key, layer.enforce_visibility):
            detail["primary_key"] = primary_key
        if segments:
            detail["segments"] = segments
        if model.description:
            detail["description"] = model.description
        if model.sql:
            detail["sql"] = model.sql
        if default_time_dimension := _visible_dimension_name(
            model, model.default_time_dimension, layer.enforce_visibility
        ):
            detail["default_time_dimension"] = default_time_dimension
        if model.default_grain:
            detail["default_grain"] = model.default_grain
        if model.meta:
            detail["meta"] = model.meta
        if source_format := getattr(model, "_source_format", None):
            detail["source_format"] = source_format
        if include_source_file:
            if source_file := getattr(model, "_source_file", None):
                detail["source_file"] = source_file

        details.append(detail)

    response = {"models": details}
    check_response_size(response)
    return response


def _worker_tool(**options):
    """Register blocking tools as async while keeping direct Python calls synchronous."""

    def register(fn):
        @wraps(fn)
        async def run_in_worker(*args, **kwargs):
            # Route through run_query_in_worker so MCP tools honor ServerAdmission.tla
            # WorkerOwnership and NoLateAdmission invariants (queue deadline + cancel join).
            return await run_query_in_worker(fn, *args, **kwargs)

        mcp.tool(**options)(run_in_worker)
        return fn

    return register


@_worker_tool(structured_output=False)
def run_query(
    dimensions: list[str] = [],
    metrics: list[str] = [],
    where: str = "",
    segments: list[str] = [],
    order_by: list[str] = [],
    limit: int = 0,
    offset: int = 0,
    ungrouped: bool = False,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Run a structured query against the semantic layer.

    Reference fields as model.field_name (e.g., "orders.total_revenue"). Time
    dimensions support granularity suffixes: "orders.created_at__month" (year,
    quarter, month, week, day, hour). Referencing fields from multiple models
    triggers automatic joins via model relationships.

    Args:
        dimensions: Dimension references to group by (e.g., ["orders.status", "orders.created_at__month"])
        metrics: Metric references to aggregate (e.g., ["orders.total_revenue"])
        where: SQL WHERE clause using model.field_name (e.g., "orders.status = 'completed' AND orders.amount > 100")
        segments: Named reusable filters defined on models (e.g., ["orders.completed_orders"])
        order_by: Fields to sort by with optional direction (e.g., ["orders.total_revenue desc"])
        limit: Maximum rows to return
        offset: Rows to skip (for pagination, use with limit)
        ungrouped: If True, return raw rows without GROUP BY aggregation
        dry_run: If True, return only the generated SQL without executing

    Returns:
        sql: Generated SQL query.
        rows: Result rows as list of dicts (omitted when dry_run=True).
        row_count: Number of rows returned (omitted when dry_run=True).
    """
    layer = get_layer()

    # Validate filter to prevent SQL injection
    if where:
        _validate_filter(where, dialect=layer.dialect, layer=layer)
        where = _freeze_current_timestamp(where, dialect=layer.dialect, native=native_server_module(layer))

    # Compile SQL. Pass the server-level static user attributes so model access
    # gates and row filters are enforced (None -> secured models are denied).
    compile_started = perf_counter()
    sql = layer.compile(
        dimensions=dimensions or [],
        metrics=metrics or [],
        filters=[where] if where else None,
        segments=segments,
        order_by=order_by,
        limit=limit or None,
        offset=offset or None,
        ungrouped=ungrouped,
        user_attributes=get_user_attributes(),
    )

    compile_ms = round((perf_counter() - compile_started) * 1000, 2)

    if dry_run:
        return {"sql": sql, "timing": {"compile_ms": compile_ms}}

    def recompile_raw():
        return layer.compile(
            dimensions=dimensions or [],
            metrics=metrics or [],
            filters=[where] if where else None,
            segments=segments,
            order_by=order_by,
            limit=limit or None,
            offset=offset or None,
            ungrouped=ungrouped,
            use_preaggregations=False,
            user_attributes=get_user_attributes(),
        )

    execution_started = perf_counter()
    executed_sql = sql

    def _run_bounded(candidate_sql: str):
        nonlocal executed_sql
        executed_sql = candidate_sql
        return execute_bounded(layer, candidate_sql)

    result = layer._execute_with_preagg_fallback(
        sql,
        recompile_raw,
        use_preaggs=layer.use_preaggregations,
        strict=layer.preagg_strict,
        used_preagg=layer._uses_preagg(sql),
        execute=_run_bounded,
    )

    # Convert to list of dicts with JSON-compatible values
    row_dicts = result
    execution_ms = round((perf_counter() - execution_started) * 1000, 2)

    response = {
        "sql": executed_sql,
        "rows": row_dicts,
        "row_count": len(row_dicts),
        "timing": {
            "compile_ms": compile_ms,
            "execution_ms": execution_ms,
            "total_ms": round(compile_ms + execution_ms, 2),
        },
    }
    check_response_size(response)
    return response


@_worker_tool(structured_output=False, meta={"ui": {"resourceUri": "ui://sqlctx/chart"}})
def create_chart(
    dimensions: list[str] = [],
    metrics: list[str] = [],
    where: str = "",
    segments: list[str] = [],
    order_by: list[str] = [],
    limit: int = 0,
    offset: int = 0,
    chart_type: Literal["auto", "bar", "line", "area", "scatter", "point"] = "auto",
    title: str = "",
    width: int = 600,
    height: int = 400,
) -> dict[str, Any]:
    """Generate a chart from a semantic layer query, producing a Vega-Lite spec and PNG.

    Query parameters work the same as run_query (model.field_name references,
    time granularity suffixes, automatic joins, segments).

    When chart_type is "auto", the chart type is inferred: time dimensions produce
    line/area charts, categorical dimensions produce bar charts, two numeric
    dimensions produce scatter plots.

    Args:
        dimensions: List of dimension references (e.g., ["orders.created_at__month"])
        metrics: List of metric references (e.g., ["orders.total_revenue"])
        where: Optional WHERE clause filter using model.field_name syntax
        segments: Optional list of segment references to apply
        order_by: List of fields to order by with optional "asc" or "desc"
        limit: Optional row limit
        offset: Optional number of rows to skip
        chart_type: "auto", "bar", "line", "area", "scatter", or "point"
        title: Chart title (auto-generated from field names if not provided)
        width: Chart width in pixels (default: 600)
        height: Chart height in pixels (default: 400)

    Returns:
        sql: Generated SQL query
        vega_spec: Vega-Lite JSON specification (renderable client-side)
        png_base64: Base64-encoded PNG image
        row_count: Number of data points
    """
    if not 1 <= width <= 2000 or not 1 <= height <= 2000:
        raise ValueError("Chart width and height must be between 1 and 2000 pixels")

    from sqlctx.charts import chart_to_base64_png, chart_to_vega
    from sqlctx.charts import create_chart as make_chart

    layer = get_layer()

    # Validate filter to prevent SQL injection
    if where:
        _validate_filter(where, dialect=layer.dialect, layer=layer)
        where = _freeze_current_timestamp(where, dialect=layer.dialect, native=native_server_module(layer))

    # Compile and execute query through _execute_with_preagg_fallback (QueryRouting.tla Strict)
    user_attributes = get_user_attributes()
    sql = layer.compile(
        dimensions=dimensions or [],
        metrics=metrics or [],
        filters=[where] if where else None,
        segments=segments,
        order_by=order_by,
        limit=limit or None,
        offset=offset or None,
        user_attributes=user_attributes,
    )

    def recompile_raw():
        return layer.compile(
            dimensions=dimensions or [],
            metrics=metrics or [],
            filters=[where] if where else None,
            segments=segments,
            order_by=order_by,
            limit=limit or None,
            offset=offset or None,
            use_preaggregations=False,
            user_attributes=user_attributes,
        )

    executed_sql = sql

    def _run_bounded(candidate_sql: str):
        nonlocal executed_sql
        executed_sql = candidate_sql
        return execute_bounded(layer, candidate_sql)

    row_dicts = layer._execute_with_preagg_fallback(
        sql,
        recompile_raw,
        use_preaggs=layer.use_preaggregations,
        strict=layer.preagg_strict,
        used_preagg=layer._uses_preagg(sql),
        execute=_run_bounded,
    )

    if not row_dicts:
        raise ValueError(
            "Query returned no data. Check your filter conditions and ensure "
            "the referenced dimensions/metrics contain data. Use validate_query "
            "to verify field references, or run_query to inspect results first."
        )

    # Auto-generate title if not provided
    if not title:
        title = _generate_chart_title(dimensions or [], metrics or [])

    def _render_chart():
        chart = make_chart(
            data=row_dicts,
            chart_type=chart_type,
            title=title,
            width=width,
            height=height,
        )
        return chart_to_vega(chart), chart_to_base64_png(chart)

    # Export to both formats inside the server's concurrency slot + deadline guard
    vega_spec, png_base64 = run_bounded_task(_render_chart)

    result = {
        "sql": executed_sql,
        "vega_spec": vega_spec,
        "png_base64": png_base64,
        "row_count": len(row_dicts),
    }

    check_response_size(result)

    # When apps mode is enabled, include an interactive UI widget
    if _apps_enabled:
        from sqlctx.apps import create_chart_resource

        response = [result, create_chart_resource(vega_spec)]
        check_response_size(response)
        return response

    return result


def _generate_chart_title(dimensions: list[str], metrics: list[str]) -> str:
    """Generate a descriptive title from query parameters."""
    if not metrics:
        return "Data Visualization"

    # Format metric names
    metric_names = [_format_field_name(m) for m in metrics]

    if len(metric_names) == 1:
        title = metric_names[0]
    elif len(metric_names) == 2:
        title = f"{metric_names[0]} & {metric_names[1]}"
    else:
        title = f"{metric_names[0]} & {len(metric_names) - 1} more"

    # Add dimension context if present
    if dimensions:
        dim_name = _format_field_name(dimensions[0])
        title = f"{title} by {dim_name}"

    return title


def _format_field_name(field: str) -> str:
    """Format field name for display (remove model prefix, format as title)."""
    # Remove model prefix
    if "." in field:
        _, field = field.rsplit(".", 1)

    # Handle granularity suffix
    if "__" in field:
        base, granularity = field.rsplit("__", 1)
        field = f"{base} ({granularity})"

    # Convert to title case
    return field.replace("_", " ").title()


@_worker_tool(structured_output=False)
def run_sql(query: str) -> dict[str, Any]:
    """Execute a SQL query rewritten through the semantic layer.

    Write SQL referencing model fields (e.g., SELECT revenue, status FROM orders)
    and sqlctx rewrites it using semantic layer definitions with proper
    aggregations and joins. Supports SELECT, WHERE, ORDER BY, LIMIT, CTEs,
    subqueries, time granularity suffixes, and "FROM metrics" for cross-model queries.
    Joins are automatic; explicit JOIN syntax is not supported.

    Args:
        query: SQL query referencing semantic layer models/fields.
            Examples:
            - "SELECT revenue, status FROM orders"
            - "SELECT orders.revenue, customers.region FROM metrics"
            - "SELECT order_date__month, revenue FROM orders ORDER BY order_date__month"

    Returns:
        sql: The rewritten SQL that was executed
        original_sql: The original SQL you provided
        rows: Result rows as list of dicts
        row_count: Number of rows returned
    """
    from sqlctx.core.transport_security import controls_are_active, rewrite_transport_sql

    layer = get_layer()
    user_attributes = get_user_attributes()
    if controls_are_active(layer):
        normalized_query = query.strip()
        if not normalized_query:
            raise ValueError("Query cannot be empty")
    else:
        normalized_query = normalize_sql_query(
            query,
            layer.dialect,
            native=native_server_module(layer),
            raw=False,
        )
    rewritten_sql = rewrite_transport_sql(
        layer,
        normalized_query,
        user_attributes=user_attributes,
        transport="MCP run_sql",
    )

    executed_sql = rewritten_sql

    def _run_bounded(candidate_sql: str):
        nonlocal executed_sql
        executed_sql = candidate_sql
        return execute_bounded(layer, candidate_sql)

    row_dicts = layer._execute_with_preagg_fallback(
        rewritten_sql,
        lambda: rewrite_transport_sql(
            layer,
            normalized_query,
            user_attributes=user_attributes,
            transport="MCP run_sql",
            use_preaggregations=False,
        ),
        use_preaggs=layer.use_preaggregations,
        strict=layer.preagg_strict,
        used_preagg=layer._uses_preagg(rewritten_sql, source_sql=normalized_query),
        execute=_run_bounded,
    )

    response = {
        "sql": executed_sql,
        "original_sql": query,
        "rows": row_dicts,
        "row_count": len(row_dicts),
    }
    check_response_size(response)
    return response


@mcp.tool(structured_output=False)
def validate_query(
    dimensions: list[str] = [],
    metrics: list[str] = [],
) -> dict[str, Any]:
    """Validate dimension and metric references before running a query.

    Checks that all referenced models, dimensions, and metrics exist, and that
    join paths exist between all referenced models. Use this to catch errors before
    executing a query.

    Args:
        dimensions: List of dimension references to validate (e.g., ["orders.status", "customers.region"])
        metrics: List of metric references to validate (e.g., ["orders.total_revenue"])

    Returns:
        Dictionary with:
        - valid: True if all references are valid, False otherwise
        - errors: List of validation error messages (empty if valid)
    """
    from sqlctx.core.introspection import accessible_model_names, canonical_model_name, metric_is_accessible
    from sqlctx.core.semantic_layer import SecurityError
    from sqlctx.validation import validate_query as _validate_query

    layer = get_layer()
    accessible = accessible_model_names(layer.graph, get_user_attributes())

    for ref in [*(dimensions or []), *(metrics or [])]:
        if "." in ref:
            model_name = canonical_model_name(layer.graph, ref.split(".", 1)[0])
            if model_name in layer.graph.models and model_name not in accessible:
                raise SecurityError(f"Access denied to model '{model_name}'")
    for metric_ref in metrics or []:
        try:
            owner_model, metric = layer.graph.resolve_metric_reference(metric_ref)
        except KeyError:
            continue
        if owner_model is None:
            owner_model = _recover_model_metric_owner(metric, layer)
        if not metric_is_accessible(metric, layer.graph, accessible, owner_model=owner_model):
            raise SecurityError(f"Access denied to metric '{metric_ref}'")

    if layer.enforce_visibility:
        from sqlctx.core.security import enforce_field_visibility

        enforce_field_visibility(layer.graph, metrics, dimensions)

    errors = _validate_query(
        metrics=metrics or [],
        dimensions=dimensions or [],
        graph=layer.graph,
    )

    cohort_metrics = []
    for metric_ref in metrics or []:
        try:
            _, metric = layer.graph.resolve_metric_reference(metric_ref)
        except KeyError:
            continue
        if metric.type == "cohort":
            cohort_metrics.append(metric_ref)
    if len(cohort_metrics) > 1:
        errors.append(
            "Only one cohort metric can be queried at a time; split these into separate queries: "
            + ", ".join(cohort_metrics)
        )

    response = {
        "valid": len(errors) == 0,
        "errors": errors,
    }
    check_response_size(response)
    return response


@mcp.tool(structured_output=False)
def get_semantic_graph() -> dict[str, Any]:
    """Discover the semantic layer: all models, relationships, and available fields.

    Start here to understand what data is available. Returns every model with its
    dimension/metric/segment names, inter-model relationships, graph-level metrics,
    and which model pairs can be joined. Use get_models for full field definitions.

    Returns:
        models: List of model summaries (name, table, dimensions, metrics, segments, relationships).
        graph_metrics: Graph-level metrics not attached to a single model (if any).
        joinable_pairs: Model pairs that can be joined, with hop count.
    """
    from sqlctx.core.introspection import (
        _expression_references_hidden,
        accessible_model_names,
        metric_is_accessible,
        metric_ref_is_visible,
        relationship_is_visible,
    )

    layer = get_layer()
    graph = layer.graph
    accessible = accessible_model_names(graph, get_user_attributes())

    # Model summaries
    models = []
    for model_name, model in graph.models.items():
        if model_name not in accessible:
            continue
        visible_rels = [
            {"name": r.name, "type": r.type}
            for r in model.relationships
            if relationship_is_visible(r, graph, accessible_models=accessible)
        ]
        model_info: dict[str, Any] = {
            "name": model_name,
            "table": model.table,
            "dimensions": [d.name for d in model.dimensions if not layer.enforce_visibility or d.public],
            "metrics": [m.name for m in model.metrics if not layer.enforce_visibility or m.public],
            "relationships": visible_rels,
        }
        if primary_key := _visible_dimension_name(model, model.primary_key, layer.enforce_visibility):
            model_info["primary_key"] = primary_key
        if model.description:
            model_info["description"] = model.description
        visible_segments = [s.name for s in model.segments if not layer.enforce_visibility or s.public]
        if visible_segments:
            model_info["segments"] = visible_segments
        if default_time_dimension := _visible_dimension_name(
            model, model.default_time_dimension, layer.enforce_visibility
        ):
            model_info["default_time_dimension"] = default_time_dimension
        models.append(model_info)

    # Graph-level metrics
    graph_metrics = []
    model_metric_ids = {id(metric) for model in graph.models.values() for metric in model.metrics}
    for metric_name, metric in graph.metrics.items():
        if id(metric) in model_metric_ids:
            continue
        if layer.enforce_visibility and not getattr(metric, "public", True):
            continue
        if not metric_is_accessible(metric, graph, accessible):
            continue
        metric_info: dict[str, Any] = {
            "name": metric_name,
        }
        if metric.type:
            metric_info["type"] = metric.type
        if metric.description:
            metric_info["description"] = metric.description
        if metric.sql and not _expression_references_hidden(
            metric.sql,
            graph,
            enforce_visibility=layer.enforce_visibility,
            accessible_models=accessible,
        ):
            metric_info["sql"] = metric.sql
        if metric.base_metric and metric_ref_is_visible(
            graph,
            metric.base_metric,
            enforce_visibility=layer.enforce_visibility,
            accessible_models=accessible,
        ):
            metric_info["base_metric"] = metric.base_metric
        if metric.comparison_type:
            metric_info["comparison_type"] = metric.comparison_type
        if metric.numerator and metric_ref_is_visible(
            graph,
            metric.numerator,
            enforce_visibility=layer.enforce_visibility,
            accessible_models=accessible,
        ):
            metric_info["numerator"] = metric.numerator
        if metric.denominator and metric_ref_is_visible(
            graph,
            metric.denominator,
            enforce_visibility=layer.enforce_visibility,
            accessible_models=accessible,
        ):
            metric_info["denominator"] = metric.denominator
        graph_metrics.append(metric_info)

    # Discover joinable model pairs
    model_names = [name for name in graph.models.keys() if name in accessible]
    joinable_pairs = []
    for i, model_a in enumerate(model_names):
        for model_b in model_names[i + 1 :]:
            try:
                path = graph.find_relationship_path(model_a, model_b)
                if any(
                    edge.from_model not in accessible or edge.to_model not in accessible
                    for edge in path
                    if hasattr(edge, "from_model") and hasattr(edge, "to_model")
                ):
                    continue
                joinable_pairs.append(
                    {
                        "from": model_a,
                        "to": model_b,
                        "hops": len(path),
                    }
                )
            except (ValueError, KeyError):
                pass

    result: dict[str, Any] = {
        "models": models,
        "joinable_pairs": joinable_pairs,
    }
    if graph_metrics:
        result["graph_metrics"] = graph_metrics

    check_response_size(result)
    return result


# --- MCP Resources ---


@mcp.resource(
    "ui://sqlctx/chart",
    mime_type="text/html;profile=mcp-app",
    meta={
        "ui": {
            "csp": {"connectDomains": [], "resourceDomains": []},
        },
        "mcpui.dev/ui-preferred-frame-size": ["100%", "500px"],
    },
)
def chart_widget_resource() -> str:
    """Return the interactive Vega-Lite chart widget."""
    from sqlctx.apps import _get_protocol_widget_html

    return _get_protocol_widget_html()


@mcp.resource("semantic://catalog")
def catalog_resource() -> str:
    """Postgres-compatible catalog metadata for the semantic layer.

    Exposes the semantic layer schema as information_schema-compatible metadata:
    - Models as tables
    - Dimensions and metrics as columns with data types
    - Relationships as foreign key constraints

    Useful for schema discovery, IDE integration, and Postgres protocol compatibility.
    """
    from sqlctx.core.catalog import get_catalog_metadata

    layer = get_layer()
    catalog = get_catalog_metadata(
        layer.graph,
        enforce_visibility=bool(getattr(layer, "enforce_visibility", False)),
        user_attributes=get_user_attributes(),
        check_access=True,
    )
    serialized = json.dumps(catalog, indent=2)
    check_response_size(serialized.encode("utf-8"))
    return serialized
