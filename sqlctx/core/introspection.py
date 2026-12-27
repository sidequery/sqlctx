"""Structured semantic graph metadata for UI/FFI consumers."""

from __future__ import annotations

import re
from dataclasses import asdict, is_dataclass
from typing import Any

from sqlctx.core.metric import Metric
from sqlctx.core.model import Model
from sqlctx.core.relationship import Relationship
from sqlctx.core.semantic_graph import SemanticGraph


def model_is_accessible(model: Any, user_attributes: dict[str, Any] | None) -> bool:
    """Return whether a caller with ``user_attributes`` passes ``model.security.access``.

    Models without a ``SecurityPolicy`` are always accessible. Models whose
    ``security.access`` is a literal ``bool`` return that boolean directly (so
    ``row_filters``-only models with default ``access=True`` stay discoverable).
    Jinja ``access`` expressions require ``user_attributes`` and fail closed on
    missing/undefined attributes or template errors.
    """
    security = getattr(model, "security", None)
    if security is None:
        return True
    access = security.access
    if isinstance(access, bool):
        return access
    if user_attributes is None:
        return False
    from sqlctx.core.security import evaluate_access
    from sqlctx.core.semantic_layer import SecurityError

    try:
        return bool(evaluate_access(access, user_attributes))
    except SecurityError:
        return False


def accessible_model_names(graph: SemanticGraph, user_attributes: dict[str, Any] | None) -> set[str]:
    """Return the set of model names that pass ``SecurityPolicy.access``."""
    return {name for name, model in graph.models.items() if model_is_accessible(model, user_attributes)}


def visible_dimension_name(model: Any, name: str | None, enforce_visibility: bool) -> str | None:
    """Return ``name`` unless visibility enforcement hides that dimension on ``model``."""
    if not name or not enforce_visibility:
        return name
    dimension = model.get_dimension(name) if hasattr(model, "get_dimension") else None
    if dimension is not None and not getattr(dimension, "public", True):
        return None
    lowered = name.lower()
    for dim in getattr(model, "dimensions", ()):
        if dim.name.lower() == lowered and not getattr(dim, "public", True):
            return None
    return name


def _key_is_visible(model: Any | None, key: Any, enforce_visibility: bool) -> bool:
    if not key or not enforce_visibility or model is None:
        return True
    columns = key if isinstance(key, list) else [key]
    return all(visible_dimension_name(model, str(col), True) is not None for col in columns)


def visible_key_value(model: Any | None, key: Any, enforce_visibility: bool) -> Any:
    """Return ``key`` (str or list[str]) or ``None`` if any column is hidden."""
    if not key or not enforce_visibility or model is None:
        return key
    return key if _key_is_visible(model, key, True) else None


def resolve_metric_ref(
    graph: SemanticGraph,
    ref: str,
    *,
    default_model: str | None = None,
) -> tuple[str | None, Any] | None:
    """Resolve a metric reference against ``default_model`` then the graph."""
    if "." in ref:
        try:
            return graph.resolve_metric_reference(ref)
        except KeyError:
            return None
    if default_model:
        model = graph.models.get(default_model)
        metric = model.get_metric(ref) if model is not None else None
        if metric is not None:
            return default_model, metric
    try:
        return graph.resolve_metric_reference(ref)
    except KeyError:
        return None


def canonical_model_name(graph: SemanticGraph, name: str) -> str:
    """Resolve a query role for permission checks without changing its SQL identity."""
    try:
        return graph.get_model(name).name
    except KeyError:
        return name


def _reference_text(expression: str) -> str:
    """Ignore literals and comments while retaining quoted column references."""
    from sqlctx.runtime import native_authoring

    if native_authoring():
        from sqlctx_rs import metric_column_references

        return " ".join(f"{model}.{field}" if model else field for model, field in metric_column_references(expression))

    from sqlctx.sql.fragment import mask_sql_literals_comments_and_quoted_identifiers

    return mask_sql_literals_comments_and_quoted_identifiers(expression, kinds={"string", "comment"})


