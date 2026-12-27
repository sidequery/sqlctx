"""Validation and error handling for semantic layer."""

from functools import lru_cache
from typing import TYPE_CHECKING, Literal, get_args, get_origin

from sqlctx.runtime import native_authoring

if TYPE_CHECKING:
    from sqlctx.core.consumption import Explore, SavedQuery
    from sqlctx.core.metric import Metric
    from sqlctx.core.model import Model
    from sqlctx.core.semantic_graph import SemanticGraph


class ValidationError(Exception):
    """Raised when semantic layer validation fails."""

    pass


class QueryValidationError(ValidationError, ValueError):
    """Raised when query validation fails."""

    pass


class MetricValidationError(ValidationError):
    """Raised when metric validation fails."""

    pass


class ModelValidationError(ValidationError):
    """Raised when model validation fails."""

    pass


def validate_governance(value, label: str) -> tuple[list[str], list[str]]:
    """Validate cross-field governance lifecycle metadata."""
    errors: list[str] = []
    warnings: list[str] = []
    deprecation = getattr(value, "deprecation", None)
    status = getattr(value, "status", None)
    if status == "deprecated" and deprecation is None:
        errors.append(f"{label} is deprecated but has no deprecation lifecycle/message")
    if deprecation is not None:
        if not deprecation.message:
            warnings.append(f"{label} deprecation has no migration message")
        if deprecation.deprecated_at and deprecation.sunset_at and deprecation.sunset_at < deprecation.deprecated_at:
            errors.append(f"{label} deprecation sunset_at is before deprecated_at")
    tags = getattr(value, "tags", []) or []
    if len(tags) != len(set(tags)):
        errors.append(f"{label} has duplicate governance tags")
    return errors, warnings


def _qualified_consumption_refs(references: list[str], base_model: str) -> list[str]:
    return [ref if "." in ref or "(" in ref or " " in ref else f"{base_model}.{ref}" for ref in references]


def _qualified_consumption_metrics(references: list[str], base_model: str, graph: "SemanticGraph") -> list[str]:
    return [ref if ref in graph.metrics else _qualified_consumption_refs([ref], base_model)[0] for ref in references]


def _is_metric_or_dimension(reference: str, graph: "SemanticGraph") -> bool:
    return not validate_query([reference], [], graph) or not validate_query([], [reference], graph)


def _filter_contains_subquery(expression: str) -> str | None:
    """Return an error message if a consumption filter contains a subquery or multiple statements."""
    if native_authoring():
        import json

        from sqlctx.rust_bridge import _call_semantic_entrypoint, get_rust_module

        # Inspect the predicate in query context. The catalog binder below
        # still validates fragment boundaries and resolves its field references.
        statement = json.loads(
            _call_semantic_entrypoint(
                get_rust_module(), "inspect_transport_sql", f"select 1 where {expression}", "duckdb"
            )
        )
        if statement["expression_subquery"]:
            return "filter expression cannot contain subqueries"
        return None

    import sqlglot
    from sqlglot import exp

    try:
        statements = sqlglot.parse(expression, read="duckdb")
    except Exception:
        return None
    if len(statements) != 1 or statements[0] is None:
        return "filter expression must be a single SQL expression"
    parsed = statements[0]
    if any(True for _ in parsed.find_all((exp.Subquery, exp.Query, exp.Exists))):
        return "filter expression cannot contain subqueries"
    return None


def _validate_consumption_expressions(
    label: str,
    field_kind: str,
    expressions: list[str],
    base_model: str,
    graph: "SemanticGraph",
    *,
    query_metrics: list[str] | None = None,
    query_dimensions: list[str] | None = None,
    referenced_fields: set[str] | None = None,
) -> list[str]:
    from sqlctx.core.consumption import expression_field_references
    from sqlctx.semantic_handoff import RustBackendUnavailableError, UnsupportedSemanticFeaturesError

    try:
        if field_kind == "filter":
            for expression in expressions:
                subquery_error = _filter_contains_subquery(expression)
                if subquery_error is not None:
                    return [f"{label} contains an invalid {field_kind} expression: {subquery_error}"]

        references = expression_field_references(
            expressions,
            base_model,
            graph_metrics=graph.metrics.keys(),
            graph_models=graph.models.keys(),
            order=field_kind == "ordering",
        )
    except (RustBackendUnavailableError, UnsupportedSemanticFeaturesError):
        raise
    except Exception as error:
        return [f"{label} contains an invalid {field_kind} expression: {error}"]
    if not references:
        return []
    if referenced_fields is not None:
        referenced_fields.update(references)
    errors = [
        f"{label} {field_kind} field '{reference}' is not a metric or dimension"
        for reference in sorted(references)
        if not _is_metric_or_dimension(reference, graph)
    ]
    if errors:
        return errors

    expression_metrics: list[str] = []
    expression_dimensions: list[str] = []
    for reference in sorted(references):
        if not validate_query([reference], [], graph):
            expression_metrics.append(reference)
        else:
            expression_dimensions.append(reference)
    compatibility_errors = validate_query(
        [*(query_metrics or []), *expression_metrics],
        [*(query_dimensions or []), *expression_dimensions],
        graph,
    )
    return [
        f"{label} {field_kind} expression is incompatible with its selected query: {error}"
        for error in compatibility_errors
    ]


def _validate_order_fields_selected(
    label: str,
    references: set[str],
    selected_metrics: list[str],
    selected_dimensions: list[str],
) -> list[str]:
    selected = {*selected_metrics, *selected_dimensions}
    outside = sorted(references - selected)
    if not outside:
        return []
    return [f"{label} ordering field(s) must be selected by the query: {', '.join(outside)}"]


