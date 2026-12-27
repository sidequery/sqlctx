"""SQLGlot emission that retains window NULL placement across target sessions."""

from __future__ import annotations

from copy import copy
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    import sqlglot
    from sqlglot import exp

    from sqlctx.core.semantic_graph import SemanticGraph


def render_imported_identifiers(graph: SemanticGraph, dialect: str) -> SemanticGraph:
    """Quote TMDL physical identifiers before a target reader can see them as strings.

    Only unchanged adapter-generated SQL has known identifier syntax. Leave
    user edits, partition queries and other native SQL in their declared dialect.
    """
    if dialect == "duckdb":
        return graph

    target = None
    replacements = {}
    for model in graph.models.values():
        for field in (*model.dimensions, *model.metrics):
            if not field.sql or (field.metadata or {}).get("tmdl_quoted_sql") != field.sql:
                continue
            # Native handoff also calls this helper. Keep ordinary structured
            # queries independent of the Python SQL compiler.
            import sqlglot
            from sqlglot import exp

            if target is None:
                target = sqlglot.Dialect.get_or_raise(dialect)
                if target.IDENTIFIER_START == '"':
                    return graph
            sql = field.sql
            for token in reversed(sqlglot.tokenize(sql, read="duckdb")):
                if token.token_type == sqlglot.TokenType.IDENTIFIER:
                    name = exp.to_identifier(token.text, quoted=True).sql(dialect=target)
                    sql = sql[: token.start] + name + sql[token.end + 1 :]
            if sql != field.sql:
                replacements[id(field)] = field.model_copy(update={"sql": sql})
    if not replacements:
        return graph

    # Retain aliases of the same metric and never edit the live graph.
    rendered = copy(graph)
    rendered.models = graph.models.copy()
    rendered.metrics = {key: replacements.get(id(value), value) for key, value in graph.metrics.items()}
    for key, model in graph.models.items():
        if any(id(field) in replacements for field in (*model.dimensions, *model.metrics)):
            rendered.models[key] = model.model_copy(
                update={
                    "dimensions": [replacements.get(id(dim), dim) for dim in model.dimensions],
                    "metrics": [replacements.get(id(metric), metric) for metric in model.metrics],
                }
            )
    return rendered


def split_instrumentation(sql: str) -> tuple[str, str]:
    """Keep the compiler's final metadata line outside SQL wrappers."""
    body, _, last = sql.rstrip().rpartition("\n")
    if last.startswith("-- sqlctx: "):
        return body, "\n" + last
    return sql, ""


def render_sql(
    expression: exp.Expression,
    *,
    dialect: str | sqlglot.Dialect,
    pin_non_window_order: bool = False,
    **options,
) -> str:
    """Render sort items with explicit NULLS FIRST or NULLS LAST when supported.

    SQLGlot ordinarily drops clauses matching its target's nominal default.
    DuckDB and Snowflake allow a session to change that default. Preserve the
    parsed ordering semantics without changing the keys, their evaluation, or
    RANGE frame arity. This works with both compiled and pure-Python SQLGlot.
    The opaque leaves exist only during final emission; the caller's AST stays
    available for subsequent structural transformations.
    """
    import sqlglot
    from sqlglot import exp

    target = sqlglot.Dialect.get_or_raise(dialect)
    # Compiled SQLGlot exposes the class attribute as a descriptor.
    if target.generator().NULL_ORDERING_SUPPORTED is not True:
        return expression.sql(dialect=dialect, **options)

    if not pin_non_window_order and not any(True for _ in expression.find_all(exp.Window)):
        return expression.sql(dialect=dialect, **options)
    if pin_non_window_order and not any(True for _ in expression.find_all(exp.Ordered)):
        return expression.sql(dialect=dialect, **options)

    rendered_tree = expression.copy()
    for ordered in reversed(list(rendered_tree.find_all(exp.Ordered))):
        parent = ordered.parent
        grandparent = parent.parent if parent is not None else None
        if pin_non_window_order:
            if not isinstance(parent, exp.Order) or isinstance(grandparent, exp.WithinGroup):
                continue
        else:
            if not isinstance(parent, exp.Order) or not isinstance(grandparent, exp.Window):
                continue
        rendered = ordered.sql(dialect=dialect)
        for suffix in (" NULLS FIRST", " NULLS LAST"):
            if rendered.endswith(suffix):
                rendered = rendered[: -len(suffix)]
        rendered += " NULLS FIRST" if ordered.args.get("nulls_first") else " NULLS LAST"
        ordered.replace(exp.Var(this=rendered))
    return rendered_tree.sql(dialect=dialect, **options)


def render_ossie_sql(expression: exp.Expression, *, dialect: str | sqlglot.Dialect, **options) -> str:
    """Render Ossie FILTER counts consistently across supported SQLGlot versions.

    Some older generators put a wildcard or DISTINCT inside CASE when lowering
    FILTER. Normalize only COUNT, whose conditional NULL inputs are ignored;
    aggregates that retain NULL values must keep their own lowering semantics.
    """
    import sqlglot
    from sqlglot import exp

    filters = [node for node in expression.find_all(exp.Filter) if isinstance(node.this, exp.Count)]
    if not filters:
        return render_sql(expression, dialect=dialect, pin_non_window_order=True, **options)
    target = sqlglot.Dialect.get_or_raise(dialect).__class__.__name__.lower()
    tree = expression.copy()
    for filtered in list(tree.find_all(exp.Filter)):
        count = filtered.this
        if not isinstance(count, exp.Count):
            continue
        argument = count.this
        if type(argument) is exp.Star and not any(argument.args.values()):
            count.set("this", exp.Literal.number(1))
            argument = count.this
        if target not in {"snowflake", "bigquery"} or argument is None:
            continue
        # Qualified or modified stars are not equivalent to COUNT(1).
        if argument.find(exp.Star) is not None:
            continue
        predicate = filtered.expression
        if isinstance(predicate, exp.Where):
            predicate = predicate.this
        if predicate is None:
            continue

        def conditional(value: exp.Expression) -> exp.Expression:
            return exp.Case(
                ifs=[exp.If(this=predicate.copy(), true=value.copy())],
                default=exp.Null(),
            )

        if isinstance(argument, exp.Distinct):
            count.set("this", exp.Distinct(expressions=[conditional(value) for value in argument.expressions]))
        else:
            count.set("this", conditional(argument))
        if filtered is tree:
            tree = count.copy()
        else:
            filtered.replace(count.copy())
    return render_sql(tree, dialect=dialect, pin_non_window_order=True, **options)
