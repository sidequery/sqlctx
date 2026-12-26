"""Evaluate AGGREGATE(...) OVER (...) from the source rows behind each window frame."""

from __future__ import annotations

from copy import copy
from dataclasses import replace
from typing import TYPE_CHECKING

from sqlglot import exp

from sqlctx.sql.aggregation_detection import expression_has_aggregate
from sqlctx.sql.native_rewrite import YardstickBindingError
from sqlctx.sql.parsing import parse_fragment
from sqlctx.sql.yardstick_lineage import overlay_models
from sqlctx.sql.yardstick_visibility import materialize_facts

if TYPE_CHECKING:
    from sqlctx.core.model import Model
    from sqlctx.core.semantic_graph import SemanticGraph
    from sqlctx.sql.query_rewriter import QueryRewriter

_FRAMES = "__ys_frames"


def _identify_source_rows(graph: SemanticGraph, model_names: set[str]) -> SemanticGraph:
    """Give every measure view a fact ID and a per-row list of contributing facts.

    Grouped and computed views already carry both. A view of plain columns has
    one source row per visible row.
    """
    models: dict[str, Model] = {}
    for name in model_names:
        model = graph.models[name]
        metadata = dict((model.metadata or {})["yardstick"])
        if metadata.get("visible_source_sql"):
            continue
        source = f"({model.sql})" if model.sql else model.table
        facts = f"SELECT ROW_NUMBER() OVER () AS __ys_fact_id, * FROM {source}"
        metadata.update(
            fact_source_sql=facts,
            visible_source_sql=(
                f"SELECT * EXCLUDE (__ys_fact_id), [__ys_fact_id] AS __ys_visible_facts FROM ({facts}) AS __ys_input"
            ),
            fact_id="__ys_fact_id",
            visible_facts="__ys_visible_facts",
        )
        models[name] = model.model_copy(update={"metadata": {**model.metadata, "yardstick": metadata}})
    return overlay_models(graph, models)