def _validate_consumption_base_model(
    label: str,
    base_model: str,
    metrics: list[str],
    dimensions: list[str],
    graph: "SemanticGraph",
    segments: list[str] | None = None,
    parameters: dict | None = None,
) -> list[str]:
    if native_authoring():
        from sqlctx.core.native_consumption import selected_models as native_selected_models
        from sqlctx.semantic_handoff import RustBackendUnavailableError, UnsupportedSemanticFeaturesError

        try:
            selected_models = native_selected_models(graph, metrics, dimensions, segments, parameters)
        except (RustBackendUnavailableError, UnsupportedSemanticFeaturesError):
            raise
        except ValueError as error:
            return [f"{label} has invalid model references: {error}"]
    else:
        from sqlctx.sql.generator import SQLGenerator

        generator = SQLGenerator(graph)
        selected_models = generator._find_required_models(
            metrics, dimensions, generator._resolve_segments(segments or [])
        )
    errors: list[str] = []
    for model_name in selected_models:
        if model_name == base_model:
            continue
        try:
            graph.find_relationship_path(base_model, model_name)
        except (KeyError, ValueError):
            errors.append(f"{label} has no join path from base model '{base_model}' to selected model '{model_name}'")
    return errors


def validate_explore(explore: "Explore", graph: "SemanticGraph") -> tuple[list[str], list[str]]:
    """Validate a curated Explore/View contract against the physical graph."""
    from sqlctx.core.parameter import ParameterSet

    errors, warnings = validate_governance(explore, f"Explore '{explore.name}'")
    if explore.model not in graph.models:
        errors.append(f"Explore '{explore.name}' references model '{explore.model}' which doesn't exist")
        return errors, warnings
    dimensions = [*(explore.allowed_dimensions or []), *explore.default_dimensions]
    metrics = [*(explore.allowed_metrics or []), *explore.default_metrics]
    qualified_metrics = _qualified_consumption_metrics(metrics, explore.model, graph)
    qualified_dimensions = _qualified_consumption_refs(dimensions, explore.model)
    errors.extend(
        validate_query(
            qualified_metrics,
            qualified_dimensions,
            graph,
        )
    )
    errors.extend(
        _validate_consumption_base_model(
            f"Explore '{explore.name}'",
            explore.model,
            qualified_metrics,
            qualified_dimensions,
            graph,
        )
    )
    for field_kind, references in (
        ("filter", explore.allowed_filter_fields or []),
        ("ordering", explore.allowed_order_by or []),
    ):
        for reference in _qualified_consumption_metrics(references, explore.model, graph):
            if not _is_metric_or_dimension(reference, graph):
                errors.append(f"Explore '{explore.name}' {field_kind} field '{reference}' is not a metric or dimension")
    parameters = ParameterSet(graph.parameters)
    for filters, allowed in [(explore.filters, None), (explore.default_filters, explore.allowed_filter_fields)]:
        if not filters:
            continue
        try:
            expressions = [parameters.interpolate(sql) for sql in filters]
        except (KeyError, TypeError, ValueError) as error:
            errors.append(f"Explore '{explore.name}' has invalid parameter defaults: {error}")
            continue
        fields: set[str] = set()
        errors.extend(
            _validate_consumption_expressions(
                f"Explore '{explore.name}'",
                "filter",
                expressions,
                explore.model,
                graph,
                query_metrics=qualified_metrics,
                query_dimensions=qualified_dimensions,
                referenced_fields=fields,
            )
        )
        if allowed is not None:
            denied = sorted(fields - set(_qualified_consumption_metrics(allowed, explore.model, graph)))
            if denied:
                errors.append(
                    f"Explore '{explore.name}' default filters reference fields that are not allowed: {', '.join(denied)}"
                )
    ordering_fields: set[str] = set()
    errors.extend(
        _validate_consumption_expressions(
            f"Explore '{explore.name}'",
            "ordering",
            explore.default_order_by,
            explore.model,
            graph,
            query_metrics=qualified_metrics,
            query_dimensions=qualified_dimensions,
            referenced_fields=ordering_fields,
        )
    )
    errors.extend(
        _validate_order_fields_selected(
            f"Explore '{explore.name}' default",
            ordering_fields,
            _qualified_consumption_metrics(explore.default_metrics, explore.model, graph),
            _qualified_consumption_refs(explore.default_dimensions, explore.model),
        )
    )
    if not metrics and not dimensions:
        warnings.append(f"Explore '{explore.name}' defines no allowed or default fields")
    if any(not value.strip() for value in [*explore.filters, *explore.default_filters, *explore.default_order_by]):
        errors.append(f"Explore '{explore.name}' contains an empty filter or ordering expression")
    return errors, warnings


