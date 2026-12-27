"""Automatic dependency detection from SQL expressions."""

import re

_QUALIFIED_METRIC_REF_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_$]*\.[A-Za-z_][A-Za-z0-9_]*$")


def extract_column_references(sql_expr: str) -> set[str]:
    """Extract all column references from a SQL expression.

    Returns set of column names (without table prefixes).
    """
    return {name for _, name in _extract_column_reference_parts(sql_expr)}


def _extract_column_reference_parts(sql_expr: str) -> list[tuple[str | None, str]]:
    """Extract column references as optional table/model qualifier plus column name."""
    from sqlctx.runtime import native_authoring

    if native_authoring():
        from sqlctx_rs import metric_column_references

        return metric_column_references(sql_expr)

    import sqlglot
    from sqlglot import expressions as exp

    try:
        parsed = sqlglot.parse_one(sql_expr, read="duckdb")
    except Exception:
        return []

    columns = []
    for col in parsed.find_all(exp.Column):
        columns.append((col.table or None, col.name))

    return columns


def extract_metric_dependencies(metric_obj, graph=None, model_context=None) -> set[str]:
    """Auto-detect which measures/metrics a metric depends on.

    Parses SQL expressions to find referenced columns/metrics.
    Uses semantic graph to resolve ambiguous references when available.

    Args:
        metric_obj: Metric object
        graph: Optional SemanticGraph for resolving references
        model_context: Optional model name to prefer when resolving ambiguous references

    Returns:
        Set of dependency names (measures or metrics in model.measure format).
    """
    deps = set()

    # Opaque complete expression (e.g. imported Cube/Tesseract number_agg/time/
    # string/boolean measures). The sql is preserved verbatim and must NOT be
    # parsed for metric references - bare column names like ``status`` are real
    # columns, not dependencies.
    if getattr(metric_obj, "sql_is_complete", False):
        return deps

    # Ratio metric - depends on numerator and denominator
    if metric_obj.type == "ratio":
        if metric_obj.numerator:
            deps.add(metric_obj.numerator)
        if metric_obj.denominator:
            deps.add(metric_obj.denominator)

    # Derived metric (or untyped metric with sql expression) - parse sql to find references
    elif (metric_obj.type == "derived" or (not metric_obj.type and not metric_obj.agg)) and metric_obj.sql:
        # Special case: if sql is a simple qualified reference (model.metric), treat it as a
        # direct dependency. Validate identifier shape so float literals like "0.5" or "3.14"
        # are never misclassified as qualified metric references.
        stripped_sql = metric_obj.sql.strip()
        if _QUALIFIED_METRIC_REF_RE.fullmatch(stripped_sql):
            deps.add(stripped_sql)
            return deps

        # Check if this is an expression metric with inline aggregations
        # (e.g., SUM(x) / SUM(y), COUNT(DISTINCT col) * 1.0).
        # Derived expressions may mix raw inputs and genuine metric references.
        # Use the shared detector so behavior is consistent across parser call sites.
        from sqlctx.sql.aggregation_detection import sql_has_aggregate

        inline = sql_has_aggregate(metric_obj.sql)
        if inline and not metric_obj.type:
            # Untyped inline aggregates are complete expressions.
            return deps

        # Use graph to resolve references if available
        if graph:
            for qualifier, ref in _extract_column_reference_parts(metric_obj.sql):
                if qualifier:
                    qualified_ref = f"{qualifier}.{ref}"
                    resolved = False
                    try:
                        model = graph.get_model(qualifier)
                        if model and model.get_metric(ref):
                            deps.add(qualified_ref)
                            resolved = True
                    except (KeyError, AttributeError):
                        pass

                    if not resolved:
                        try:
                            if graph.get_metric(qualified_ref):
                                deps.add(qualified_ref)
                                resolved = True
                        except KeyError:
                            pass

                    # Never fall back to unrelated models or unqualified graph metrics
                    # when the expression explicitly qualified a model/alias.
                    if not resolved and not inline:
                        deps.add(qualified_ref)
                    continue

                # Bare dependencies prefer the owning model, as promised by
                # model_context. A same-named graph metric must not redirect
                # either compilation or source-policy discovery.
                if model_context:
                    try:
                        model = graph.get_model(model_context)
                        if model and model.get_metric(ref):
                            deps.add(f"{model_context}.{ref}")
                            continue
                    except (KeyError, AttributeError):
                        pass

                resolved = False
                # Top-level graph metrics.
                try:
                    if graph.get_metric(ref):
                        deps.add(ref)
                        resolved = True
                        continue
                except KeyError:
                    pass

                # Search all models for this unqualified measure name (fallback)
                if not resolved:
                    for model_name, model in graph.models.items():
                        try:
                            if model.get_metric(ref):
                                deps.add(f"{model_name}.{ref}")
                                resolved = True
                                break
                        except (KeyError, AttributeError):
                            pass

                # If not resolved, keep as-is (might be a metric not yet added)
                if not resolved and not inline:
                    deps.add(ref)
        else:
            # Without graph, preserve any explicit qualifier so callers (such as
            # pre-aggregation matchers) can tell cross-model references apart.
            for qualifier, ref in _extract_column_reference_parts(metric_obj.sql):
                deps.add(f"{qualifier}.{ref}" if qualifier else ref)

    # Cumulative metric - depends on its base metric (skip raw-column sql when agg is set)
    elif metric_obj.type == "cumulative":
        if metric_obj.base_metric:
            deps.add(metric_obj.base_metric)
        elif metric_obj.sql and not metric_obj.agg:
            deps.add(metric_obj.sql)

    # Time comparison - depends on base metric
    elif metric_obj.type == "time_comparison" and metric_obj.base_metric:
        deps.add(metric_obj.base_metric)

    return deps


def extract_dimension_dependencies(dimension_obj) -> set[str]:
    """Extract dimension dependencies from SQL expression.

    Returns set of column names referenced in dimension's sql field.
    """
    if not dimension_obj.sql:
        # If no SQL expr, just the dimension name itself
        return {dimension_obj.name}

    return extract_column_references(dimension_obj.sql)
