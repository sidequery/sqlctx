"""Apply an AGGREGATE call's FILTER, DISTINCT and ORDER BY to a measure's source rows."""

from __future__ import annotations

from collections.abc import Callable

from sqlglot import exp

from sqlctx.sql.aggregation_detection import expression_has_aggregate
from sqlctx.sql.native_rewrite import YardstickBindingError


def bind_source_columns(
    expression: exp.Expression, qualifiers: set[str], resolve: Callable[[exp.Column], exp.Expression]
) -> exp.Expression:
    """Resolve a measure view's columns while nested queries and lambdas keep their own names.

    ``qualifiers`` holds the lowercase names that refer to the view. An unqualified
    name inside a subquery is local if its FROM clause provides it, or might.
    """
    root = exp.Paren(this=expression.copy())

    def relation_columns(relation: exp.Expression) -> set[str] | None:
        columns = relation.alias_column_names
        if not columns and isinstance(relation, exp.Subquery) and isinstance(relation.this, exp.Query):
            columns = relation.this.named_selects
        if not columns and isinstance(relation, exp.Table):
            columns = cte_columns.get(relation.name.lower(), [])
        return {column.lower() for column in columns} if columns and "*" not in columns else None

    cte_columns: dict[str, list[str]] = {}
    for cte in root.find_all(exp.CTE):
        cte_columns[cte.alias.lower()] = (
            cte.args["alias"].columns
            and [column.name for column in cte.args["alias"].columns]
            or cte.this.named_selects
        )

    pending: list[tuple[exp.Expression, frozenset[str], frozenset[str], bool]] = [
        (root, frozenset(), frozenset(), False)
    ]
    while pending:
        node, relations, names, unknown = pending.pop()
        if isinstance(node, exp.Select):
            sources = [node.args["from_"].this] if node.args.get("from_") else []
            sources += [join.this for join in node.args.get("joins") or []]
            for source in sources:
                relations |= {source.alias_or_name.lower()}
                columns = relation_columns(source)
                unknown = unknown or columns is None
                names |= columns or set()
        elif isinstance(node, exp.Lambda):
            names |= {parameter.name.lower() for parameter in node.expressions}
        if isinstance(node, exp.Column):
            table = node.table.lower()
            if table:
                local = table in relations or table not in qualifiers
            else:
                local = node.name.lower() in names or unknown
            if not local:
                node.replace(resolve(node))
            continue
        pending.extend((child, relations, names, unknown) for child in node.iter_expressions())
    return root.this


def decorate_aggregates(expression: exp.Expression, *, distinct: bool, order: list[exp.Expression]) -> exp.Expression:
    """Put DISTINCT and ORDER BY inside every aggregate of a measure formula.

    The call's ordering comes first. The declaration's own ordering breaks ties.
    """
    if not distinct and not order:
        return expression
    root = exp.Paren(this=expression.copy())

    def decorate(argument: exp.Expression) -> exp.Expression:
        declared_order: list[exp.Expression] = []
        if isinstance(argument, exp.Order):
            declared_order, argument = argument.expressions, argument.this
        if distinct and not isinstance(argument, exp.Distinct):
            argument = exp.Distinct(expressions=[argument])
        ordering = [*(item.copy() for item in order), *declared_order]
        return exp.Order(this=argument, expressions=ordering) if ordering else argument

    aggregates = [
        node
        for node in root.find_all(exp.AggFunc, exp.Anonymous, exp.List)
        if node.find_ancestor(exp.Query) is None
        and (isinstance(node, exp.AggFunc) or (expression_has_aggregate(node) and not node.find(exp.AggFunc)))
    ]
    for aggregate in aggregates:
        if isinstance(aggregate.parent, (exp.Window, exp.WithinGroup)):
            raise YardstickBindingError("DISTINCT and ORDER BY cannot decorate a window or ordered-set measure")
        if isinstance(aggregate, (exp.Anonymous, exp.List)):
            if aggregate.expressions:
                first, *rest = aggregate.expressions
                if rest and order:
                    raise YardstickBindingError(
                        f"ORDER BY cannot decorate {aggregate.sql_name()}() with several arguments"
                    )
                aggregate.set("expressions", [decorate(first), *rest])
        elif isinstance(aggregate.this, exp.Expression) and not isinstance(aggregate.this, exp.Star):
            aggregate.set("this", decorate(aggregate.this))
    return root.this
