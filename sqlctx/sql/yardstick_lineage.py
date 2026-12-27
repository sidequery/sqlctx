"""Evaluate measures declared inline or read through CTEs, subqueries and PIVOT."""

from __future__ import annotations

from collections.abc import Collection
from copy import copy
from typing import TYPE_CHECKING

import sqlglot
from sqlglot import exp
from sqlglot.tokens import Token, TokenType

from sqlctx.adapters.yardstick import YardstickAdapter
from sqlctx.sql.aggregation_detection import expression_has_aggregate
from sqlctx.sql.cte_references import is_cte_reference, mark_cte_references, rename_references
from sqlctx.sql.native_rewrite import YardstickBindingError
from sqlctx.sql.parsing import parse_fragment
from sqlctx.sql.yardstick_decorations import bind_source_columns
from sqlctx.sql.yardstick_visibility import has_volatile_function

if TYPE_CHECKING:
    from sqlctx.core.metric import Metric
    from sqlctx.core.model import Model
    from sqlctx.core.semantic_graph import SemanticGraph
    from sqlctx.sql.query_rewriter import QueryRewriter


def overlay_models(graph: SemanticGraph, models: dict[str, Model]) -> SemanticGraph:
    """Return a graph view with extra models, leaving the caller's graph unchanged."""
    overlay = copy(graph)
    overlay.models = {**graph.models, **models}
    return overlay


_INLINE = "inline"


def declare_inline(name: str, declaration: str, dialect: str, cte_renames: dict[str, str] | None = None) -> Model:
    model = _declare(name, declaration, dialect, cte_renames)
    model.metadata["yardstick"][_INLINE] = True
    return model


def _declare(name: str, declaration: str, dialect: str, cte_renames: dict[str, str] | None = None) -> Model:
    adapter = YardstickAdapter(dialect=dialect)
    create = adapter._parse_statements(f"CREATE VIEW {name} AS {declaration}")[0]
    if not isinstance(create, exp.Create) or not isinstance(create.expression, exp.Select):
        raise YardstickBindingError("AS MEASURE requires a single SELECT")
    if not create.expression.args.get("from_"):
        raise YardstickBindingError("AS MEASURE requires a FROM clause")
    if cte_renames:
        rename_references(mark_cte_references(create.expression, cte_renames), cte_renames)
    model = adapter._model_from_create_view(create, create.expression)
    if model is None:
        raise YardstickBindingError("Could not read the AS MEASURE declaration")
    return model


_NON_MEASURE_NAME_TOKENS = frozenset(
    {
        TokenType.COMMA,
        TokenType.L_PAREN,
        TokenType.R_PAREN,
        TokenType.SEMICOLON,
        TokenType.FROM,
        TokenType.WHERE,
        TokenType.GROUP_BY,
        TokenType.HAVING,
        TokenType.ORDER_BY,
        TokenType.LIMIT,
        TokenType.OFFSET,
        TokenType.UNION,
        TokenType.EXCEPT,
        TokenType.INTERSECT,
        TokenType.STRING,
        TokenType.NUMBER,
        TokenType.DOT,
        TokenType.STAR,
        TokenType.ALIAS,
    }
)


def _is_measure_name_token(token: Token) -> bool:
    if token.token_type in (TokenType.VAR, TokenType.IDENTIFIER):
        return True
    if token.token_type in _NON_MEASURE_NAME_TOKENS:
        return False
    return (
        bool(token.text) and (token.text[0].isalpha() or token.text[0] == "_") and token.text.replace("_", "").isalnum()
    )