def validate_saved_query(saved_query: "SavedQuery", graph: "SemanticGraph") -> tuple[list[str], list[str]]:
    """Validate a SavedQuery against its Explore and physical graph."""
    errors, warnings = validate_governance(saved_query, f"Saved query '{saved_query.name}'")
    metricflow_metadata = (saved_query.metadata or {}).get("metricflow", {})
    preserved_external_syntax = metricflow_metadata.get("executable") is False
    if preserved_external_syntax:
        warnings.append(
            f"Saved query '{saved_query.name}' is preserved from MetricFlow but is not executable: "
            f"{metricflow_metadata.get('compatibility_message', 'convert source expressions to sqlctx references')}"
        )
    base_model = ""
    explore = None
    if saved_query.explore:
        explore = graph.explores.get(saved_query.explore)
        if explore is None:
            errors.append(
                f"Saved query '{saved_query.name}' references explore '{saved_query.explore}' which doesn't exist"
            )
        else:
            base_model = explore.model
    metrics = (
        _qualified_consumption_metrics(saved_query.metrics, base_model, graph) if base_model else saved_query.metrics
    )
    dimensions = (
        _qualified_consumption_refs(saved_query.dimensions, base_model) if base_model else saved_query.dimensions
    )
    validated_filters = list(saved_query.filters)
    inherited_explore_filters = list(explore.filters) if explore is not None else []
    from sqlctx.core.parameter import ParameterSet

    parameter_set = ParameterSet(graph.parameters, saved_query.parameters)
    try:
        validated_filters = [parameter_set.interpolate(expression) for expression in validated_filters]
        inherited_explore_filters = [parameter_set.interpolate(expression) for expression in inherited_explore_filters]
    except (KeyError, TypeError, ValueError) as error:
        errors.append(f"Saved query '{saved_query.name}' has invalid parameter values: {error}")
        validated_filters = []
        inherited_explore_filters = []
    if not preserved_external_syntax:
        errors.extend(validate_query(metrics, dimensions, graph))
        filter_fields: set[str] = set()
        ordering_fields: set[str] = set()
        errors.extend(
            _validate_consumption_expressions(
                f"Saved query '{saved_query.name}'",
                "filter",
                validated_filters,
                base_model,
                graph,
                query_metrics=metrics,
                query_dimensions=dimensions,
                referenced_fields=filter_fields,
            )
        )
        errors.extend(
            _validate_consumption_expressions(
                f"Saved query '{saved_query.name}'",
                "ordering",
                saved_query.order_by,
                base_model,
                graph,
                query_metrics=metrics,
                query_dimensions=dimensions,
                referenced_fields=ordering_fields,
            )
        )
        errors.extend(
            _validate_order_fields_selected(
                f"Saved query '{saved_query.name}'",
                ordering_fields,
                metrics,
                dimensions,
            )
        )
        valid_segments: list[str] = []
        for raw_segment in saved_query.segments:
            segment_ref = raw_segment
            if "." not in segment_ref and base_model:
                segment_ref = f"{base_model}.{segment_ref}"
            if "." not in segment_ref:
                errors.append(
                    f"Saved query '{saved_query.name}' segment reference must be in format 'model.segment': "
                    f"{raw_segment}"
                )
                continue
            model_name, segment_name = segment_ref.split(".", 1)
            model = graph.models.get(model_name)
            if model is None:
                errors.append(
                    f"Saved query '{saved_query.name}' segment '{raw_segment}' references model "
                    f"'{model_name}' which doesn't exist"
                )
            elif model.get_segment(segment_name) is None:
                errors.append(
                    f"Saved query '{saved_query.name}' references segment '{segment_name}' which doesn't exist "
                    f"on model '{model_name}'"
                )
            else:
                valid_segments.append(segment_ref)
        if explore is not None:
            errors.extend(
                _validate_consumption_base_model(
                    f"Saved query '{saved_query.name}'",
                    explore.model,
                    metrics,
                    dimensions,
                    graph,
                    segments=valid_segments,
                    parameters=saved_query.parameters,
                )
            )
            errors.extend(
                _validate_consumption_expressions(
                    f"Saved query '{saved_query.name}' inherited Explore '{explore.name}'",
                    "filter",
                    inherited_explore_filters,
                    base_model,
                    graph,
                    query_metrics=metrics,
                    query_dimensions=dimensions,
                )
            )
            if explore.allowed_metrics is not None:
                allowed_metrics = set(_qualified_consumption_metrics(explore.allowed_metrics, base_model, graph))
                denied_metrics = sorted(set(metrics) - allowed_metrics)
                if denied_metrics:
                    errors.append(
                        f"Saved query '{saved_query.name}' selects metric(s) not allowed by Explore "
                        f"'{explore.name}': {', '.join(denied_metrics)}"
                    )
            if explore.allowed_dimensions is not None:
                allowed_dimensions = set(_qualified_consumption_refs(explore.allowed_dimensions, base_model))
                denied_dimensions = sorted(set(dimensions) - allowed_dimensions)
                if denied_dimensions:
                    errors.append(
                        f"Saved query '{saved_query.name}' selects dimension(s) not allowed by Explore "
                        f"'{explore.name}': {', '.join(denied_dimensions)}"
                    )

            if explore.allowed_filter_fields is not None:
                allowed_filters = set(_qualified_consumption_metrics(explore.allowed_filter_fields, base_model, graph))
                denied_filters = sorted(filter_fields - allowed_filters)
                if denied_filters:
                    errors.append(
                        f"Saved query '{saved_query.name}' filters on field(s) not allowed by Explore "
                        f"'{explore.name}': {', '.join(denied_filters)}"
                    )
            if explore.allowed_order_by is not None:
                allowed_ordering = set(_qualified_consumption_metrics(explore.allowed_order_by, base_model, graph))
                denied_ordering = sorted(ordering_fields - allowed_ordering)
                if denied_ordering:
                    errors.append(
                        f"Saved query '{saved_query.name}' orders by field(s) not allowed by Explore "
                        f"'{explore.name}': {', '.join(denied_ordering)}"
                    )
            if (
                explore.max_limit is not None
                and saved_query.limit is not None
                and saved_query.limit > explore.max_limit
            ):
                errors.append(
                    f"Saved query '{saved_query.name}' limit {saved_query.limit} exceeds Explore "
                    f"'{explore.name}' max_limit {explore.max_limit}"
                )
    if not saved_query.metrics and not saved_query.dimensions:
        errors.append(f"Saved query '{saved_query.name}' must select at least one metric or dimension")
    if any(not value.strip() for value in [*saved_query.filters, *saved_query.order_by]):
        errors.append(f"Saved query '{saved_query.name}' contains an empty filter or ordering expression")
    return errors, warnings


def _extract_literal_strings(annotation) -> set[str]:
    if get_origin(annotation) is Literal:
        return {value for value in get_args(annotation) if isinstance(value, str)}

    values = set()
    for arg in get_args(annotation):
        values.update(_extract_literal_strings(arg))
    return values


@lru_cache(maxsize=1)
def _valid_measure_aggs() -> set[str]:
    from sqlctx.core.metric import Metric

    annotation = Metric.model_fields["agg"].annotation
    return _extract_literal_strings(annotation)


