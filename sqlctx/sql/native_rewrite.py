"""SQL transport inspection and planning with the native compiler."""

from __future__ import annotations

import json
import re
from typing import TYPE_CHECKING

from sqlctx.core.transport_security import (
    controls_are_active,
    has_declared_security,
    is_safe_constant_passthrough_sql,
    is_semantic_source,
)
from sqlctx.rust_bridge import _call_semantic_entrypoint, rewrite_semantic_input
from sqlctx.semantic_handoff import RustBackendUnavailableError, UnsupportedSemanticFeaturesError
from sqlctx.sql.planner import CandidatePlan, RewriteExplanation

if TYPE_CHECKING:
    from sqlctx.core.semantic_graph import SemanticGraph
    from sqlctx.core.semantic_layer import SemanticLayer
    from sqlctx.sql.query_rewriter import QueryRewriter

MEASURE_TABLE_FUNCTIONS = ("yardstick", "yardstick_scoped", "sqlctx_query", "sqlctx_query_scoped")
MEASURE_TABLE_FUNCTION_HINT = re.compile(r"\b(?:" + "|".join(MEASURE_TABLE_FUNCTIONS) + r")\b", re.IGNORECASE)


class YardstickWarning(UserWarning):
    """A Yardstick context modifier drops a potentially unintended filter."""


class YardstickBindingError(ValueError):
    """A Yardstick measure reference cannot be bound in the query scope."""


def yardstick_warnings_may_apply(graph: SemanticGraph, sql: str) -> bool:
    """Conservatively keep warning-producing compilations out of SQL caches."""
    return bool(
        re.search(r"\b(?:SEMANTIC|AGGREGATE|AT)\b|\{", sql, re.IGNORECASE) or MEASURE_TABLE_FUNCTION_HINT.search(sql)
    ) or any(isinstance(model.metadata, dict) and "yardstick" in model.metadata for model in graph.models.values())


_AGGREGATE_CALL_HINT = re.compile(r"\bAGGREGATE\W*\(", re.IGNORECASE)
_PYTHON_ONLY_CLAUSE_HINT = re.compile(
    r"\b(?:OVER|FILTER|DISTINCT|ORDER\s+BY|EXPORT_STATE|PIVOT|LATERAL)\b", re.IGNORECASE
)
_INLINE_MEASURE_HINT = re.compile(r"\bAS\s+MEASURE\b", re.IGNORECASE)


def python_only_yardstick_capabilities(layer: SemanticLayer, sql: str) -> list[str]:
    """List the Yardstick forms in a query that need the Python engine.

    The text checks keep SQLGlot unloaded for queries that Rust can compile.
    """
    if layer.dialect != "duckdb":
        return []
    columns = {
        dimension.name.lower()
        for model in layer.graph.models.values()
        if "yardstick" in (model.metadata or {})
        for dimension in model.dimensions
    }
    if not (
        _INLINE_MEASURE_HINT.search(sql)
        or (_AGGREGATE_CALL_HINT.search(sql) and _PYTHON_ONLY_CLAUSE_HINT.search(sql))
        or (columns and re.search(r"\bLATERAL\b", sql, re.IGNORECASE))
        or any(name.lower() in columns for name in re.findall(r"(\w+)\"?\s*\.", sql))
    ):
        return []
    rewriter = _python_rewriter(layer)
    return rewriter._python_only_yardstick_capabilities(sql) if rewriter.would_use_yardstick_rewrite(sql) else []


def reads_measure_through_relation(layer: SemanticLayer, sql: str) -> bool:
    """Return whether Python can follow a measure through a relation that Rust cannot."""
    return layer.dialect == "duckdb" and _python_rewriter(layer)._reads_measure_through_relation(sql)


def _python_rewriter(layer: SemanticLayer) -> QueryRewriter:
    from sqlctx.sql.query_rewriter import QueryRewriter

    return QueryRewriter(
        layer.graph, dialect=layer.dialect, use_rust_rewriter=False, model_columns=layer._get_model_columns
    )