def extract_inline_declarations(sql: str, dialect: str) -> tuple[str, dict[str, str]]:
    """Replace each query that declares AS MEASURE with a reference to a temporary measure view.

    Return the new SQL and each view's declaration.
    """
    declarations: dict[str, str] = {}
    while True:
        tokens = sqlglot.tokenize(sql, read=dialect)
        marker = next(
            (
                index + 1
                for index, (token, keyword) in enumerate(zip(tokens, tokens[1:]))
                if token.token_type == TokenType.ALIAS
                and keyword.token_type == TokenType.VAR
                and keyword.text.upper() == "MEASURE"
                and index + 2 < len(tokens)
                and _is_measure_name_token(tokens[index + 2])
            ),
            None,
        )
        if marker is None:
            return sql, declarations
        # The declaration is the innermost parenthesized query around the marker.
        depth, start = 0, marker
        while start >= 0:
            kind = tokens[start].token_type
            if kind == TokenType.R_PAREN:
                depth += 1
            elif kind == TokenType.L_PAREN:
                if depth == 0:
                    break
                depth -= 1
            start -= 1
        name = f"__ys_inline_{len(declarations)}"
        if start < 0:
            # The declaration defines the groups. Its ordering and limit apply to them.
            tail = _closing_keyword(tokens, marker, _AFTER_SELECT)
            end = tokens[tail].start if tail is not None else len(sql)
            declaration, result_clauses = sql[:end], sql[end:]
            outputs = [
                item.output_name
                for item in parse_fragment(_view_sql(_declare(name, declaration, dialect)), dialect).expressions
            ]
            if "*" in outputs or any(not output for output in outputs):
                raise YardstickBindingError("A top-level AS MEASURE query must name every other output")
            columns = ", ".join(exp.to_identifier(output, quoted=True).sql(dialect=dialect) for output in outputs)
            declarations[name] = declaration
            return f"SELECT {columns} FROM {name} {result_clauses}", declarations
        depth, end = 1, start
        while depth:
            end += 1
            if end == len(tokens):
                raise ValueError("Invalid AS MEASURE query: unclosed parenthesis")
            depth += {TokenType.L_PAREN: 1, TokenType.R_PAREN: -1}.get(tokens[end].token_type, 0)
        body = slice(tokens[start].end + 1, tokens[end].start)
        declarations[name] = sql[body]
        sql = f"{sql[: body.start]}SELECT * FROM {name}{sql[body.stop :]}"


def is_inline(model: Model) -> bool:
    """Return whether a measure view came from AS MEASURE inside the query itself."""
    return bool((model.metadata or {}).get("yardstick", {}).get(_INLINE))


def _view_sql(model: Model) -> str:
    return model.metadata["yardstick"]["view_sql"]


def _measure_formula(metric: Metric, rewriter: QueryRewriter) -> str:
    """Render a measure as the expression its AS MEASURE declaration would contain."""
    if metric.type == "derived" or not metric.agg:
        return metric.sql
    formula = rewriter._build_yardstick_aggregation_expr(metric, "__ys_none", "__ys_none")
    unbound = parse_fragment(formula, rewriter.dialect)
    for column in unbound.find_all(exp.Column):
        if column.table == "_inner":
            column.set("table", None)
    formula = unbound.sql(dialect=rewriter.dialect)
    return (
        f"{formula} FILTER (WHERE {' AND '.join(f'({item})' for item in metric.filters)})"
        if metric.filters
        else formula
    )


