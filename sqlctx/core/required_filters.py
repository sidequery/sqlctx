"""Caller filter obligations shared by structured and SQL query entrypoints."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from sqlglot import exp


def has_required_filters(graph) -> bool:
    return any(model.required_filters or model.required_filters_or_groups for model in graph.models.values())


def _parse(expression: str, dialect: str) -> exp.Expression:
    from sqlglot import parse_one
    from sqlglot.errors import SqlglotError

    try:
        return parse_one(expression, dialect=dialect)
    except SqlglotError as error:
        raise ValueError(f"Cannot validate required filters: invalid SQL expression {expression!r}") from error


def _resolve_model(graph, name: str) -> tuple[str, Any] | None:
    """Resolve a model or role alias case-insensitively."""
    if getattr(graph, "_adjacency_dirty", False):
        graph.build_adjacency()
    try:
        return name, graph.get_model(name)
    except KeyError:
        pass
    lowered = name.lower()
    for model_name, model in graph.models.items():
        if model_name.lower() == lowered:
            return model_name, model
    for role_name, canonical_name in getattr(graph, "_role_models", {}).items():
        if role_name.lower() == lowered and canonical_name in graph.models:
            return role_name, graph.models[canonical_name]
    return None


def _find_field_case_insensitive(items: list[Any], name: str) -> Any | None:
    for item in items:
        if item.name == name:
            return item
    lowered = name.lower()
    for item in items:
        if item.name.lower() == lowered:
            return item
    return None


def _field(graph, model_name: str, name: str) -> str:
    resolved = _resolve_model(graph, model_name)
    canonical_model = resolved[0] if resolved is not None else model_name
    model = resolved[1] if resolved is not None else None
    canonical_field = name
    if model is not None:
        exact = _find_field_case_insensitive(model.dimensions, name) or _find_field_case_insensitive(
            model.metrics, name
        )
        if exact is not None:
            canonical_field = exact.name
        elif "__" in name:
            # Only strip a grain when it actually identifies a declared time dimension.
            base = name.rsplit("__", 1)[0]
            dimension = _find_field_case_insensitive(model.dimensions, base)
            if dimension is not None and dimension.type == "time":
                canonical_field = dimension.name
    return f"{canonical_model.lower()}.{canonical_field.lower()}"


def _references(graph, expression, models, aliases=None) -> set[str]:
    """Bind outer columns only; subquery columns belong to a separate query."""
    from sqlglot import exp

    references = set()
    aliases_ci = {alias.lower(): target for alias, target in (aliases or {}).items()}
    for node in expression.walk(prune=lambda node: isinstance(node, (exp.Select, exp.Subquery))):
        if not isinstance(node, exp.Column):
            continue
        owner = aliases_ci.get(node.table.lower(), node.table) if node.table else ""
        if owner and _resolve_model(graph, owner) is None and owner.lower().endswith("_cte"):
            owner = owner[:-4]
        if not owner:
            candidates = []
            for name in models:
                resolved = _resolve_model(graph, name)
                if resolved is None:
                    continue
                canonical_name, model = resolved
                field_key = _field(graph, canonical_name, node.name).split(".", 1)[1]
                if _find_field_case_insensitive(model.dimensions, field_key) or _find_field_case_insensitive(
                    model.metrics, node.name
                ):
                    candidates.append(canonical_name)
            if len(candidates) != 1:
                continue
            owner = candidates[0]
        resolved = _resolve_model(graph, owner)
        if resolved is not None:
            references.add(_field(graph, resolved[0], node.name))
    return references


def _filter_conjunct_references(graph, expression, models, aliases=None) -> set[str]:
    """Extract fields constrained on EVERY path of a boolean predicate.

    Top-level AND conjuncts union their referenced fields, while OR branches
    intersect them (and NOT applies De Morgan's law), preventing tautologies
    such as ``1=1 OR event_date >= '2024-01-01'`` from satisfying required
    filters.
    """
    from sqlglot import exp

    while isinstance(expression, exp.Paren):
        expression = expression.this
    if isinstance(expression, exp.And):
        return _filter_conjunct_references(graph, expression.this, models, aliases) | _filter_conjunct_references(
            graph, expression.expression, models, aliases
        )
    if isinstance(expression, exp.Or):
        return _filter_conjunct_references(graph, expression.this, models, aliases) & _filter_conjunct_references(
            graph, expression.expression, models, aliases
        )
    if isinstance(expression, exp.Not):
        inner = expression.this
        while isinstance(inner, exp.Paren):
            inner = inner.this
        if isinstance(inner, exp.And):
            return _filter_conjunct_references(graph, inner.this, models, aliases) & _filter_conjunct_references(
                graph, inner.expression, models, aliases
            )
        if isinstance(inner, exp.Or):
            return _filter_conjunct_references(graph, inner.this, models, aliases) | _filter_conjunct_references(
                graph, inner.expression, models, aliases
            )
    return _references(graph, expression, models, aliases)


def _enforce(graph, models, filtered, grouped):
    for name in sorted(models):
        resolved = _resolve_model(graph, name)
        if resolved is None:
            continue
        canonical_name, model = resolved
        for field in model.required_filters:
            reference_key = _field(graph, canonical_name, field)
            if reference_key not in filtered:
                raise ValueError(f"a query on {canonical_name} must filter {canonical_name}.{field}")
        for field in model.required_filters_or_groups:
            reference_key = _field(graph, canonical_name, field)
            if reference_key not in filtered | grouped:
                raise ValueError(f"a query on {canonical_name} must filter or group by {canonical_name}.{field}")


def validate_required_filters(
    graph,
    *,
    metrics=(),
    dimensions=(),
    filters=(),
    segments=(),
    ungrouped=False,
    base_model=None,
    parameters=None,
    dialect="duckdb",
):
    """Check resolved caller filters before selecting a compiler engine."""
    if not has_required_filters(graph):
        return
    from sqlctx.core.parameter import ParameterSet
    from sqlctx.sql.generator import SQLGenerator

    generator = SQLGenerator(graph, dialect=dialect, base_model=base_model)
    parameter_set = ParameterSet(graph.parameters, parameters, dialect=dialect)
    # Never execute Jinja control/expression tags over untrusted caller filters.
    predicates = [parameter_set.interpolate(predicate, allow_templates=False) for predicate in filters or []]
    predicates += generator._resolve_segments(segments or [], interpolate=parameter_set.interpolate)
    models = generator._participating_models(
        generator._find_required_models(list(metrics or []), list(dimensions or []), predicates)
    )
    filtered = set()
    for predicate in predicates:
        filtered.update(_filter_conjunct_references(graph, _parse(predicate, dialect), models))
    grouped = set()
    if not ungrouped:
        for reference in dimensions or []:
            grouped.update(_references(graph, _parse(reference, dialect), models))
    _enforce(graph, models, filtered, grouped)


def validate_required_filters_sql(graph, sql, *, dialect="duckdb"):
    """Check each SQL read scope independently, before Rust or Python rewriting.

    WHERE predicates and explicit GROUP BY expressions satisfy obligations. Outer
    filters on an already aggregated subquery do not constrain its source read.
    """
    if not has_required_filters(graph):
        return
    from sqlglot import exp
    from sqlglot.optimizer.scope import traverse_scope

    from sqlctx.sql.generator import SQLGenerator
    from sqlctx.sql.native_rewrite import MEASURE_TABLE_FUNCTIONS

    parsed = _parse(sql, dialect)
    for table in parsed.find_all(exp.Table):
        if isinstance(table.this, exp.Anonymous) and table.this.name.lower() in MEASURE_TABLE_FUNCTIONS:
            raise ValueError(
                f"Required model filters require standard semantic SQL; {table.this.name}() is unsupported"
            )
    graph_metrics_ci = {name.lower(): name for name in graph.metrics}
    for scope in traverse_scope(parsed):
        select = scope.expression
        if not isinstance(select, exp.Select):
            continue
        aliases: dict[str, str] = {}
        for alias, source in scope.sources.items():
            if isinstance(source, exp.Table):
                resolved = _resolve_model(graph, source.name)
                if resolved is not None:
                    aliases[alias] = resolved[0]
        models = list(dict.fromkeys(aliases.values()))
        references = set()
        for column in scope.columns:
            references.update(_references(graph, column, models, aliases))
        metrics = []
        dimensions = []
        for ref in references:
            owner_key, field_key = ref.split(".", 1)
            resolved = _resolve_model(graph, owner_key)
            if resolved is not None:
                canonical_owner, model = resolved
                metric_obj = _find_field_case_insensitive(model.metrics, field_key)
                if metric_obj is not None:
                    metrics.append(f"{canonical_owner}.{metric_obj.name}")
                else:
                    dim_obj = _find_field_case_insensitive(model.dimensions, field_key)
                    dimensions.append(f"{canonical_owner}.{dim_obj.name if dim_obj is not None else field_key}")
        for column in scope.columns:
            reference = f"{column.table}.{column.name}" if column.table else column.name
            gm_name = graph_metrics_ci.get(reference.lower())
            if gm_name is not None:
                metrics.append(gm_name)
        generator = SQLGenerator(graph, dialect=dialect)
        models = generator._participating_models([*models, *generator._find_required_models(metrics, dimensions)])
        where = select.args.get("where")
        filtered = _filter_conjunct_references(graph, where.this, models, aliases) if where else set()
        grouped = set()
        group = select.args.get("group")
        if group:
            selected_aliases = {
                item.alias.lower(): item.this for item in select.expressions if isinstance(item, exp.Alias)
            }
            for expression in group.expressions:
                resolved_expr = expression
                if isinstance(expression, exp.Literal) and expression.is_int:
                    index = int(expression.this) - 1
                    if 0 <= index < len(select.expressions):
                        candidate = select.expressions[index]
                        resolved_expr = candidate.this if isinstance(candidate, exp.Alias) else candidate
                        if resolved_expr.find(exp.AggFunc) is not None:
                            continue
                elif isinstance(expression, exp.Column) and not expression.table:
                    # Input table columns take precedence over SELECT output aliases
                    # in GROUP BY; only resolve an alias when no model column matches
                    # and never accept an aggregated alias expression as a group key.
                    direct_refs = _references(graph, expression, models, aliases)
                    if direct_refs:
                        grouped.update(direct_refs)
                        continue
                    aliased = selected_aliases.get(expression.name.lower())
                    if aliased is not None:
                        if aliased.find(exp.AggFunc) is not None:
                            continue
                        resolved_expr = aliased
                grouped.update(_references(graph, resolved_expr, models, aliases))
        _enforce(graph, models, filtered, grouped)