def metric_is_accessible(
    metric: Metric,
    graph: SemanticGraph,
    accessible_models: set[str],
    *,
    owner_model: str | None = None,
) -> bool:
    """Return whether ``metric`` touches only models in ``accessible_models``."""
    if owner_model is not None and canonical_model_name(graph, owner_model) not in accessible_models:
        return False

    inaccessible = set(graph.models.keys()) - accessible_models
    if not inaccessible:
        return True

    for ref_attr in ("base_metric", "numerator", "denominator"):
        ref = getattr(metric, ref_attr, None)
        if not isinstance(ref, str) or not ref:
            continue
        if "." in ref and ref.split(".", 1)[0] in inaccessible:
            return False
        resolved = resolve_metric_ref(graph, ref, default_model=owner_model)
        if (
            resolved is not None
            and resolved[0] is not None
            and canonical_model_name(graph, resolved[0]) in inaccessible
        ):
            return False

    for dep in metric.get_dependencies(graph, owner_model):
        if "." in dep and dep.split(".", 1)[0] in inaccessible:
            return False
        resolved = resolve_metric_ref(graph, dep, default_model=owner_model)
        if (
            resolved is not None
            and resolved[0] is not None
            and canonical_model_name(graph, resolved[0]) in inaccessible
        ):
            return False

    for attr in ("entity", "base_event", "conversion_event", "sql"):
        text = getattr(metric, attr, None)
        if isinstance(text, str) and text:
            text = _reference_text(text)
            for hidden_model in inaccessible:
                if re.search(rf"\b{re.escape(hidden_model)}\s*\.", text, re.IGNORECASE):
                    return False

    return True


def _expression_references_hidden(
    expr: str,
    graph: SemanticGraph,
    *,
    default_model: str | None = None,
    enforce_visibility: bool = False,
    accessible_models: set[str] | None = None,
) -> bool:
    if not expr:
        return False
    expr = _reference_text(expr)
    if accessible_models is not None:
        inaccessible = set(graph.models.keys()) - accessible_models
        for hidden_model in inaccessible:
            if re.search(rf"\b{re.escape(hidden_model)}\s*\.", expr, re.IGNORECASE):
                return True
    if not enforce_visibility:
        return False
    for m_name, m in graph.models.items():
        private_names = [f.name for f in (*m.dimensions, *m.metrics, *m.segments) if not getattr(f, "public", True)]
        for field_name in private_names:
            if re.search(rf"\b{re.escape(m_name)}\s*\.\s*{re.escape(field_name)}(?:__\w+)?\b", expr, re.IGNORECASE):
                return True
            if default_model == m_name and re.search(rf"\b{re.escape(field_name)}(?:__\w+)?\b", expr, re.IGNORECASE):
                return True
    for g_name, g_metric in graph.metrics.items():
        if not getattr(g_metric, "public", True):
            if re.search(rf"\b{re.escape(g_name)}\b", expr, re.IGNORECASE):
                return True
    return False


def filter_visible_filters(
    filters: list[str] | None,
    graph: SemanticGraph,
    *,
    default_model: str | None = None,
    enforce_visibility: bool = False,
    accessible_models: set[str] | None = None,
) -> list[str]:
    """Filter out metric filter strings that reference private fields or inaccessible models."""
    if not filters:
        return []
    if not enforce_visibility and accessible_models is None:
        return list(filters)
    return [
        expr
        for expr in filters
        if not _expression_references_hidden(
            expr,
            graph,
            default_model=default_model,
            enforce_visibility=enforce_visibility,
            accessible_models=accessible_models,
        )
    ]


def filter_visible_drill_fields(
    drill_fields: list[str] | None,
    graph: SemanticGraph,
    *,
    default_model: str | None = None,
    enforce_visibility: bool = False,
    accessible_models: set[str] | None = None,
) -> list[str]:
    """Filter out drill_fields referencing private fields or inaccessible models."""
    if not drill_fields:
        return []
    if not enforce_visibility and accessible_models is None:
        return list(drill_fields)

    visible: list[str] = []
    for ref in drill_fields:
        if "." in ref:
            m_name, f_name = ref.split(".", 1)
        else:
            m_name, f_name = default_model, ref
        if accessible_models is not None and m_name in graph.models and m_name not in accessible_models:
            continue
        if enforce_visibility:
            hidden = False
            model = graph.models.get(m_name) if m_name else None
            if model is not None:
                base_name = f_name.rsplit("__", 1)[0] if "__" in f_name else f_name
                for candidate in (f_name, base_name):
                    if visible_dimension_name(model, candidate, True) is None:
                        hidden = True
                        break
                    m_obj = model.get_metric(candidate)
                    if m_obj is not None and not getattr(m_obj, "public", True):
                        hidden = True
                        break
            if not hidden and "." not in ref:
                g_metric = graph.metrics.get(ref)
                if g_metric is not None and not getattr(g_metric, "public", True):
                    hidden = True
            if hidden:
                continue
        visible.append(ref)
    return visible