class MeasureLineage:
    """Compose a relation's projection and filter with the measure view it reads."""

    def __init__(self, rewriter: QueryRewriter, inline: dict[str, Model]):
        self.rewriter = rewriter
        self.dialect = rewriter.dialect
        self.inline = inline
        self.derived: dict[str, Model] = {}

    def bind_scope(self, select: exp.Select, calls: dict, ctes: dict[str, exp.Expression | None]) -> bool:
        """Point relations at the measure view behind them. Return whether any changed."""
        names = {column.name for column in self.rewriter._columns_without_nested_scopes(select)}
        requested = {
            parse_fragment(calls[name].argument_sql, self.dialect).name.lower() for name in names if name in calls
        }
        changed = False
        from_clause = select.args.get("from_")
        for holder in [*([from_clause] if from_clause else []), *(select.args.get("joins") or [])]:
            relation = holder.this
            query = self._query(relation, ctes)
            if query is None:
                continue
            try:
                model = self._compose(query, ctes)
            except _HiddenRowsError as error:
                hidden = requested & error.measures
                if hidden:
                    raise YardstickBindingError(
                        f"Measure '{sorted(hidden)[0]}' is read through {relation.alias_or_name or 'a subquery'}, which "
                        "groups or limits its rows. Declare the measure in a view over that relation, or use the "
                        "sqlctx DuckDB extension."
                    ) from error
                continue
            if model is None:
                continue
            measures = {metric.name.lower() for metric in model.metrics}
            if not is_inline(model) and not requested & measures:
                continue
            table = exp.Table(this=exp.to_identifier(model.name))
            alias = relation.args.get("alias")
            name = (
                alias.this.copy() if alias and alias.this else exp.to_identifier(relation.alias_or_name or model.name)
            )
            table.set("alias", exp.TableAlias(this=name))
            holder.set("this", table)
            changed = True
        return changed

    def drop_unused_ctes(self, parsed: exp.Expression) -> None:
        """Remove CTEs that nothing reads once their measures are bound to the source."""
        while True:
            used = {table.name.lower() for table in parsed.find_all(exp.Table) if is_cte_reference(table)}
            unused = [
                cte
                for cte in parsed.find_all(exp.CTE)
                if cte.alias.lower() not in used and any(table.name in self.inline for table in cte.find_all(exp.Table))
            ]
            if not unused:
                return
            for cte in unused:
                with_clause = cte.parent
                cte.pop()
                if not with_clause.expressions:
                    with_clause.pop()

    def relation_model(self, relation: exp.Expression, ctes: dict[str, exp.Expression | None]) -> Model | None:
        """Return the measure view behind a table, CTE name or subquery."""
        query = self._query(relation, ctes)
        if query is None:
            return self.inline.get(relation.name) or self.rewriter.graph.models.get(relation.name)
        try:
            return self._compose(query, ctes)
        except _HiddenRowsError:
            return None

    def expose_filter(
        self, relation: exp.Expression, ctes: dict[str, exp.Expression | None], calls: list
    ) -> tuple[exp.Expression, exp.Expression | None]:
        """Lift the parts of a pivot source's filter that AT replaces into the pivot's own query.

        AT cannot discard a condition that is part of the source. Conditions on
        dimensions that AT leaves alone stay in the source and keep applying.
        """
        query = self._query(relation, ctes)
        replaced = {self._replaced_dimensions(call.modifiers) for call in calls}
        if query is None or replaced == {frozenset()}:
            return relation, None
        filters = []
        level: exp.Select | None = query
        while level is not None:
            filters.append(level.args.get("where"))
            source = level.args.get("from_")
            level = self._query(source.this, ctes) if source is not None else None
        if not any(filters):
            return relation, None

        where = filters[0]
        view = self.relation_model(query.args["from_"].this, ctes)
        if where is not None and view is not None and "yardstick" in (view.metadata or {}):
            where = exp.Where(this=self._expand_filter_aliases(query, view, columns_only=True))
        renamed = {
            item.unalias().name.lower(): item.alias_or_name
            for item in query.expressions
            if isinstance(item.unalias(), exp.Column) and not item.is_star
        }
        star_excluded: set[str] = set()
        has_star = False
        for item in query.expressions:
            if item.is_star:
                has_star = True
                star = item.this if isinstance(item, exp.Column) else item
                star_excluded |= {column.name.lower() for column in star.args.get("except_") or []}
        dimensions = next(iter(replaced))
        lifted, kept = [], []
        for condition in where.this.flatten() if isinstance(where and where.this, exp.And) else [where and where.this]:
            if condition is None:
                continue
            names = {column.name.lower() for column in condition.find_all(exp.Column)}
            outputs = {renamed.get(name, name).lower() for name in names}
            (lifted if dimensions is None or outputs & dimensions else kept).append(condition)
        if (
            len(replaced) > 1
            or any(filters[1:])
            or any(condition.find(exp.Query) for condition in lifted)
            or any(
                column.name.lower() not in renamed and (not has_star or column.name.lower() in star_excluded)
                for condition in lifted
                for column in condition.find_all(exp.Column)
            )
        ):
            raise YardstickBindingError(
                "PIVOT with AGGREGATE(measure) AT (...) cannot see past this source's filter. "
                "Select the filtered columns in the source, or pivot the measure view directly."
            )
        if not lifted:
            return relation, None

        def output_column(node: exp.Expression) -> exp.Expression:
            if not isinstance(node, exp.Column):
                return node
            name = renamed.get(node.name.lower())
            return exp.column(name, quoted=True) if name else exp.column(node.this.copy())

        remaining = query.copy()
        remaining.set("where", exp.Where(this=exp.and_(*kept)) if kept else None)
        return (
            remaining.subquery(relation.alias_or_name or None),
            exp.and_(*[condition.transform(output_column) for condition in lifted]),
        )

    def _replaced_dimensions(self, modifiers: list[str]) -> frozenset[str] | None:
        """Return the dimensions whose context AT replaces, or None for all of them."""
        names: set[str] = set()
        for clause in modifiers:
            for part in self.rewriter._split_compound_yardstick_modifier(clause):
                keyword = part.split(None, 1)[0].upper()
                if keyword == "WHERE":
                    return None
                if keyword == "ALL":
                    targets = self.rewriter._split_all_modifier_targets(part)
                    if not targets:
                        return None
                elif keyword == "SET":
                    targets = [self.rewriter._split_set_modifier(part)[0]]
                else:
                    continue
                for target in targets:
                    names |= {
                        column.name.lower() for column in parse_fragment(target, self.dialect).find_all(exp.Column)
                    }
        return frozenset(names)

    def bind_inline_sources(self, parsed: exp.Expression) -> None:
        """Expand inline measures whose FROM reads another measure view or inline measure."""
        for table in list(parsed.find_all(exp.Table)):
            model = self.inline.get(table.name)
            if model is None:
                continue
            ctes = visible_cte_queries(table)
            view = parse_fragment(_view_sql(model), self.dialect)
            source = view.args["from_"].this
            if isinstance(source, exp.Table) and not source.db and source.name.lower() in ctes:
                mark_cte_references(view, {source.name})
            base = self.relation_model(source, ctes) if isinstance(source, (exp.Table, exp.Subquery)) else None
            if base is None or "yardstick" not in (base.metadata or {}):
                continue
            formulas = {metric.name.lower(): _measure_formula(metric, self.rewriter) for metric in base.metrics}
            declared = {metric.name: _measure_formula(metric, self.rewriter) for metric in model.metrics}
            if not any(
                column.name.lower() in formulas
                for formula in declared.values()
                for column in parse_fragment(formula, self.dialect).find_all(exp.Column)
            ):
                continue
            qualifiers = {source.alias_or_name.lower()}

            def expand(column: exp.Column) -> exp.Expression:
                formula = formulas.get(column.name.lower())
                if formula is None:
                    return column.copy()
                return exp.Paren(this=parse_fragment(formula, self.dialect))

            composed = self._compose(
                view,
                ctes,
                {
                    name: bind_source_columns(parse_fragment(formula, self.dialect), qualifiers, expand).sql(
                        dialect=self.dialect
                    )
                    for name, formula in declared.items()
                },
            )
            if composed is None:
                raise YardstickBindingError(
                    f"Inline measure '{model.metrics[0].name}' reads a measure through a relation that cannot be expanded"
                )
            self.inline[table.name] = composed.model_copy(update={"name": table.name})

    def _query(self, relation: exp.Expression, ctes: dict[str, exp.Expression | None]) -> exp.Select | None:
        if isinstance(relation, exp.Subquery):
            query = relation.this
        elif isinstance(relation, exp.Table) and is_cte_reference(relation):
            query = ctes.get(relation.name.lower())
        else:
            return None
        query = _name_columns(query, relation.alias_column_names) if query is not None else None
        return query if isinstance(query, exp.Select) else None

    def _expand_filter_aliases(self, query: exp.Select, source: Model, columns_only: bool = False) -> exp.Expression:
        """Replace projection aliases in a relation's WHERE, where source columns take precedence."""
        fields = {field.name.lower() for field in (*source.dimensions, *source.metrics)}
        if any(item.is_star for item in parse_fragment(_view_sql(source), self.dialect).expressions):
            physical = self.rewriter._get_model_columns(source)
            if not physical:
                # The view may have a column with this name. Binding fails if it does not.
                return query.args["where"].this
            fields |= {column["column_name"].lower() for column in physical}
        aliases = {
            item.alias.lower(): item.this
            for item in query.expressions
            if isinstance(item, exp.Alias)
            and item.alias.lower() not in fields
            and (isinstance(item.this, exp.Column) or not columns_only)
        }

        def expand(column: exp.Column) -> exp.Expression:
            value = aliases.get(column.name.lower())
            if value is None:
                return column.copy()
            return value.copy() if isinstance(value, exp.Column) else exp.Paren(this=value.copy())

        return bind_source_columns(query.args["where"].this, set(), expand)

    def _compose(
        self,
        query: exp.Select,
        ctes: dict[str, exp.Expression | None],
        measures: dict[str, str] | None = None,
    ) -> Model | None:
        """Return the measure view equivalent to a single-source projection.

        ``measures`` replaces the forwarded measures with formulas over the source.
        """
        from_clause = query.args.get("from_")
        if from_clause is None or query.args.get("joins") or query.args.get("with_"):
            return None
        relation = from_clause.this
        source: Model | None = None
        nested = self._query(relation, ctes)
        if nested is not None:
            source = self._compose(nested, ctes)
        elif isinstance(relation, exp.Table) and not is_cte_reference(relation):
            source = self.inline.get(relation.name) or self.rewriter.graph.models.get(relation.name)
        if source is None or "yardstick" not in (source.metadata or {}):
            return None

        qualifiers = {relation.alias_or_name.lower(), source.name.lower()}
        dimensions = {dimension.name.lower(): dimension for dimension in source.dimensions}
        metrics = {metric.name.lower(): metric for metric in source.metrics}
        has_star = any(item.is_star for item in parse_fragment(_view_sql(source), self.dialect).expressions)

        def reads_measure(expression: exp.Expression) -> bool:
            return any(
                column.name.lower() in metrics and (not column.table or column.table.lower() in qualifiers)
                for column in self.rewriter._columns_without_nested_scopes(expression)
            )

        def resolve(column: exp.Column) -> exp.Expression:
            dimension = dimensions.get(column.name.lower())
            if dimension is None:
                return exp.column(column.this.copy())
            return exp.Paren(this=parse_fragment(dimension.sql_expr, self.dialect))

        fields: list[str] = []
        exposed: dict[str, str] = {}
        for item in query.expressions:
            if item.is_star:
                star = item.this if isinstance(item, exp.Column) else item
                if star.args.get("replace") or star.args.get("rename"):
                    return None
                excluded = {column.name.lower(): column.name for column in star.args.get("except_") or []}
                if has_star:
                    hidden = [orig for low, orig in sorted(excluded.items()) if low not in metrics]
                    fields.append(f"* EXCLUDE ({', '.join(_quote(name) for name in hidden)})" if hidden else "*")
                fields += [
                    f"{resolve(exp.column(dimension.name)).sql(dialect=self.dialect)} AS {_quote(dimension.name)}"
                    for name, dimension in dimensions.items()
                    if name not in excluded
                ]
                exposed.update({metric.name: metric.name for name, metric in metrics.items() if name not in excluded})
                continue
            value = item.unalias()
            if isinstance(value, exp.Column) and reads_measure(value):
                exposed[item.alias_or_name] = metrics[value.name.lower()].name
                continue
            if reads_measure(value) or expression_has_aggregate(value) or value.find(exp.Window):
                # The relation computes a value here, so it no longer exposes a measure.
                continue
            bound = bind_source_columns(value, qualifiers, resolve)
            fields.append(f"{bound.sql(dialect=self.dialect)} AS {_quote(item.output_name or value.sql(self.dialect))}")
        if measures is not None:
            exposed = {name: name for name in measures}
        if not exposed:
            return None

        if has_volatile_function(query):
            raise YardstickBindingError(
                "Cannot read a measure through a relation that calls a volatile function such as random() or nextval()"
            )
        view = parse_fragment(_view_sql(source), self.dialect)
        selects_rows = ("group", "having", "distinct", "limit", "offset", "qualify")
        if (
            any(select.args.get(clause) for select in (query, view) for clause in selects_rows)
            or any(item.find(exp.Window) or expression_has_aggregate(item) for item in query.expressions)
            or any(
                parse_fragment(dimension.sql_expr, self.dialect).find(exp.AggFunc, exp.Window)
                for dimension in source.dimensions
            )
        ):
            raise _HiddenRowsError({name.lower() for name in exposed})

        relation_sql = f"({source.sql}) AS __ys_source" if source.sql else str(source.table)
        if query.args.get("where"):
            predicate = self._expand_filter_aliases(query, source)
            if reads_measure(predicate):
                raise _HiddenRowsError({name.lower() for name in exposed})
            condition = bind_source_columns(predicate, qualifiers, resolve).sql(dialect=self.dialect)
            relation_sql += f" WHERE {condition}"

        # Renamed measures keep their siblings, which derived formulas can read.
        formulas = {metric.name: _measure_formula(metric, self.rewriter) for metric in source.metrics}
        declared = measures or {target: formulas[name] for target, name in exposed.items()}
        if any(metric.type == "derived" for metric in source.metrics):
            declared = {**formulas, **declared}
        output_names = {name.lower() for name in dimensions} if has_star else set()
        if output_names & {name.lower() for name in declared.keys() - exposed.keys()}:
            return None
        fields += [f"{formula} AS MEASURE {_quote(name)}" for name, formula in declared.items()]
        name = f"__ys_derived_{len(self.derived)}"
        model = _declare(name, f"SELECT {', '.join(fields)} FROM {relation_sql}", self.dialect)
        if is_inline(source):
            model.metadata["yardstick"][_INLINE] = True
        self.derived[name] = model
        return model