def validate_model(model: "Model") -> list[str]:
    """Validate a model definition.

    Args:
        model: Model to validate

    Returns:
        List of validation errors (empty if valid)
    """
    errors = []

    # A model may legitimately have no primary key (None) -- e.g. a fact or disconnected table
    # imported from a format that declares none; it simply cannot serve as a join target. An
    # explicitly empty primary key (empty string or list) is still treated as a misconfiguration.
    if model.primary_key is not None and not model.primary_key:
        errors.append(f"Model '{model.name}' must have a primary_key defined")

    # Check for a physical, SQL, DAX, or externally sourced model definition.
    # Hex ``view`` resources are presentation layers over a base model and are
    # intentionally table-less, so they are exempt from this requirement.
    is_hex_view = bool((getattr(model, "meta", None) or {}).get("hex_resource_type") == "view")
    if (
        not is_hex_view
        and not model.table
        and not model.sql
        and not getattr(model, "source_uri", None)
        and not getattr(model, "dax", None)
    ):
        errors.append(f"Model '{model.name}' must have one of 'table', 'sql', 'dax', or 'source_uri' defined")

    for label, items in [
        ("dimension", model.dimensions),
        ("metric", model.metrics),
        ("segment", model.segments),
        ("pre-aggregation", model.pre_aggregations),
    ]:
        seen_names = set()
        for item in items:
            if item.name in seen_names:
                errors.append(f"Model '{model.name}' has duplicate {label} '{item.name}'")
            seen_names.add(item.name)

    if model.default_time_dimension:
        default_time_dimension = model.get_dimension(model.default_time_dimension)
        if default_time_dimension is None:
            errors.append(
                f"Model '{model.name}' default_time_dimension "
                f"'{model.default_time_dimension}' does not reference a dimension"
            )
        elif default_time_dimension.type != "time":
            errors.append(
                f"Model '{model.name}' default_time_dimension "
                f"'{model.default_time_dimension}' must reference a time dimension"
            )

    # Check that dimensions have valid types
    for dim in model.dimensions:
        if dim.type not in ["categorical", "time", "boolean", "numeric"]:
            errors.append(
                f"Model '{model.name}': dimension '{dim.name}' has invalid type '{dim.type}'. "
                f"Must be one of: categorical, time, boolean, numeric"
            )

        # Ossie declares temporal field types independently of query grain.
        # Its validated source fields must retain their original values rather
        # than acquiring a fabricated default truncation during CLI loading.
        ossie_field = "ossie_source_kind" in (model.metadata or {}) and "ossie_source_name" in (dim.metadata or {})
        if dim.type == "time" and not dim.granularity and not ossie_field:
            errors.append(f"Model '{model.name}': time dimension '{dim.name}' should have a granularity defined")

    # Check that measures have valid aggregation types
    # Derived, ratio, cumulative, time_comparison, and conversion metrics don't need agg
    for measure in model.metrics:
        # Skip validation for complex metric types that don't use agg
        if measure.type in ["derived", "ratio", "cumulative", "time_comparison", "conversion", "retention", "cohort"]:
            continue

        valid_aggs = _valid_measure_aggs()

        if measure.agg in valid_aggs:
            continue
        if measure.agg is None and measure.sql:
            from sqlctx.sql.aggregation_detection import sql_has_aggregate

            if sql_has_aggregate(measure.sql):
                continue
        # Opaque complete expressions (e.g. imported Cube/Tesseract
        # number_agg/time/string/boolean measures) preserve their sql verbatim
        # with agg=None and are valid even when the sql is a plain column.
        if measure.agg is None and getattr(measure, "sql_is_complete", False) and measure.sql:
            continue
        if measure.agg not in valid_aggs:
            valid_aggs_str = ", ".join(sorted(valid_aggs))
            errors.append(
                f"Model '{model.name}': measure '{measure.name}' has invalid aggregation '{measure.agg}'. "
                f"Must be one of: {valid_aggs_str}"
            )

    for preagg in model.pre_aggregations:
        for measure_name in preagg.measures or []:
            if model.get_metric(measure_name) is None:
                errors.append(
                    f"Pre-aggregation '{model.name}.{preagg.name}' references unknown measure '{measure_name}'"
                )
        for dimension_name in preagg.dimensions or []:
            if model.get_dimension(dimension_name) is None:
                errors.append(
                    f"Pre-aggregation '{model.name}.{preagg.name}' references unknown dimension '{dimension_name}'"
                )
        if preagg.time_dimension:
            time_dimension = model.get_dimension(preagg.time_dimension)
            if time_dimension is None:
                errors.append(
                    f"Pre-aggregation '{model.name}.{preagg.name}' references unknown time_dimension "
                    f"'{preagg.time_dimension}'"
                )
            elif time_dimension.type != "time":
                errors.append(
                    f"Pre-aggregation '{model.name}.{preagg.name}' time_dimension "
                    f"'{preagg.time_dimension}' must reference a time dimension"
                )

    return errors


# Pre-aggregation configuration that sqlctx parses and stores (e.g. so Cube
# models round-trip cleanly) but does not act on during query routing or refresh.
# Surfacing these as non-fatal warnings keeps an imported model from silently
# behaving differently than it did in its source tool. See docs/compatibility/cube.md.
_INERT_PREAGG_TYPE_NOTES = {
    "rollup_join": (
        "type 'rollup_join' is parsed but not executed; sqlctx matches and materializes it as a "
        "plain rollup and does not perform cross-data-source rollup joins"
    ),
    "lambda": (
        "type 'lambda' is parsed but not executed; sqlctx treats it as a plain rollup and does not "
        "union a batch rollup with real-time source data"
    ),
}


def _preagg_unions_source(preagg) -> bool:
    """A lambda pre-aggregation that actually unions fresh source data at query time.

    When True the lambda is executed (UNION of the batch rollup with a fresh source
    aggregation split at build_range_end), so its 'inert' and 'build_range no runtime
    effect' notes no longer apply.
    """
    return (
        preagg.type == "lambda"
        and getattr(preagg, "union_with_source_data", False)
        and preagg.build_range_end is not None
    )