def metric_ref_is_visible(
    graph: SemanticGraph,
    ref: str | None,
    *,
    default_model: str | None = None,
    enforce_visibility: bool = False,
    accessible_models: set[str] | None = None,
) -> bool:
    if not ref:
        return True
    if accessible_models is not None and "." in ref:
        prefix = ref.split(".", 1)[0]
        if prefix in graph.models and prefix not in accessible_models:
            return False
    resolved = resolve_metric_ref(graph, ref, default_model=default_model)
    if resolved is None:
        return True
    owner_model, target = resolved
    if (
        accessible_models is not None
        and owner_model is not None
        and canonical_model_name(graph, owner_model) not in accessible_models
    ):
        return False
    if enforce_visibility and not getattr(target, "public", True):
        return False
    return True


def relationship_is_visible(
    relationship: Relationship,
    graph: SemanticGraph,
    *,
    accessible_models: set[str] | None = None,
) -> bool:
    if accessible_models is None:
        return True
    if relationship.related_model in graph.models and relationship.related_model not in accessible_models:
        return False
    if relationship.through and relationship.through in graph.models and relationship.through not in accessible_models:
        return False
    return True


def redact_relationship_keys(
    relationship: Relationship,
    model: Model | None,
    graph: SemanticGraph,
    *,
    enforce_visibility: bool,
) -> dict[str, Any]:
    """Return relationship key fields redacted when referencing private dimensions."""
    related_model = graph.models.get(relationship.related_model)
    through_model = graph.models.get(relationship.through) if relationship.through else None

    if relationship.type == "many_to_one":
        fk_owner = model
        pk_owner = related_model
    else:
        fk_owner = related_model
        pk_owner = model

    return {
        "foreign_key": visible_key_value(fk_owner, relationship.foreign_key, enforce_visibility),
        "primary_key": visible_key_value(pk_owner, relationship.primary_key, enforce_visibility),
        "through": relationship.through,
        "through_foreign_key": visible_key_value(through_model, relationship.through_foreign_key, enforce_visibility),
        "related_foreign_key": visible_key_value(through_model, relationship.related_foreign_key, enforce_visibility),
    }


def describe_graph(
    graph: SemanticGraph,
    model_names: list[str] | None = None,
    enforce_visibility: bool = False,
    *,
    user_attributes: dict[str, Any] | None = None,
    check_access: bool = False,
    include_source_file: bool = True,
) -> dict[str, Any]:
    warnings = _warnings(graph)
    requested = set(model_names or [])
    should_check_access = check_access or user_attributes is not None
    accessible = accessible_model_names(graph, user_attributes) if should_check_access else None

    if accessible is not None:
        warnings = [w for w in warnings if not w.get("model") or w.get("model") in accessible]
    if not include_source_file:
        warnings = [{k: v for k, v in w.items() if k != "source_file"} for w in warnings]

    models = [
        _describe_model(
            model,
            warnings,
            graph,
            enforce_visibility,
            accessible_models=accessible,
            include_source_file=include_source_file,
        )
        for model in graph.models.values()
        if (not requested or model.name in requested) and (accessible is None or model.name in accessible)
    ]
    metrics = [
        _describe_metric(
            metric,
            warnings,
            model_name=None,
            graph=graph,
            enforce_visibility=enforce_visibility,
            accessible_models=accessible,
            include_source_file=include_source_file,
        )
        for metric in graph.metrics.values()
        if _include_graph_metric(metric, requested)
        and not (enforce_visibility and not getattr(metric, "public", True))
        and (accessible is None or metric_is_accessible(metric, graph, accessible))
    ]

    return {
        "models": models,
        "metrics": metrics,
        "import_warnings": warnings,
    }