class _HiddenRowsError(Exception):
    """A relation exposes measures but selects rows in a way composition cannot express."""

    def __init__(self, measures: set[str]):
        super().__init__(", ".join(sorted(measures)))
        self.measures = measures


def _quote(name: str) -> str:
    return exp.to_identifier(name, quoted=True).sql(dialect="duckdb")


def _name_columns(query: exp.Expression, names: list[str]) -> exp.Expression | None:
    """Apply a column alias list to a query's projections."""
    if not names:
        return query
    if not isinstance(query, exp.Select) or len(names) > len(query.expressions):
        return None
    if any(item.is_star for item in query.expressions):
        return None
    query = query.copy()
    items = query.expressions
    renamed = [exp.alias_(item.unalias(), name, quoted=True) for item, name in zip(items, names)]
    query.set("expressions", [*renamed, *items[len(names) :]])
    return query


def visible_cte_queries(node: exp.Expression) -> dict[str, exp.Expression | None]:
    """Map each CTE name in scope to its query. The nearest declaration wins.

    A CTE maps to None when its rows cannot be traced to one plain query.
    """
    queries: dict[str, exp.Expression | None] = {}
    current: exp.Expression | None = node
    while current is not None:
        if with_clause := current.args.get("with_"):
            for cte in with_clause.expressions:
                traced = None if with_clause.args.get("recursive") else _name_columns(cte.this, cte.alias_column_names)
                queries.setdefault(cte.alias.lower(), traced)
        current = current.parent
    return queries