def validate_model_warnings(model: "Model") -> list[str]:
    """Collect non-fatal warnings for a model definition.

    Unlike :func:`validate_model`, these never fail validation. They flag
    pre-aggregation configuration that sqlctx accepts and stores but does not
    act on at query or refresh time, so an imported model (for example from Cube)
    is not silently degraded without notice.

    Args:
        model: Model to inspect

    Returns:
        List of warning messages (empty if none)
    """
    warnings: list[str] = []

    for preagg in model.pre_aggregations:
        prefix = f"Pre-aggregation '{model.name}.{preagg.name}'"

        # A lambda with union_with_source_data + build_range_end is executed (it
        # unions the batch rollup with fresh source data), so its inert-type note and
        # build_range note no longer apply.
        unions_source = _preagg_unions_source(preagg)

        inert_type_note = _INERT_PREAGG_TYPE_NOTES.get(preagg.type)
        if inert_type_note and not unions_source:
            warnings.append(f"{prefix}: {inert_type_note}")

        if (preagg.build_range_start is not None or preagg.build_range_end is not None) and not unions_source:
            warnings.append(
                f"{prefix}: build_range_start/build_range_end have no runtime effect; sqlctx does not "
                "bound materialization by a build range"
            )

        if preagg.refresh_key and preagg.refresh_key.sql:
            warnings.append(
                f"{prefix}: refresh_key.sql is parsed but not executed; sqlctx has no scheduler to run a "
                "change-detection query, so refresh timing must come from your external orchestrator"
            )

    return warnings


def _find_metric_owner_model(measure: "Metric", graph: "SemanticGraph") -> str | None:
    """Return the model name that owns ``measure`` if it is model-scoped."""
    for model_name, model in graph.models.items():
        for candidate in model.metrics:
            if candidate is measure:
                return model_name
    return None


def _resolve_metric_node(
    ref: str,
    graph: "SemanticGraph",
    current_owner: str | None = None,
) -> tuple[str | None, "Metric"] | None:
    """Resolve a metric reference to ``(owner_model_name, Metric)``."""
    if not ref or not isinstance(ref, str):
        return None
    ref = ref.strip()
    if not ref:
        return None
    if "." in ref and ref not in graph.metrics:
        model_name, measure_name = ref.split(".", 1)
        try:
            model = graph.get_model(model_name)
        except KeyError:
            return None
        metric = model.get_metric(measure_name)
        return (model.name, metric) if metric is not None else None
    if current_owner is not None:
        try:
            owner_model = graph.get_model(current_owner)
        except KeyError:
            owner_model = None
        if owner_model is not None:
            local_metric = owner_model.get_metric(ref)
            if local_metric is not None:
                return (owner_model.name, local_metric)
    if ref in graph.metrics:
        return (None, graph.metrics[ref])
    try:
        owner_name, metric = graph.resolve_metric_reference(ref)
        return (owner_name, metric)
    except KeyError:
        pass
    for m_name, model in graph.models.items():
        local_metric = model.get_metric(ref)
        if local_metric is not None:
            return (m_name, local_metric)
    return None


def _metric_node_key(owner: str | None, name: str) -> str:
    return f"{owner}.{name}" if owner else name


def _direct_metric_dependencies(
    measure: "Metric",
    graph: "SemanticGraph",
    owner_model_name: str | None = None,
) -> list[str]:
    """Return direct metric reference names referenced by ``measure`` across all metric types."""
    if measure.type in {"derived", "ratio", "time_comparison", "cumulative"}:
        if measure.type == "cumulative" and measure.agg:
            # A parsed aggregate's argument is a physical column.
            return []
        return sorted(ref.strip() for ref in measure.get_dependencies(graph, owner_model_name) if ref.strip())
    if not measure.type and not measure.agg and measure.sql:
        sql_ref = measure.sql.strip()
        if "." in sql_ref and " " not in sql_ref and not any(op in sql_ref for op in ["+", "-", "*", "/", "(", ")"]):
            return [sql_ref]
    return []


def validate_table_calculation(calc, graph: "SemanticGraph") -> tuple[list[str], list[str]]:
    """Validate a TableCalculation definition."""
    errors: list[str] = []
    warnings: list[str] = []
    label = f"Table calculation '{calc.name}'"
    if calc.type == "formula":
        if not calc.expression or not calc.expression.strip():
            errors.append(f"{label} of type 'formula' must have 'expression' defined")
    else:
        if calc.type != "row_number" and not calc.field:
            errors.append(f"{label} of type '{calc.type}' must have 'field' defined")
    if calc.type == "moving_average":
        if calc.window_size is None or calc.window_size <= 0:
            errors.append(f"{label} of type 'moving_average' must have a positive 'window_size'")
    if calc.type == "percentile":
        if calc.percentile is None or not (0.0 <= calc.percentile <= 1.0):
            errors.append(f"{label} of type 'percentile' must have 'percentile' between 0 and 1")
    return errors, warnings