def _inspect(layer: SemanticLayer | QueryRewriter, sql: str) -> dict:
    payload = _call_semantic_entrypoint(layer._rust_module, "inspect_transport_sql", sql, layer.dialect)
    try:
        return json.loads(payload)
    except json.JSONDecodeError as exc:
        # A malformed response is a compiler error, not a SQL parse failure
        # eligible for non-strict passthrough.
        raise TypeError("Rust transport inspection returned invalid JSON") from exc


def uses_native_preagg(layer: SemanticLayer, sql: str, source_sql: str) -> bool:
    """Count only physical rollup reads introduced by this rewrite, excluding CTE aliases."""
    try:
        tables = {name.lower() for name, _, _ in _inspect(layer, sql)["tables"]}
        source = _inspect(layer, source_sql)
    except ValueError:
        return False
    original = {name.lower() for name, _, _ in source["tables"]}
    routed = (tables - original) & layer._rollup_tables()
    if not routed:
        return False
    if not layer.preagg_strict or tables == routed:
        return True
    return layer._has_rollup_suffix(sql) and source["root_select"] and source["selects"] == 1


def _passthrough(layer: SemanticLayer | QueryRewriter, sql: str, reason: str) -> RewriteExplanation:
    layer.last_engine_selection = {"engine": "passthrough", "reason": reason}
    return RewriteExplanation(
        input_sql=sql,
        rewritten_sql=sql,
        chosen_plan="passthrough_plain_sql",
        source_kind="plain_sql",
        candidate_plans=[
            CandidatePlan(name="passthrough_plain_sql", valid=True, reason=reason),
            CandidatePlan(name="direct_semantic", valid=False, reason="query does not reference a semantic model"),
        ],
    )


def _ossie_query(layer: SemanticLayer | QueryRewriter, statement: dict) -> bool:
    """Route model and view references to the native Ossie name resolver."""
    if statement["measure_definition"]:
        # A TO MEASURE definition can introduce its own relation.
        return True
    graph = layer.graph
    models = [model for model in graph.models.values() if (model.metadata or {}).get("ossie_scope_name")]
    views = graph.metadata.get("ossie_views", {})
    if not models and not views:
        return False
    if statement["ossie"] or statement["describe"]:
        return True
    bindings = graph.metadata.get("ossie_view_bindings")
    if views and bindings is None:
        # A preloaded registry may have no session catalog. Ask the same parser
        # that handles DDL to retain quoted dots and escaped quotes in names.
        names = _call_semantic_entrypoint(layer._rust_module, "ossie_view_names", ", ".join(views), layer.dialect)
        bindings = [{"parts": parts} for parts in names]
    view_names = {tuple(part.lower() for part in binding["parts"]) for binding in bindings or ()}
    for name, schema, catalog in statement["tables"]:
        if (schema or "").lower() == "information_schema" and name.lower() in {"tables", "columns"}:
            return True
        if tuple(part.lower() for part in (catalog, schema, name) if part) in view_names:
            return True
        if not catalog and any(
            model.metadata.get("ossie_source_name", model.name).strip('"').replace('""', '"').lower() == name.lower()
            and (
                not schema or model.metadata["ossie_scope_name"].strip('"').replace('""', '"').lower() == schema.lower()
            )
            for model in models
        ):
            return True
    return False


def _yardstick_reference(models: dict, statement: dict) -> bool:
    if statement["yardstick"]:
        return True
    for name, _, _ in statement["tables"]:
        model = models.get(name.lower())
        if model is not None and "yardstick" in (model.metadata or {}):
            if any(metric.name.lower() in statement["columns"] for metric in model.metrics):
                return True
    return False


def uses_yardstick(layer: QueryRewriter, sql: str) -> bool:
    return _yardstick_reference(
        {name.lower(): model for name, model in layer.graph.models.items()}, _inspect(layer, sql)
    )