def wrap_pivot_cells(sql: str, placeholders: Collection[str], dialect: str) -> str:
    """Wrap PIVOT measure expressions in ANY_VALUE so SQLGlot can parse them.

    PIVOT only accepts an aggregate there, while AGGREGATE(a) / AGGREGATE(b) is
    a scalar expression over measure placeholders.
    """
    tokens = sqlglot.tokenize(sql, read=dialect)
    edits: list[tuple[int, str]] = []
    for index, token in enumerate(tokens[:-1]):
        if token.token_type != TokenType.PIVOT:
            continue
        standard = tokens[index + 1].token_type == TokenType.L_PAREN and _closing_keyword(tokens, index + 2, _FOR)
        if standard:
            start, end = index + 2, standard
        else:
            using = _closing_keyword(tokens, index + 1, {TokenType.USING})
            if using is None:
                continue
            start = using + 1
            end = _closing_keyword(tokens, start, _AFTER_USING) or _scope_end(tokens, start)
        for first, last in _split_items(tokens, start, end):
            if not any(item.text in placeholders for item in tokens[first : last + 1]):
                continue
            edits += [(tokens[first].start, "ANY_VALUE("), (tokens[_before_alias(tokens, first, last)].end + 1, ")")]
        if index and tokens[0].token_type == TokenType.CREATE and tokens[index - 1].token_type == TokenType.ALIAS:
            # SQLGlot reads CREATE ... AS PIVOT only when the query is parenthesized.
            edits += [(token.start, "("), (tokens[_scope_end(tokens, index) - 1].end + 1, ")")]
    for position, text in sorted(edits, key=lambda edit: edit[0], reverse=True):
        sql = sql[:position] + text + sql[position:]
    return sql