def validate_metric(
    measure: "Metric",
    graph: "SemanticGraph",
    *,
    model_name: str | None = None,
    strict_refs: bool = False,
) -> list[str]:
    """Validate a measure definition.

    Args:
        measure: Metric to validate
        graph: Semantic graph containing models
        model_name: Optional owning model name for model-scoped metrics

    Returns:
        List of validation errors (empty if valid)
    """
    errors = []
    owner_model_name = model_name if model_name is not None else _find_metric_owner_model(measure, graph)

    # Check measure type
    if measure.type and measure.type not in [
        "ratio",
        "derived",
        "cumulative",
        "time_comparison",
        "conversion",
        "retention",
        "cohort",
    ]:
        errors.append(
            f"Metric '{measure.name}' has invalid type '{measure.type}'. "
            f"Must be one of: ratio, derived, cumulative, time_comparison, conversion, retention, cohort"
        )
        return errors  # Can't continue validation with invalid type

    # Validate untyped metrics with sql (measure references)
    if not measure.type and not measure.agg and measure.sql:
        # Only validate direct model.measure references here.
        # Complex SQL expressions (e.g., COUNT(model.col) / COUNT(other.col))
        # are valid untyped metrics and should not be split as plain refs.
        sql_ref = measure.sql.strip()
        is_direct_ref = (
            "." in sql_ref and " " not in sql_ref and not any(op in sql_ref for op in ["+", "-", "*", "/", "(", ")"])
        )
        if is_direct_ref:
            ref_model_name, measure_name = sql_ref.split(".", 1)
            try:
                model = graph.get_model(ref_model_name)
            except KeyError:
                model = None
            if not model:
                errors.append(f"Metric '{measure.name}': model '{ref_model_name}' not found")
            elif not model.get_metric(measure_name):
                errors.append(
                    f"Metric '{measure.name}': measure '{measure_name}' not found in model '{ref_model_name}'"
                )

    # Validate based on type
    if measure.type == "ratio":
        if not measure.numerator:
            errors.append(f"Ratio measure '{measure.name}' must have 'numerator' defined")
        if not measure.denominator:
            errors.append(f"Ratio measure '{measure.name}' must have 'denominator' defined")

        # Validate both qualified and unqualified references
        for ref_type, ref in [
            ("numerator", measure.numerator),
            ("denominator", measure.denominator),
        ]:
            if not ref:
                continue
            if "." in ref and ref not in graph.metrics:
                ref_model_name, measure_name = ref.split(".", 1)
                try:
                    model = graph.get_model(ref_model_name)
                except KeyError:
                    model = None
                if not model:
                    errors.append(f"Ratio measure '{measure.name}': {ref_type} model '{ref_model_name}' not found")
                elif not model.get_metric(measure_name):
                    errors.append(
                        f"Ratio measure '{measure.name}': {ref_type} measure '{measure_name}' not found in model '{ref_model_name}'"
                    )
            elif strict_refs or graph.models or owner_model_name is not None:
                if _resolve_metric_node(ref, graph, owner_model_name) is None:
                    errors.append(f"Ratio measure '{measure.name}': {ref_type} metric '{ref}' not found")

        circular_deps = _check_circular_dependencies(measure, graph, set(), owner_model_name=owner_model_name)
        if circular_deps:
            errors.append(f"Ratio measure '{measure.name}' has circular dependency: {' -> '.join(circular_deps)}")

    elif measure.type == "derived":
        if not measure.sql and not getattr(measure, "has_untranslated_dax", False):
            errors.append(f"Derived measure '{measure.name}' must have 'expr' defined")
        if getattr(measure, "has_untranslated_dax", False):
            return errors

        # Auto-detect dependencies and check for circular references
        dependencies = measure.get_dependencies(graph, owner_model_name)
        self_qualified = _metric_node_key(owner_model_name, measure.name)

        # Check for self-reference first
        if measure.name in dependencies or self_qualified in dependencies:
            errors.append(f"Derived measure '{measure.name}' cannot reference itself")
        else:
            circular_deps = _check_circular_dependencies(measure, graph, set(), owner_model_name=owner_model_name)
            if circular_deps:
                errors.append(f"Derived measure '{measure.name}' has circular dependency: {' -> '.join(circular_deps)}")

    elif measure.type == "cumulative":
        if not measure.sql and not measure.window_expression and not getattr(measure, "base_metric", None):
            errors.append(f"Cumulative measure '{measure.name}' must have 'sql' or 'window_expression' defined")
        base_metric = getattr(measure, "base_metric", None)
        if base_metric and _resolve_metric_node(base_metric, graph, owner_model_name) is None:
            errors.append(f"Cumulative measure '{measure.name}': base_metric '{base_metric}' not found")
        circular_deps = _check_circular_dependencies(measure, graph, set(), owner_model_name=owner_model_name)
        if circular_deps:
            errors.append(f"Cumulative measure '{measure.name}' has circular dependency: {' -> '.join(circular_deps)}")

    elif measure.type == "time_comparison":
        base_metric = getattr(measure, "base_metric", None)
        if not base_metric:
            errors.append(f"Time comparison measure '{measure.name}' must have 'base_metric' defined")
        elif _resolve_metric_node(base_metric, graph, owner_model_name) is None:
            errors.append(f"Time comparison measure '{measure.name}': base_metric '{base_metric}' not found")
        circular_deps = _check_circular_dependencies(measure, graph, set(), owner_model_name=owner_model_name)
        if circular_deps:
            errors.append(
                f"Time comparison measure '{measure.name}' has circular dependency: {' -> '.join(circular_deps)}"
            )

    elif measure.type == "conversion":
        if not measure.entity:
            errors.append(f"Conversion measure '{measure.name}' must have 'entity' defined")
        steps = getattr(measure, "steps", None)
        if steps:
            if len(steps) < 2:
                errors.append(f"Conversion measure '{measure.name}' 'steps' requires at least 2 steps")
            if getattr(measure, "conversion_window", None):
                errors.append(
                    f"Conversion measure '{measure.name}' cannot specify both 'steps' and 'conversion_window'"
                )
        elif not getattr(measure, "base_event", None) or not getattr(measure, "conversion_event", None):
            errors.append(
                f"Conversion measure '{measure.name}' must have 'steps' or both 'base_event' and 'conversion_event'"
            )

    elif measure.type == "retention":
        if not measure.entity:
            errors.append(f"Retention measure '{measure.name}' must have 'entity' defined")
        if not measure.cohort_event:
            errors.append(f"Retention measure '{measure.name}' must have 'cohort_event' defined")

    elif measure.type == "cohort":
        if not measure.entity:
            errors.append(f"Cohort measure '{measure.name}' must have 'entity' defined")
        if not getattr(measure, "inner_metrics", None):
            errors.append(f"Cohort measure '{measure.name}' must have 'inner_metrics' defined")
        if not getattr(measure, "having", None):
            errors.append(f"Cohort measure '{measure.name}' must have 'having' defined")
        if not measure.agg:
            errors.append(f"Cohort measure '{measure.name}' must have 'agg' defined")

    return errors