def _include_graph_metric(metric: Metric, requested_models: set[str]) -> bool:
    if not requested_models:
        return True
    owner_model = _metric_owner_model(metric)
    if owner_model and owner_model in requested_models:
        return True
    return owner_model is None


def _metric_owner_model(metric: Metric) -> str | None:
    base_metric = getattr(metric, "base_metric", None)
    if isinstance(base_metric, str) and "." in base_metric:
        model_name, _metric_name = base_metric.split(".", 1)
        return model_name
    return None


def _describe_model(
    model: Model,
    warnings: list[dict[str, Any]],
    graph: SemanticGraph,
    enforce_visibility: bool = False,
    *,
    accessible_models: set[str] | None = None,
    include_source_file: bool = True,
) -> dict[str, Any]:
    model_kind = _model_kind(model)
    dimensions = model.dimensions if not enforce_visibility else [d for d in model.dimensions if d.public]
    metrics = model.metrics if not enforce_visibility else [m for m in model.metrics if m.public]
    segments = model.segments if not enforce_visibility else [s for s in model.segments if getattr(s, "public", True)]
    relationships = [
        rel for rel in model.relationships if relationship_is_visible(rel, graph, accessible_models=accessible_models)
    ]
    info: dict[str, Any] = {
        "name": model.name,
        "kind": model_kind,
        "table": model.table,
        "sql": model.sql,
        "primary_key": visible_key_value(model, model.primary_key, enforce_visibility),
        "dimensions": [
            _describe_dimension(dimension, warnings, model, include_source_file=include_source_file)
            for dimension in dimensions
        ],
        "metrics": [
            _describe_metric(
                metric,
                warnings,
                model.name,
                model=model,
                graph=graph,
                enforce_visibility=enforce_visibility,
                accessible_models=accessible_models,
                include_source_file=include_source_file,
            )
            for metric in metrics
        ],
        "relationships": [
            _describe_relationship(
                relationship,
                warnings,
                graph,
                model=model,
                enforce_visibility=enforce_visibility,
                include_source_file=include_source_file,
            )
            for relationship in relationships
        ],
        "segments": [segment.name for segment in segments],
    }
    if model_kind == "calculated_table":
        info["calculated_table"] = True
    _add_common_fields(
        info,
        model,
        warnings,
        context="calculated_table",
        include_source_file=include_source_file,
    )
    if model.description:
        info["description"] = model.description
    default_time_dim = visible_dimension_name(model, model.default_time_dimension, enforce_visibility)
    if default_time_dim:
        info["default_time_dimension"] = default_time_dim
    if model.default_grain:
        info["default_grain"] = model.default_grain
    if model.meta:
        info["meta"] = model.meta
    return _drop_none(info)


def _model_kind(model: Model) -> str:
    tmdl_node_type = str(getattr(model, "_tmdl_node_type", "")).lower()
    if tmdl_node_type == "calculatedtable":
        return "calculated_table"
    if getattr(model, "expression_language", None) == "dax" or _dax_expression_text(model):
        return "calculated_table"
    if model.sql and not model.table:
        return "derived_table"
    return "table"


def _describe_dimension(
    dimension: Any,
    warnings: list[dict[str, Any]],
    model: Model,
    *,
    include_source_file: bool = True,
) -> dict[str, Any]:
    info: dict[str, Any] = {
        "name": dimension.name,
        "type": dimension.type,
        "sql": dimension.sql,
        "expression_language": getattr(dimension, "expression_language", None),
        "granularity": dimension.granularity,
        "supported_granularities": dimension.supported_granularities,
        "public": dimension.public,
    }
    _add_common_fields(
        info,
        dimension,
        warnings,
        context="column",
        model_name=model.name,
        inherited_from=model,
        include_source_file=include_source_file,
    )
    if dimension.description:
        info["description"] = dimension.description
    if dimension.label:
        info["label"] = dimension.label
    if dimension.format:
        info["format"] = dimension.format
    if dimension.value_format_name:
        info["value_format_name"] = dimension.value_format_name
    if dimension.meta:
        info["meta"] = dimension.meta
    return _drop_none(info)