_FOR = {TokenType.FOR}
_AFTER_SELECT = {TokenType.ORDER_BY, TokenType.LIMIT, TokenType.OFFSET}
_AFTER_USING = {TokenType.GROUP_BY, TokenType.ORDER_BY, TokenType.LIMIT}


def _scope_end(tokens: list[Token], start: int) -> int:
    """Return the index just past the current parenthesized scope or statement."""
    depth = 0
    for index in range(start, len(tokens)):
        kind = tokens[index].token_type
        if kind == TokenType.SEMICOLON or (kind == TokenType.R_PAREN and depth == 0):
            return index
        depth += {TokenType.L_PAREN: 1, TokenType.R_PAREN: -1}.get(kind, 0)
    return len(tokens)


def _closing_keyword(tokens: list[Token], start: int, kinds: set[TokenType]) -> int | None:
    """Find a keyword in the scope that contains ``start``, ignoring nested parentheses."""
    depth = 0
    for index in range(start, _scope_end(tokens, start)):
        kind = tokens[index].token_type
        if depth == 0 and kind in kinds:
            return index
        depth += {TokenType.L_PAREN: 1, TokenType.R_PAREN: -1}.get(kind, 0)
    return None


def _split_items(tokens: list[Token], start: int, end: int) -> list[tuple[int, int]]:
    items, depth, first = [], 0, start
    for index in range(start, end):
        kind = tokens[index].token_type
        if kind == TokenType.COMMA and depth == 0:
            items.append((first, index - 1))
            first = index + 1
        depth += {TokenType.L_PAREN: 1, TokenType.R_PAREN: -1}.get(kind, 0)
    return [(low, high) for low, high in [*items, (first, end - 1)] if low <= high]