_ACYCLIC_MEMO = None  # weakref.WeakKeyDictionary, initialized lazily


def _acyclic_safe_set(graph: "SemanticGraph") -> set[str]:
    """Return metrics proven acyclic for the graph's current version."""
    global _ACYCLIC_MEMO
    import weakref

    if _ACYCLIC_MEMO is None:
        _ACYCLIC_MEMO = weakref.WeakKeyDictionary()
    version = getattr(graph, "_version", 0)
    entry = _ACYCLIC_MEMO.get(graph)
    if entry is None or entry[0] != version:
        entry = (version, set())
        _ACYCLIC_MEMO[graph] = entry
    return entry[1]


def _check_circular_dependencies(
    measure: "Metric",
    graph: "SemanticGraph",
    visited: set[str] | None = None,
    path: list[str] | None = None,
    *,
    owner_model_name: str | None = None,
) -> list[str] | None:
    """Find a metric dependency cycle across all metric types and model/graph scopes.

    ``visited`` and ``path`` remain accepted for compatibility with callers of
    the former recursive helper.
    """
    if owner_model_name is None:
        owner_model_name = _find_metric_owner_model(measure, graph)
    root_key = _metric_node_key(owner_model_name, measure.name)

    safe = _acyclic_safe_set(graph)
    if root_key in safe:
        return None

    on_stack = {root_key}
    order = [root_key]
    frames = [
        (root_key, owner_model_name, measure, iter(_direct_metric_dependencies(measure, graph, owner_model_name)))
    ]

    while frames:
        current_key, current_owner, current_metric, dependencies = frames[-1]
        advanced = False
        for dependency_ref in dependencies:
            resolved = _resolve_metric_node(dependency_ref, graph, current_owner)
            if resolved is None:
                continue
            dep_owner, dep_metric = resolved
            dep_key = _metric_node_key(dep_owner, dep_metric.name)
            if dep_key in safe:
                continue
            if dep_key in on_stack:
                cycle_start = order.index(dep_key)
                return order[cycle_start:] + [dep_key]
            on_stack.add(dep_key)
            order.append(dep_key)
            frames.append(
                (dep_key, dep_owner, dep_metric, iter(_direct_metric_dependencies(dep_metric, graph, dep_owner)))
            )
            advanced = True
            break
        if not advanced:
            frames.pop()
            on_stack.discard(current_key)
            if order and order[-1] == current_key:
                order.pop()
            safe.add(current_key)

    return None


def _collect_metric_models(
    measure: "Metric",
    graph: "SemanticGraph",
    metric_model_name: str | None = None,
    visited: set[str] | None = None,
) -> set[str]:
    """Recursively collect all models required by a metric (including ratio/derived/time_comparison)."""
    from sqlctx.core.dependency_analyzer import _extract_column_reference_parts

    if visited is None:
        visited = set()
    node_key = _metric_node_key(metric_model_name, measure.name)
    if node_key in visited:
        return set()
    visited.add(node_key)

    models: set[str] = set()
    if metric_model_name:
        models.add(metric_model_name)

    def collect_ref(ref: str | None) -> None:
        if not ref or not isinstance(ref, str):
            return
        cleaned = ref.strip()
        if not cleaned:
            return
        resolved = _resolve_metric_node(cleaned, graph, metric_model_name)
        if resolved is not None:
            dep_owner, dep_metric = resolved
            models.update(_collect_metric_models(dep_metric, graph, dep_owner, visited))
            return
        if "." in cleaned:
            candidate_model = cleaned.split(".", 1)[0]
            try:
                graph.get_model(candidate_model)
                models.add(candidate_model)
            except KeyError:
                pass

    def collect_sql_model_refs(sql_text: str | None) -> None:
        if not sql_text or not isinstance(sql_text, str):
            return
        for candidate_model, column in _extract_column_reference_parts(sql_text):
            if not candidate_model or f"{candidate_model}.{column}" in graph.metrics:
                continue
            try:
                graph.get_model(candidate_model)
                models.add(candidate_model)
            except KeyError:
                pass

    if measure.type in ("derived", "ratio", "time_comparison", "cumulative"):
        for dep in _direct_metric_dependencies(measure, graph, metric_model_name):
            collect_ref(dep)
        if measure.type in ("derived", "cumulative"):
            collect_sql_model_refs(measure.sql)
            collect_sql_model_refs(measure.window_expression)
    elif measure.type == "conversion":
        for event_name in (getattr(measure, "base_event", None), getattr(measure, "conversion_event", None)):
            if isinstance(event_name, str) and event_name in graph.models:
                models.add(event_name)
        for step in getattr(measure, "steps", None) or []:
            if isinstance(step, dict):
                step_model = step.get("model") or step.get("event")
                if isinstance(step_model, str) and step_model in graph.models:
                    models.add(step_model)
    elif measure.type in ("retention", "cohort"):
        for event_name in (
            getattr(measure, "cohort_event", None),
            getattr(measure, "return_event", None),
            getattr(measure, "activity_event", None),
        ):
            if isinstance(event_name, str) and event_name in graph.models:
                models.add(event_name)
    elif measure.sql and "." in measure.sql:
        collect_ref(measure.sql)

    return models