def explain_native_sql(
    layer: SemanticLayer | QueryRewriter,
    query: str,
    *,
    strict: bool = True,
    user_attributes: dict | None = None,
    transport: str = "SemanticLayer.explain_sql()",
    use_preaggregations: bool | None = None,
) -> RewriteExplanation:
    """Validate transport framing, then leave semantic binding and generation to Rust."""
    from sqlctx.core.semantic_layer import SecurityError

    graph = layer.graph
    secured = controls_are_active(layer)
    try:
        statement = _inspect(layer, query)
    except (RustBackendUnavailableError, UnsupportedSemanticFeaturesError):
        raise
    except ValueError as exc:
        if secured:
            raise SecurityError(
                f"{transport} requires a single supported SELECT query while security controls are active."
            ) from exc
        if not strict:
            return _passthrough(layer, query, "No semantic compilation")
        raise ValueError(f"Failed to parse SQL: {exc}") from exc

    ossie = _ossie_query(layer, statement)
    models = {name.lower(): model for name, model in graph.models.items()}
    yardstick = _yardstick_reference(models, statement)
    semantic = False
    unknown = set()
    for name, schema, catalog in statement["tables"]:
        model = models.get(name.lower())
        if secured and not is_semantic_source(name, schema, catalog, models=models, transport=transport):
            unknown.add(".".join(part for part in (catalog, schema, name) if part))
        elif name.lower() == "metrics":
            semantic = True
        elif model is None:
            unknown.add(".".join(part for part in (catalog, schema, name) if part))
        elif not (model.metadata or {}).get("ossie_scope_name"):
            semantic = True

    if secured:
        # Direct rewriters report unsupported semantic syntax as ValueError.
        # Layer and server transports enforce the same restrictions as SecurityError.
        if transport == "QueryRewriter" and (yardstick or ossie):
            syntax = "Yardstick" if yardstick else "Ossie"
            raise ValueError(f"{syntax} SQL is not supported while semantic security controls are active")
        if statement["expression_subquery"]:
            raise SecurityError(
                f"{transport} refused a predicate subquery, projection subquery, or other expression subquery "
                "while security controls are active."
            )
        if statement["non_read"] or statement["describe"]:
            raise SecurityError(f"{transport} refused a non-read query while security controls are active.")
        if yardstick:
            raise SecurityError(f"{transport} refused Yardstick semantic SQL while security controls are active.")
        if ossie:
            raise SecurityError("Ossie relational queries are unavailable while semantic security controls are active")
        if unknown or statement["unknown_source"]:
            sources = ", ".join(sorted(unknown)) or "<unknown source>"
            raise SecurityError(
                f"{transport} refused non-semantic source(s) {sources} while security controls are active."
            )
    if statement["describe"] and not ossie:
        if strict:
            raise ValueError("Only SELECT queries are supported")
        return _passthrough(layer, query, "No semantic compilation")
    if not (semantic or yardstick or ossie):
        if secured and (statement["tables"] or not is_safe_constant_passthrough_sql(query, layer.dialect)):
            raise SecurityError(f"{transport} refused SQL that could not be proven to use the semantic layer.")
        return _passthrough(layer, query, "No semantic model reference")

    requested = layer.use_preaggregations if use_preaggregations is None else use_preaggregations
    layer.last_engine_selection = {"engine": "rust", "reason": "Rust engine selected"}
    try:
        rewritten = rewrite_semantic_input(
            graph,
            query,
            rust_module=layer._rust_module,
            model_columns=layer._get_model_columns if yardstick else None,
            input_dialect="duckdb" if layer.dialect == "postgres" else layer.dialect,
            sql_dialect=layer.dialect if layer.dialect != "duckdb" else None,
            output_dialect=layer.dialect if layer.dialect != "duckdb" else None,
            user_attributes=user_attributes,
            enforce_visibility=layer.enforce_visibility,
            use_preaggregations=requested and not has_declared_security(layer),
            allow_non_additive_unsafe=layer.allow_non_additive_unsafe,
        )
    except (RustBackendUnavailableError, UnsupportedSemanticFeaturesError):
        raise
    except ValueError:
        if yardstick and not strict and not secured:
            return _passthrough(layer, query, "Invalid Yardstick query")
        raise
    layer.last_engine_selection = {"engine": "rust", "reason": None}
    plan = "yardstick_semantic_sql" if yardstick else "rust_semantic_rewriter"
    return RewriteExplanation(
        input_sql=query,
        rewritten_sql=rewritten,
        chosen_plan=plan,
        source_kind="yardstick" if yardstick else "rust",
        candidate_plans=[CandidatePlan(name=plan, valid=True, reason="Rust engine selected")],
    )