def _before_alias(tokens: list[Token], first: int, last: int) -> int:
    """Return the last token of an item's expression, without its alias."""
    if last - first >= 2 and tokens[last - 1].token_type == TokenType.ALIAS:
        return last - 2
    names = (TokenType.VAR, TokenType.IDENTIFIER)
    if last > first and tokens[last].token_type in names and tokens[last - 1].token_type in (*names, TokenType.R_PAREN):
        return last - 1
    return last


def lower_pivots(parsed: exp.Expression, calls: dict, lineage: MeasureLineage) -> None:
    """Compute measures at the pivot's grain before PIVOT spreads them into columns.

    Each cell then holds one precomputed value, so ANY_VALUE only transports it.
    """
    for pivot in list(parsed.find_all(exp.Pivot)):
        # ``PIVOT v ON r USING ...`` holds its source. ``FROM v PIVOT (... FOR r IN ...)`` is held by it.
        statement = pivot.this is not None
        cells_arg, keys_arg = ("using", "expressions") if statement else ("expressions", "fields")
        cells = pivot.args.get(cells_arg) or []
        used = [calls[column.name] for item in cells for column in item.find_all(exp.Column) if column.name in calls]
        if not used:
            continue
        source = pivot.this if statement else pivot.parent
        if not isinstance(source, (exp.Table, exp.Subquery)) or (not statement and len(source.args["pivots"]) > 1):
            raise YardstickBindingError("PIVOT with AGGREGATE(measure) requires a single measure view as its source")
        relation = source.copy()
        relation.set("pivots", None)
        if not statement:
            relation.set("alias", None)
        relation, where = lineage.expose_filter(relation, visible_cte_queries(source), used)

        keys = [item.this if isinstance(item, exp.In) else item for item in pivot.args.get(keys_arg) or []]
        if group := pivot.args.get("group"):
            groups = [item.copy() for item in group.expressions]
        else:
            model = lineage.relation_model(relation, visible_cte_queries(source))
            if model is None or lineage.rewriter._yardstick_view_has_wildcard(model):
                raise YardstickBindingError(
                    "PIVOT with AGGREGATE(measure) requires an explicit GROUP BY for this source"
                )
            pivoted = {column.name.lower() for key in keys for column in key.find_all(exp.Column)}
            groups = [
                exp.column(dimension.name, quoted=True)
                for dimension in model.dimensions
                if dimension.name.lower() not in pivoted
            ]
        grain = [*groups]
        projections = [*groups]
        for index, key in enumerate(keys):
            if isinstance(key, exp.Column):
                if key not in grain:
                    grain.append(key.copy())
                    projections.append(key.copy())
                continue
            name = f"__ys_axis_{index}"
            grain.append(key.copy())
            projections.append(exp.alias_(key.copy(), name))
            key.replace(exp.column(name))
        transported = []
        for index, item in enumerate(cells):
            name = f"__ys_cell_{index}"
            cell = item.unalias()
            if any(column.name in calls for column in cell.find_all(exp.Column)):
                # Undo wrap_pivot_cells.
                cell = cell.this if isinstance(cell, exp.IgnoreNulls) else cell
                cell = cell.this if isinstance(cell, exp.AnyValue) else cell
            projections.append(exp.alias_(cell.copy(), name))
            value: exp.Expression = exp.AnyValue(this=exp.column(name))
            transported.append(exp.alias_(value, item.alias, quoted=True) if item.alias else value)
        inner = exp.select(*[item.copy() for item in projections]).from_(relation)
        if where is not None:
            inner.set("where", exp.Where(this=where))
        inner.set("group", exp.Group(expressions=[item.copy() for item in grain]))
        pivot.set(cells_arg, transported)
        if statement:
            pivot.set("this", inner.subquery())
            if not pivot.args.get("group") and groups:
                pivot.set("group", exp.Group(expressions=[item.copy() for item in groups]))
        else:
            lowered = inner.subquery()
            lowered.set("alias", source.args.get("alias"))
            source.replace(lowered)
            lowered.set("pivots", [pivot])


def render_with_pivots(root: exp.Expression, dialect: str) -> str:
    """Render SQL without letting PIVOT strip qualifiers from its source query.

    SQLGlot unqualifies every column below a simplified PIVOT. That is right for
    its own clauses, but it breaks correlated subqueries in the pivoted query.
    """
    root = root.copy()
    sources: list[tuple[str, str]] = []
    for pivot in reversed(list(root.find_all(exp.Pivot))):
        if isinstance(pivot.this, exp.Subquery):
            name = f"__ys_pivot_source_{len(sources)}"
            sources.append((name, pivot.this.sql(dialect=dialect)))
            pivot.this.replace(exp.to_table(name))
    sql = root.sql(dialect=dialect)
    for name, source in reversed(sources):
        sql = sql.replace(name, source)
    return sql