def validate_query(metrics: list[str], dimensions: list[str], graph: "SemanticGraph") -> list[str]:
    """Validate a query before execution.

    Args:
        metrics: List of metric references
        dimensions: List of dimension references
        graph: Semantic graph

    Returns:
        List of validation errors (empty if valid)
    """
    errors = []

    def _add_untranslated_dax_error(metric_ref: str, measure: "Metric") -> None:
        if getattr(measure, "has_untranslated_dax", False):
            errors.append(
                f"Metric '{metric_ref}' contains DAX expression but has no SQL translation. "
                "DAX lowering is not available in this build."
            )

    def _add_untranslated_dax_dimension_error(dim_ref: str, dimension) -> None:
        if getattr(dimension, "has_untranslated_dax", False):
            errors.append(
                f"Dimension '{dim_ref}' contains DAX expression but has no SQL translation. "
                "DAX lowering is not available in this build."
            )

    def _add_untranslated_dax_model_error(model_ref: str, model) -> None:
        if getattr(model, "has_untranslated_dax", False):
            errors.append(
                f"Model '{model_ref}' contains DAX table expression but has no SQL/table translation. "
                "DAX table lowering is not available in this build."
            )

    # Validate metric references
    for metric_ref in metrics:
        try:
            resolved_model_name, resolved_measure = graph.resolve_metric_reference(metric_ref)
        except KeyError:
            resolved_model_name = None
            resolved_measure = None

        if resolved_measure is not None:
            if resolved_model_name:
                try:
                    resolved_model = graph.get_model(resolved_model_name)
                except KeyError:
                    resolved_model = None
                if resolved_model is not None:
                    _add_untranslated_dax_model_error(resolved_model_name, resolved_model)
            _add_untranslated_dax_error(metric_ref, resolved_measure)
            continue

        if "." in metric_ref:
            # Direct measure reference
            model_name, measure_name = metric_ref.split(".", 1)
            try:
                model = graph.get_model(model_name)
            except KeyError:
                model = None
            if not model:
                errors.append(f"Model '{model_name}' not found (referenced in '{metric_ref}')")
            else:
                _add_untranslated_dax_model_error(model_name, model)
                measure = model.get_metric(measure_name)
                if not measure:
                    errors.append(
                        f"Metric '{measure_name}' not found in model '{model_name}' (referenced in '{metric_ref}')"
                    )
                else:
                    _add_untranslated_dax_error(metric_ref, measure)
        else:
            # Metric reference
            try:
                measure = graph.get_metric(metric_ref)
                _add_untranslated_dax_error(metric_ref, measure)
            except KeyError:
                errors.append(f"Metric '{metric_ref}' not found")

    # Validate dimension references
    for dim_ref in dimensions:
        # Handle granularity suffix
        granularity = None
        if "__" in dim_ref:
            dim_ref_base, granularity = dim_ref.rsplit("__", 1)
            # Validate granularity
            if granularity not in ["second", "minute", "hour", "day", "week", "month", "quarter", "year"]:
                errors.append(
                    f"Invalid time granularity '{granularity}' in '{dim_ref}'. "
                    f"Must be one of: second, minute, hour, day, week, month, quarter, year"
                )
                granularity = None
            dim_ref = dim_ref_base

        if "." in dim_ref:
            model_name, dim_name = dim_ref.split(".", 1)
            try:
                model = graph.get_model(model_name)
            except KeyError:
                model = None
            if not model:
                errors.append(f"Model '{model_name}' not found (referenced in '{dim_ref}')")
            else:
                _add_untranslated_dax_model_error(model_name, model)
                dimension = model.get_dimension(dim_name)
                # The generator projects local many-to-one foreign keys when
                # explicitly selected, even without a Dimension declaration.
                relationship_key = any(
                    relationship.type == "many_to_one"
                    and not (relationship.sql and ("{from}" in relationship.sql or "{to}" in relationship.sql))
                    and dim_name in relationship.foreign_key_columns
                    for relationship in model.relationships
                )
                if not dimension and not relationship_key:
                    errors.append(
                        f"Dimension '{dim_name}' not found in model '{model_name}' (referenced in '{dim_ref}')"
                    )
                elif dimension:
                    _add_untranslated_dax_dimension_error(dim_ref, dimension)
                if granularity and (dimension or relationship_key):
                    if not dimension or dimension.type != "time":
                        errors.append(f"Cannot apply granularity to non-time dimension '{dim_name}'")
                    elif (
                        dimension.supported_granularities is not None
                        and granularity not in dimension.supported_granularities
                    ):
                        errors.append(f"Invalid time granularity '{granularity}' for dimension '{dim_name}'")
        else:
            errors.append(f"Dimension reference '{dim_ref}' must be in 'model.dimension' format")

    # Check for join paths
    model_names = set()
    for metric_ref in metrics:
        try:
            metric_model_name, measure = graph.resolve_metric_reference(metric_ref)
        except KeyError:
            continue  # Already reported as error above
        if measure is not None:
            model_names.update(_collect_metric_models(measure, graph, metric_model_name))
        elif metric_model_name:
            model_names.add(metric_model_name)

    for dim_ref in dimensions:
        if "__" in dim_ref:
            dim_ref = dim_ref.rsplit("__", 1)[0]
        if "." in dim_ref:
            model_names.add(dim_ref.split(".", 1)[0])

    # Check that all model pairs can be joined
    # Only check models that exist in the graph (errors for missing models already reported above)
    from sqlctx.core.semantic_graph import AmbiguousJoinPathError

    model_list = []
    for model_name in sorted(model_names):
        try:
            graph.get_model(model_name)
        except KeyError:
            continue
        model_list.append(model_name)
    query_model_set = frozenset(model_list)
    anchor = graph.directed_join_anchor(model_list)
    for i, model_a in enumerate(model_list):
        # Two directed branches may share a selected root without either
        # leaf being able to reach the other.
        for model_b in model_list if anchor else model_list[i + 1 :]:
            try:
                graph.find_relationship_path(model_a, model_b, query_models=query_model_set)
            except AmbiguousJoinPathError as exc:
                errors.append(str(exc))
            except (ValueError, KeyError):
                if anchor and model_a != anchor:
                    continue
                # Catch both ValueError (no path) and KeyError (model doesn't exist)
                errors.append(
                    f"No join path found between models '{model_a}' and '{model_b}'. "
                    f"Add relationships to enable joining these models."
                )
                if anchor:
                    return errors

    return errors