def _describe_metric(
    metric: Metric,
    warnings: list[dict[str, Any]],
    model_name: str | None,
    model: Model | None = None,
    *,
    graph: SemanticGraph | None = None,
    enforce_visibility: bool = False,
    accessible_models: set[str] | None = None,
    include_source_file: bool = True,
) -> dict[str, Any]:
    base_metric = metric.base_metric
    sql_expr = metric.sql
    filters = metric.filters or []
    drill_fields = metric.drill_fields or []
    if graph is not None and (enforce_visibility or accessible_models is not None):
        if base_metric and not metric_ref_is_visible(
            graph,
            base_metric,
            default_model=model_name,
            enforce_visibility=enforce_visibility,
            accessible_models=accessible_models,
        ):
            base_metric = None
        if sql_expr and _expression_references_hidden(
            sql_expr,
            graph,
            default_model=model_name,
            enforce_visibility=enforce_visibility,
            accessible_models=accessible_models,
        ):
            sql_expr = None
        filters = filter_visible_filters(
            filters,
            graph,
            default_model=model_name,
            enforce_visibility=enforce_visibility,
            accessible_models=accessible_models,
        )
        drill_fields = filter_visible_drill_fields(
            drill_fields,
            graph,
            default_model=model_name,
            enforce_visibility=enforce_visibility,
            accessible_models=accessible_models,
        )

    info: dict[str, Any] = {
        "name": metric.name,
        "agg": metric.agg,
        "sql": sql_expr,
        "type": metric.type,
        "expression_language": getattr(metric, "expression_language", None),
        "base_metric": base_metric,
        "comparison_type": metric.comparison_type,
        "calculation": metric.calculation,
        "time_offset": metric.time_offset,
        "window": metric.window,
        "grain_to_date": metric.grain_to_date,
        "window_order": metric.window_order,
        "filters": filters,
        "drill_fields": drill_fields,
        "public": metric.public,
    }
    _add_common_fields(
        info,
        metric,
        warnings,
        context="measure",
        model_name=model_name,
        inherited_from=model,
        include_source_file=include_source_file,
    )
    if metric.description:
        info["description"] = metric.description
    if metric.label:
        info["label"] = metric.label
    if metric.format:
        info["format"] = metric.format
    if metric.value_format_name:
        info["value_format_name"] = metric.value_format_name
    if metric.meta:
        info["meta"] = metric.meta
    result = _drop_none(info)
    # Current Sidequery Swift DTOs decode these as non-optional arrays. Keep
    # them present even when empty while Sidequery moves to richer metadata.
    result.setdefault("filters", [])
    result.setdefault("drill_fields", [])
    return result


def _describe_relationship(
    relationship: Relationship,
    warnings: list[dict[str, Any]],
    graph: SemanticGraph,
    model: Model | None = None,
    *,
    enforce_visibility: bool = False,
    include_source_file: bool = True,
) -> dict[str, Any]:
    tmdl_name = getattr(relationship, "_tmdl_relationship_name", None)
    redacted_keys = redact_relationship_keys(relationship, model, graph, enforce_visibility=enforce_visibility)
    info: dict[str, Any] = {
        "name": relationship.name,
        "type": relationship.type,
        "foreign_key": redacted_keys["foreign_key"],
        "primary_key": redacted_keys["primary_key"],
        "through": redacted_keys["through"],
        "through_foreign_key": redacted_keys["through_foreign_key"],
        "related_foreign_key": redacted_keys["related_foreign_key"],
        "metadata": relationship.metadata,
    }
    if relationship.active is not True:
        info["active"] = relationship.active
    _add_common_fields(
        info,
        relationship,
        warnings,
        context="relationship",
        model_name=model.name if model else None,
        inherited_from=model,
        alternate_warning_names=[tmdl_name] if tmdl_name else None,
        include_source_file=include_source_file,
    )
    if tmdl_name:
        info["tmdl_name"] = tmdl_name
    return _drop_none(info)