def rewrite_window_select(
    rewriter: QueryRewriter,
    select: exp.Select,
    call_map: dict,
    placeholder_names: set[str],
    source_models: dict[str, str],
) -> exp.Select:
    """Compute frames as lists of fact IDs, then recompute each measure over its frame.

    The inner query keeps the caller's rows, groups and window specifications.
    Recomputing from distinct facts keeps ratios exact and join fanout harmless.
    """
    if rewriter.dialect != "duckdb":
        raise YardstickBindingError("AGGREGATE(...) OVER (...) is only supported on DuckDB")

    single_source = len(source_models) == 1 and rewriter._has_single_source_relation(select)
    default_alias = next(iter(source_models)) if single_source else None
    select = rewriter._inject_implicit_yardstick_measure_calls(
        select, source_models, default_alias, single_source, call_map, placeholder_names
    )
    windows = {name for name, call in call_map.items() if call.window_sql is not None}

    def placeholders(expression: exp.Expression, names: set[str]) -> list[exp.Column]:
        return [
            column
            for column in rewriter._columns_without_nested_scopes(expression)
            if not column.table and column.name in names
        ]

    for clause in ("where", "group", "having"):
        if (expression := select.args.get(clause)) and placeholders(expression, windows):
            raise YardstickBindingError(f"AGGREGATE(...) OVER (...) is not allowed in {clause.upper()}")

    owners = {name: rewriter._resolve_yardstick_measure_call(call_map[name].argument_sql, source_models)
              for name in {column.name for column in placeholders(select, windows)}}  # fmt: skip
    for _, model_name, measure_name in owners.values():
        if not rewriter._is_yardstick_model(model_name):
            raise YardstickBindingError(
                f"AGGREGATE({measure_name}) OVER (...) requires a view declared with AS MEASURE. "
                "Compute the metric in a subquery and apply the window to its result."
            )

    lowering = copy(rewriter)
    lowering.graph = _identify_source_rows(rewriter.graph, {name for _, name, _ in owners.values()})
    lowering._defer_fact_materialization = True

    def is_source_column(name: str) -> bool:
        return not rewriter._yardstick_alias_is_free(name, select, source_models, single_source)

    select = rewriter._expand_yardstick_stars(select, source_models, default_alias, rewriter._yardstick_source_columns)
    aliases: dict[str, exp.Expression] = {}

    def inline_aliases(expression: exp.Expression) -> exp.Expression:
        def inline(node: exp.Expression) -> exp.Expression:
            if isinstance(node, exp.Column) and not node.table and not is_source_column(node.name):
                if (value := aliases.get(node.name.lower())) is not None:
                    return exp.Paren(this=value.copy())
            return node

        return expression.transform(inline)

    projections: list[tuple[str, exp.Expression]] = []
    for projection in select.expressions:
        if projection.is_star:
            raise YardstickBindingError("Select explicit fields alongside AGGREGATE(...) OVER (...)")
        value = inline_aliases(projection.unalias())
        name = projection.alias_or_name
        if name in owners:
            name = owners[name][2]
        projections.append((name or value.sql(dialect="duckdb"), value))
        if projection.alias:
            aliases[projection.alias.lower()] = value

    if group := select.args.get("group"):

        def resolve_group(node: exp.Expression) -> exp.Expression:
            if isinstance(node, (exp.Group, exp.Rollup, exp.Cube, exp.GroupingSets, exp.Tuple, exp.Paren)):
                return node
            if node.is_int and 1 <= int(node.name) <= len(projections):
                return projections[int(node.name) - 1][1].copy()
            if isinstance(node, exp.Column) and not node.table and not is_source_column(node.name):
                return aliases.get(node.name.lower(), node).copy()
            return node.copy()

        group.transform(resolve_group, copy=False)

    captured: dict[str, str] = {}
    inner_projections: list[exp.Expression] = []

    def capture(expression: exp.Expression) -> exp.Expression:
        """Read a caller expression from the inner query, leaving window calls in place."""
        if isinstance(expression, (exp.Literal, exp.Null, exp.Boolean)):
            return expression.copy()
        if isinstance(expression, exp.Column) and expression.name in owners and not expression.table:
            return expression.copy()
        if not placeholders(expression, windows):
            key = expression.sql(dialect="duckdb")
            if key not in captured:
                captured[key] = f"__ys_value_{len(captured)}"
                inner_projections.append(exp.alias_(expression.copy(), captured[key]))
            return exp.column(captured[key], table=_FRAMES)
        if isinstance(expression, (exp.Window, exp.AggFunc, exp.Lambda)):
            raise YardstickBindingError(
                "AGGREGATE(...) OVER (...) cannot be nested in another aggregate, window or lambda. "
                "Compute it in a subquery first."
            )
        result = expression.copy()
        for original, child in zip(list(expression.iter_expressions()), list(result.iter_expressions()), strict=True):
            if isinstance(original, (exp.Condition, exp.If)):
                child.replace(capture(original))
        return result

    outer = exp.Select(expressions=[exp.alias_(capture(value), name, quoted=True) for name, value in projections])
    output_names = {name.lower() for name, _ in projections}
    if order := select.args.get("order"):
        order = order.copy()
        for item in order.expressions:
            key = item.this
            if key.is_int or (isinstance(key, exp.Column) and not key.table and key.name.lower() in output_names):
                continue
            item.set("this", capture(inline_aliases(key)))
        outer.set("order", order)
    if qualify := select.args.get("qualify"):
        outer.set("where", exp.Where(this=capture(inline_aliases(qualify.this))))
    if distinct := select.args.get("distinct"):
        distinct = distinct.copy()
        if on := distinct.args.get("on"):
            on.set("expressions", [capture(inline_aliases(item)) for item in on.expressions])
        outer.set("distinct", distinct)
    for clause in ("limit", "offset"):
        if expression := select.args.get(clause):
            outer.set(clause, expression.copy())

    grouped = bool(select.args.get("group") or select.args.get("having")) or any(
        placeholders(item, placeholder_names)
        or (expression_has_aggregate(item) and not isinstance(item.unalias(), exp.Window))
        for item in inner_projections
    )
    evaluations: dict[str, exp.Expression] = {}
    for index, placeholder in enumerate(sorted(owners)):
        call = call_map[placeholder]
        model_alias, model_name, measure_name = owners[placeholder]
        metadata = lowering.graph.get_model(model_name).metadata["yardstick"]
        if call.order_sql is not None and select.args.get("joins"):
            raise YardstickBindingError(
                "ORDER BY inside AGGREGATE(...) OVER (...) is not supported for joined sources "
                "outside the sqlctx DuckDB extension"
            )
        contexts = [
            part.upper() for text in call.modifiers for part in rewriter._split_compound_yardstick_modifier(text)
        ]
        if set(contexts) - {"ALL", "VISIBLE"} or len(contexts) > 1:
            raise YardstickBindingError(
                "AGGREGATE(...) OVER (...) only supports AT (ALL) or AT (VISIBLE) outside the sqlctx DuckDB extension"
            )
        fact_id = exp.column(metadata["fact_id"], table="_inner").sql(dialect="duckdb")
        if contexts == ["ALL"]:
            # ALL clears the frame and the call's FILTER, but not the rows the
            # view itself selects.
            members = f"SELECT UNNEST({metadata['visible_facts']}) FROM ({metadata['visible_source_sql']}) AS __ys_all"
        else:
            facts: exp.Expression = exp.column(metadata["visible_facts"], table=model_alias)
            window = inline_aliases(parse_fragment(f"SUM(1) OVER {call.window_sql}", "duckdb"))
            window_filter: exp.Expression | None = None
            row_filter: exp.Expression | None = None
            if call.filter_sql is not None:
                condition = inline_aliases(parse_fragment(call.filter_sql, "duckdb"))
                has_agg_filter = expression_has_aggregate(condition) or bool(placeholders(condition, placeholder_names))
                if has_agg_filter and not grouped:
                    raise YardstickBindingError("AGGREGATE FILTER conditions cannot contain aggregate functions")
                if grouped and not has_agg_filter:
                    row_filter = condition
                else:
                    window_filter = condition
            if grouped:
                inner_agg: exp.Expression = exp.ArrayAgg(this=facts)
                if row_filter is not None:
                    inner_agg = exp.Filter(this=inner_agg, expression=exp.Where(this=row_filter))
                    facts = exp.Coalesce(
                        this=exp.func("flatten", inner_agg),
                        expressions=[exp.Array(expressions=[])],
                    )
                else:
                    facts = exp.func("flatten", inner_agg)
            collected: exp.Expression = exp.ArrayAgg(this=facts)
            if window_filter is not None:
                collected = exp.Filter(this=collected, expression=exp.Where(this=window_filter))
            window.set("this", collected)
            frame = f"__ys_frame_{index}"
            inner_projections.append(exp.alias_(exp.func("flatten", window), frame))
            members = f"SELECT UNNEST({_FRAMES}.{frame})"
        evaluation = lowering._build_yardstick_measure_sql(
            model_alias=model_alias,
            model_name=model_name,
            measure_name=measure_name,
            modifiers=[],
            include_visible_default=False,
            source_models=source_models,
            group_expressions=[],
            projection_aliases={},
            outer_where=None,
            default_alias=default_alias,
            single_model_scope=single_source,
            visiting=set(),
            decoration=replace(call, filter_sql=None, window_sql=None),
            facts_predicate=f"{fact_id} IN ({members})",
        )
        evaluations[placeholder] = parse_fragment(evaluation, "duckdb")

    inner = exp.Select(expressions=inner_projections or [exp.alias_(exp.Literal.number(1), "__ys_row")])
    for clause in ("from_", "joins", "where", "group", "having", "windows"):
        if expression := select.args.get(clause):
            inner.set(
                clause,
                [item.copy() for item in expression] if isinstance(expression, list) else expression.copy(),
            )
    if placeholders(inner, placeholder_names):
        inner = lowering._rewrite_yardstick_select_scope(inner, call_map, placeholder_names)
    else:
        inner = lowering._rewrite_source_model_relations(inner)

    def evaluate(node: exp.Expression) -> exp.Expression:
        if isinstance(node, exp.Column) and not node.table and node.name in evaluations:
            return evaluations[node.name].copy()
        return node

    outer = outer.transform(evaluate).from_(inner.subquery(_FRAMES))
    if ctes := select.args.get("with_"):
        outer.set("with_", ctes.copy())
    materialize_facts(outer, [lowering.graph.get_model(name) for name in dict.fromkeys(source_models.values())])
    return outer