def _add_common_fields(
    info: dict[str, Any],
    obj: Any,
    warnings: list[dict[str, Any]],
    *,
    context: str,
    model_name: str | None = None,
    inherited_from: Any | None = None,
    alternate_warning_names: list[str] | None = None,
    include_source_file: bool = True,
) -> None:
    source_format = getattr(obj, "_source_format", None) or getattr(inherited_from, "_source_format", None)
    if source_format:
        info["source_format"] = source_format
    if include_source_file:
        source_file = getattr(obj, "_source_file", None) or getattr(inherited_from, "_source_file", None)
        if source_file:
            info["source_file"] = source_file

    tmdl_expression = getattr(obj, "_tmdl_expression", None)
    dax_expression = _dax_expression_text(obj)
    if tmdl_expression:
        info["tmdl_expression"] = tmdl_expression
    if dax_expression:
        info["dax"] = dax_expression
    if tmdl_expression or dax_expression:
        info["original_expression"] = tmdl_expression or dax_expression

    tmdl_metadata = _tmdl_metadata(obj)
    if tmdl_metadata:
        info["tmdl"] = tmdl_metadata

    _add_warning_fields(
        info,
        getattr(obj, "name", None),
        context,
        warnings,
        model_name=model_name,
        alternate_names=alternate_warning_names,
    )


def _tmdl_metadata(obj: Any) -> dict[str, Any]:
    fields = {
        "node_type": "_tmdl_node_type",
        "name_raw": "_tmdl_name_raw",
        "relationship_name": "_tmdl_relationship_name",
        "relationship_name_raw": "_tmdl_relationship_name_raw",
        "data_type": "_tmdl_data_type",
        "description": "_tmdl_description",
        "properties": "_tmdl_properties",
        "relationship_properties": "_tmdl_relationship_properties",
        "raw_value_properties": "_tmdl_raw_value_properties",
        "property_order": "_tmdl_property_order",
        "leading_comments": "_tmdl_leading_comments",
        "child_nodes": "_tmdl_child_nodes",
    }
    metadata: dict[str, Any] = {}
    for output_key, attr in fields.items():
        value = getattr(obj, attr, None)
        if value is None or value == [] or value == {}:
            continue
        metadata[output_key] = _json_safe(value)

    if getattr(obj, "_tmdl_is_active_explicit", False):
        metadata["is_active_explicit"] = True

    return metadata


def _add_warning_fields(
    info: dict[str, Any],
    name: str | None,
    context: str,
    warnings: list[dict[str, Any]],
    *,
    model_name: str | None = None,
    alternate_names: list[str] | None = None,
) -> None:
    matched = [
        warning
        for warning in warnings
        if warning.get("context") == context and _warning_matches(warning, name, model_name, alternate_names)
    ]
    if not matched:
        return
    info["import_warnings"] = matched
    info["unsupported"] = any(
        warning.get("code") in {"dax_parse_error", "dax_parser_unavailable", "relationship_parse_skip"}
        for warning in matched
    )


def _dax_expression_text(obj: Any) -> str | None:
    for attr in ("_dax_expression", "dax"):
        value = getattr(obj, attr, None)
        if isinstance(value, str) and value.strip():
            return value
    return None


def _warning_matches(
    warning: dict[str, Any],
    name: str | None,
    model_name: str | None,
    alternate_names: list[str] | None = None,
) -> bool:
    warning_model = warning.get("model")
    if model_name and warning_model and warning_model != model_name:
        return False

    if name is None:
        return True

    warning_name = warning.get("name")
    if warning_name == name:
        return True
    for alternate_name in alternate_names or []:
        if alternate_name and warning_name == alternate_name:
            return True
    if model_name and warning_name == f"{model_name}.{name}":
        return True
    if warning_model and warning_name == f"{warning_model}.{name}":
        return True
    return False


def _warnings(graph: SemanticGraph) -> list[dict[str, Any]]:
    warnings = getattr(graph, "import_warnings", []) or []
    return [dict(warning) for warning in warnings if isinstance(warning, dict)]


def _json_safe(value: Any) -> Any:
    if is_dataclass(value):
        return _json_safe(asdict(value))
    if hasattr(value, "model_dump"):
        return _json_safe(value.model_dump(exclude_none=True))
    if isinstance(value, dict):
        return {str(key): _json_safe(item) for key, item in value.items() if item is not None}
    if isinstance(value, (list, tuple, set)):
        return [_json_safe(item) for item in value]
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    return str(value)


def _drop_none(value: dict[str, Any]) -> dict[str, Any]:
    return {key: item for key, item in value.items() if item is not None and item != []}
