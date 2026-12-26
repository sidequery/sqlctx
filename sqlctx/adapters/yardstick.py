"""Yardstick adapter for importing SQL models with AS MEASURE semantics.

Compatible with sqlglot's mypyc C extension. Uses the tokenizer to
identify ``AS MEASURE <alias>`` sequences, strips the ``MEASURE``
keyword, parses with the configured dialect, then tags the
corresponding alias nodes.
"""

from functools import lru_cache
from hashlib import sha256
from pathlib import Path
from typing import Literal, get_args, get_origin

import sqlglot
from sqlglot import exp
from sqlglot.dialects.dialect import Dialect
from sqlglot.tokens import TokenType

from sqlctx.adapters.base import BaseAdapter
from sqlctx.core.dimension import Dimension
from sqlctx.core.metric import Metric
from sqlctx.core.model import Model
from sqlctx.core.semantic_graph import SemanticGraph


def _extract_literal_strings(annotation) -> set[str]:
    if get_origin(annotation) is Literal:
        return {value for value in get_args(annotation) if isinstance(value, str)}

    values = set()
    for arg in get_args(annotation):
        values.update(_extract_literal_strings(arg))
    return values


@lru_cache(maxsize=1)
def _supported_metric_aggs() -> set[str]:
    annotation = Metric.model_fields["agg"].annotation
    return _extract_literal_strings(annotation)


def _strip_measure_tokens(sql: str, dialect: str = "duckdb") -> tuple[str, dict[int, tuple[int, str] | None]]:
    """Remove MEASURE keyword from ``AS MEASURE <alias>`` sequences.

    Uses sqlglot's tokenizer so string literals and comments are handled
    correctly. Map each alias offset to its original formula if it contains
    Yardstick AT modifiers that the underlying dialect cannot parse.
    """
    dialect_instance = Dialect.get_or_raise(dialect)
    tokens = list(dialect_instance.tokenize(sql))
    measures: dict[int, tuple[int, str] | None] = {}
    remove_indices: set[int] = set()

    for i in range(len(tokens) - 2):
        if (
            tokens[i].token_type == TokenType.ALIAS
            and tokens[i + 1].token_type == TokenType.VAR
            and tokens[i + 1].text.upper() == "MEASURE"
            and tokens[i + 2].token_type in (TokenType.VAR, TokenType.STRING, TokenType.IDENTIFIER)
        ):
            alias_start = tokens[i + 2].start
            measures[alias_start] = None
            remove_indices.add(i + 1)
            depth = 0
            closing = {}
            start = i
            shifted = False
            for index in range(i - 1, -1, -1):
                token = tokens[index]
                if not depth and token.token_type in (TokenType.COMMA, TokenType.SELECT, TokenType.SEMICOLON):
                    break
                start = index
                if token.token_type == TokenType.R_PAREN:
                    closing[depth] = index
                    depth += 1
                elif token.token_type == TokenType.L_PAREN:
                    depth -= 1
                elif (
                    token.token_type == TokenType.VAR
                    and token.text.upper() == "AT"
                    and tokens[index + 1].token_type == TokenType.L_PAREN
                    and depth in closing
                ):
                    remove_indices.update(range(index, closing[depth] + 1))
                    shifted = True
            if shifted:
                if tokens[start].token_type == TokenType.DISTINCT:
                    start += 1
                    if start < i and tokens[start].token_type == TokenType.ON:
                        start += 1
                        if start < i and tokens[start].token_type == TokenType.L_PAREN:
                            paren_depth = 1
                            start += 1
                            while start < i and paren_depth > 0:
                                if tokens[start].token_type == TokenType.L_PAREN:
                                    paren_depth += 1
                                elif tokens[start].token_type == TokenType.R_PAREN:
                                    paren_depth -= 1
                                start += 1
                measures[alias_start] = (tokens[start].start, sql[tokens[start].start : tokens[i].start].strip())

    if not remove_indices:
        return sql, {}

    # Rebuild SQL by replacing MEASURE token spans with whitespace
    # to preserve character positions for error messages.
    result = list(sql)
    for idx in remove_indices:
        tok = tokens[idx]
        start = tok.start
        end = tok.end + 1
        for j in range(start, min(end, len(result))):
            result[j] = " "
    return "".join(result), measures


def _apply_formula_edits(item: exp.Expression) -> None:
    """Keep source spans valid across both header and fact binding."""
    _, sql = item.meta["yardstick_source"]
    for start, end, replacement in sorted(item.meta["yardstick_edits"], reverse=True):
        sql = sql[:start] + replacement + sql[end:]
    item.set("yardstick_formula", sql)


def _rename_formula(item: exp.Expression, aliases: dict[str, exp.Identifier], dialect: str) -> None:
    """Preserve aggregate inputs and subquery-local names in a raw AT expression."""
    offset, sql = item.meta["yardstick_source"]
    protected = {
        identifier.meta["start"] - offset
        for identifier in item.find_all(exp.Identifier)
        if "start" in identifier.meta and identifier.find_ancestor(exp.AggFunc, exp.Filter, exp.Subquery)
    }
    tokens = sqlglot.tokenize(sql, read=dialect)
    for index, token in enumerate(tokens):
        if token.token_type not in {TokenType.VAR, TokenType.IDENTIFIER} or token.start in protected:
            continue
        if index and tokens[index - 1].token_type == TokenType.DOT:
            continue
        if index + 1 < len(tokens) and tokens[index + 1].token_type in {TokenType.L_PAREN, TokenType.DOT}:
            continue
        if replacement := aliases.get(token.text.lower()):
            item.meta["yardstick_edits"].append((token.start, token.end + 1, replacement.sql(dialect=dialect)))
    _apply_formula_edits(item)


def _bind_view_columns(create: exp.Create, dialect: str) -> None:
    """Apply explicit output names before collecting dimensions and measures."""
    if not isinstance(create.this, exp.Schema):
        return
    names = create.this.expressions
    projections = list(create.expression.expressions)
    if any(item.is_star for item in projections):
        raise NotImplementedError("View column lists with expanded stars require physical column binding")
    if len(names) > len(projections):
        raise ValueError("More view column names than projections")
    aliases = {
        item.output_name.lower(): name
        for item, name in zip(projections, names)
        if item.output_name and item.output_name != name.name
    }
    if aliases:
        # Formulas refer to sibling declarations under their original names.
        # Columns inside an aggregate still refer to the underlying facts.
        for item in projections:
            if not item.args.get("yardstick_measure"):
                continue
            if item.args.get("yardstick_formula"):
                _rename_formula(item, aliases, dialect)
            for column in item.find_all(exp.Column):
                if column.table or column.find_ancestor(exp.AggFunc, exp.Filter, exp.Subquery):
                    continue
                if name := aliases.get(column.name.lower()):
                    column.set("this", name.copy())
        for key in ("group", "order", "having", "qualify", "distinct"):
            if clause := create.expression.args.get(key):
                for column in clause.find_all(exp.Column):
                    if not column.table and not column.find_ancestor(exp.AggFunc, exp.Subquery):
                        if name := aliases.get(column.name.lower()):
                            column.set("this", name.copy())
    for index, name in enumerate(names):
        projection = projections[index]
        if not isinstance(projection, exp.Alias):
            projection = exp.Alias(this=projection)
            projections[index] = projection
        projection.set("alias", name.copy())
    create.set("this", create.this.this.copy())
    create.expression.set("expressions", projections)


def _bind_visible_clauses(select: exp.Select) -> None:
    """Bind references to the declared projection before replacing measures with fact IDs."""
    items = select.expressions
    measures = {item.alias.lower(): item for item in items if item.args.get("yardstick_measure")}

    def expand(node: exp.Expression, active: tuple[str, ...] = ()) -> exp.Expression:
        # Aggregates consume physical inputs and subqueries have their own aliases.
        if isinstance(node, (exp.AggFunc, exp.Filter, exp.Query)):
            return node.copy()
        if not isinstance(node, exp.Column) or node.table or node.name.lower() not in measures:
            return node
        name = node.name.lower()
        declaration = measures[name]
        if name in active:
            raise ValueError(f"Circular measure reference in view clause: {name}")
        if declaration.args.get("yardstick_formula"):
            raise NotImplementedError(f"A view clause cannot evaluate a shifted measure: {name}")
        value = declaration.this.transform(lambda child: expand(child, (*active, name)))
        return exp.Paren(this=value)

    def bind_ordinal(node: exp.Expression) -> exp.Expression:
        if isinstance(
            node, (exp.Group, exp.Rollup, exp.Cube, exp.GroupingSets, exp.Tuple, exp.Paren, exp.Order, exp.Ordered)
        ):
            return node
        if not isinstance(node, exp.Literal) or not node.is_int:
            # Only a complete grouping or ordering item can be positional.
            return node.copy()
        position = int(node.this)
        removed = 0
        after_star = False
        for index, item in enumerate(items[:position], start=1):
            after_star |= item.is_star
            if not item.args.get("yardstick_measure"):
                continue
            if after_star:
                raise NotImplementedError("A view ordinal after a star and measure requires physical column binding")
            if index == position:
                if node.find_ancestor(exp.Group):
                    raise ValueError("Cannot group a measure view by a measure ordinal")
                return exp.Column(this=item.args["alias"].copy())
            removed += 1
        if position < 1 or (position > len(items) and not after_star):
            raise ValueError(f"View projection ordinal out of range: {position}")
        return exp.Literal.number(position - removed)

    for key in ("group", "order"):
        if clause := select.args.get(key):
            clause.transform(bind_ordinal, copy=False)
    for key in ("order", "having", "qualify", "distinct"):
        if clause := select.args.get(key):
            clause.transform(expand, copy=False)


class YardstickAdapter(BaseAdapter):
    """Adapter for Yardstick SQL definitions.

    Yardstick defines measures inside CREATE VIEW statements with:
    `AGG(expr) AS MEASURE measure_name`.
    """

    _SIMPLE_AGGREGATIONS: dict[type[exp.Expression], str] = {
        exp.Sum: "sum",
        exp.Avg: "avg",
        exp.Min: "min",
        exp.Max: "max",
        exp.Median: "median",
        exp.Stddev: "stddev",
        exp.StddevPop: "stddev_pop",
        exp.Variance: "variance",
        exp.VariancePop: "variance_pop",
    }
    _ANONYMOUS_AGGREGATIONS: set[str] = {
        "entropy",
        "geometric_mean",
        "kurtosis",
        "mode",
        "product",
        "skewness",
        "weighted_avg",
    }

    def __init__(self, dialect: str = "duckdb"):
        self.dialect = dialect

    def parse(self, source: str | Path) -> SemanticGraph:
        """Parse Yardstick SQL files into a semantic graph."""
        source_path = Path(source)
        if not source_path.exists():
            raise FileNotFoundError(f"Path does not exist: {source_path}")

        graph = SemanticGraph()
        if source_path.is_dir():
            for sql_file in sorted(source_path.rglob("*.sql")):
                self._parse_sql_file(sql_file, graph)
        else:
            self._parse_sql_file(source_path, graph)

        return graph

    def _parse_sql_file(self, path: Path, graph: SemanticGraph) -> None:
        content = path.read_text()
        if not content.strip():
            return

        statements = self._parse_statements(content)
        for statement in statements:
            if not statement:
                continue

            if not isinstance(statement, exp.Create):
                continue

            if (statement.args.get("kind") or "").upper() != "VIEW":
                continue

            select = statement.expression
            if not isinstance(select, exp.Select):
                continue

            model = self._model_from_create_view(statement, select)
            if model:
                graph.add_model(model)

    def _parse_statements(self, sql: str) -> list[exp.Expr | None]:
        cleaned, measures = _strip_measure_tokens(sql, dialect=self.dialect)
        statements = sqlglot.parse(cleaned, read=self.dialect)

        if measures:
            for stmt in statements:
                if stmt:
                    # Only tag aliases in SELECT projections of CREATE VIEW
                    select = stmt.expression if isinstance(stmt, exp.Create) else stmt
                    if isinstance(select, exp.Select):
                        for proj in select.expressions:
                            if not isinstance(proj, exp.Alias):
                                continue
                            offset = proj.args["alias"].meta.get("start")
                            if offset in measures:
                                proj.set("yardstick_measure", True)
                                if source := measures[offset]:
                                    proj.meta["yardstick_source"] = source
                                    proj.meta["yardstick_edits"] = []
                                    proj.set("yardstick_formula", source[1])
                        if (
                            isinstance(stmt, exp.Create)
                            and stmt.kind == "VIEW"
                            and any(item.args.get("yardstick_measure") for item in select.expressions)
                        ):
                            _bind_view_columns(stmt, self.dialect)

        return statements

    def _model_from_create_view(self, create_stmt: exp.Create, select: exp.Select) -> Model | None:
        measure_aliases = {
            projection.output_name
            for projection in select.expressions
            if isinstance(projection, exp.Alias) and projection.args.get("yardstick_measure")
        }
        if not measure_aliases:
            return None

        view_name = create_stmt.this.name if isinstance(create_stmt.this, exp.Table) else None
        if not view_name:
            return None

        source_table, source_sql = self._extract_model_source(select)
        view_sql = select.sql(dialect=self.dialect)
        extra_columns: list[str] = []
        if self.dialect == "duckdb" and select.args.get("from_"):
            select, source_sql, extra_columns = self._bind_fact_columns(select, source_sql)
        dimensions: list[Dimension] = []
        metrics: list[Metric] = []
        all_measure_names = set(measure_aliases)

        for projection in select.expressions:
            output_name = projection.output_name
            if not output_name:
                continue

            if output_name in measure_aliases:
                metric_expr = projection.this if isinstance(projection, exp.Alias) else projection
                if formula := projection.args.get("yardstick_formula"):
                    metric = Metric(name=output_name, type="derived", sql=formula)
                else:
                    metric = self._metric_from_expression(output_name, metric_expr, all_measure_names)
                metrics.append(metric)
            else:
                dim_expr = projection.this if isinstance(projection, exp.Alias) else projection
                if dim_expr.is_star:
                    continue
                dim_type, dim_granularity = self._infer_dimension_type(dim_expr)
                dimensions.append(
                    Dimension(
                        name=output_name,
                        type=dim_type,
                        sql=dim_expr.sql(dialect=self.dialect),
                        granularity=dim_granularity,
                    )
                )

        if not metrics:
            return None

        yardstick_metadata: dict[str, str] = {"view_sql": view_sql}
        if source_table:
            yardstick_metadata["base_table"] = source_table
        if source_sql:
            yardstick_metadata["base_relation_sql"] = source_sql
        if self.dialect == "duckdb" and (source_table or source_sql):
            yardstick_metadata.update(self._visible_sources(select, source_table, source_sql, extra_columns))

        primary_key = dimensions[0].name if dimensions else "id"
        model_kwargs: dict[str, object] = {
            "name": view_name,
            "primary_key": primary_key,
            "dimensions": dimensions,
            "metrics": metrics,
            "metadata": {"yardstick": yardstick_metadata},
        }
        if source_sql:
            model_kwargs["sql"] = source_sql
        elif source_table:
            model_kwargs["table"] = source_table
        else:
            model_kwargs["table"] = view_name

        return Model(**model_kwargs)

    def _bind_fact_columns(self, select: exp.Select, sql: str | None) -> tuple[exp.Select, str | None, list[str]]:
        """Bind source qualifiers before wrapping the FROM clause as one fact relation.

        A join can expose two different columns named x. Carry the qualified
        inputs separately rather than relying on DuckDB's duplicate renaming.
        """
        source = select.args["from_"].this
        joins = select.args.get("joins") or []
        owners = {item.alias_or_name.lower() for item in (source, *(join.this for join in joins))}
        bound = select.copy()
        captured: dict[exp.Column, str] = {}
        reserved = {item.name.lower() for item in select.find_all(exp.Identifier)}
        clauses = [bound.args.get(key) for key in ("group", "having", "order", "distinct", "qualify")]
        for item in [*bound.expressions, *clauses]:
            if item is None:
                continue
            if not joins and not item.args.get("yardstick_measure") and not isinstance(item, exp.Column):
                continue
            for column in list(item.find_all(exp.Column)):
                if not column.table or column.table.lower() not in owners:
                    continue
                if column.find_ancestor(exp.Select) is not bound:
                    continue
                if column.is_star and (not joins or column is not item):
                    continue
                name = column.this.copy()
                if joins:
                    label = f"__ys_input_{len(captured)}"
                    while label in reserved:
                        label += "_"
                    name = exp.to_identifier(captured.setdefault(column.copy(), label))
                replacement: exp.Expression = exp.Column(this=name)
                if column.is_star:
                    replacement = exp.Column(this=exp.Star(), table=name)
                elif joins and item is column:
                    replacement = exp.Alias(this=replacement, alias=column.this.copy())
                if item.args.get("yardstick_formula"):
                    offset, _ = item.meta["yardstick_source"]
                    start = column.parts[0].meta["start"] - offset
                    end = column.this.meta["end"] + 1 - offset
                    item.meta["yardstick_edits"].append((start, end, replacement.sql(dialect=self.dialect)))
                column.replace(replacement)
            if item.args.get("yardstick_formula"):
                # Columns inside stripped AT (...) clauses are absent from the parsed AST.
                # Bind any remaining owner-qualified references in yardstick_source directly.
                _, formula_sql = item.meta["yardstick_source"]
                existing_edits = item.meta["yardstick_edits"]
                formula_tokens = sqlglot.tokenize(formula_sql, read=self.dialect)
                tok_idx = 0
                while tok_idx + 2 < len(formula_tokens):
                    tbl_tok = formula_tokens[tok_idx]
                    dot_tok = formula_tokens[tok_idx + 1]
                    col_tok = formula_tokens[tok_idx + 2]
                    if (
                        tbl_tok.token_type in {TokenType.VAR, TokenType.IDENTIFIER}
                        and dot_tok.token_type == TokenType.DOT
                        and col_tok.token_type in {TokenType.VAR, TokenType.IDENTIFIER}
                        and tbl_tok.text.lower() in owners
                        and (tok_idx == 0 or formula_tokens[tok_idx - 1].token_type != TokenType.DOT)
                        and (
                            tok_idx + 3 >= len(formula_tokens)
                            or formula_tokens[tok_idx + 3].token_type not in {TokenType.DOT, TokenType.L_PAREN}
                        )
                    ):
                        span_start = tbl_tok.start
                        span_end = col_tok.end + 1
                        overlaps = any(
                            not (span_end <= edit_start or span_start >= edit_end)
                            for edit_start, edit_end, _ in existing_edits
                        )
                        if not overlaps:
                            col_ident = exp.Identifier(
                                this=col_tok.text, quoted=col_tok.token_type == TokenType.IDENTIFIER
                            )
                            tbl_ident = exp.Identifier(
                                this=tbl_tok.text, quoted=tbl_tok.token_type == TokenType.IDENTIFIER
                            )
                            col_node = exp.Column(this=col_ident, table=tbl_ident)
                            if joins:
                                label = f"__ys_input_{len(captured)}"
                                while label in reserved:
                                    label += "_"
                                bound_name = exp.to_identifier(captured.setdefault(col_node, label))
                            else:
                                bound_name = col_ident.copy()
                            existing_edits.append(
                                (span_start, span_end, exp.Column(this=bound_name).sql(dialect=self.dialect))
                            )
                        tok_idx += 3
                        continue
                    tok_idx += 1
                _apply_formula_edits(item)

        if captured and sql:
            base = sqlglot.parse_one(sql, read=self.dialect)
            for column, label in captured.items():
                # Keep a qualified star scoped to its source even after
                # replacing the join with a single relation.
                value = (
                    sqlglot.parse_one(
                        f"main.struct_pack(*columns({column.sql(dialect=self.dialect)}))", read=self.dialect
                    )
                    if column.is_star
                    else column
                )
                base.append("expressions", exp.alias_(value, label))
            sql = base.sql(dialect=self.dialect)
        return bound, sql, list(captured.values())

    def _visible_sources(
        self, select: exp.Select, table: str | None, sql: str | None, extra_columns: list[str]
    ) -> dict[str, str]:
        """Track contributing input rows independently of the visible view grain.

        One fact may occur in several grouping sets. Keeping occurrence IDs
        lets the rewriter filter by membership without adding overlapping
        subtotals together or collapsing equal-valued input rows.
        """
        fields = [item for item in select.expressions if not item.args.get("yardstick_measure")]
        reserved = {item.name.lower() for item in select.find_all(exp.Identifier)}
        # A file import has no schema for a star. Namespace private columns
        # by declaration so a physical __ys_fact_id or __ys_visible_facts is
        # still addressable by the caller. Keep the names stable on reimport.
        suffix = ""
        if any(field.is_star for field in fields):
            suffix = "_" + sha256(select.sql(dialect=self.dialect).encode()).hexdigest()[:16]

        def private_name(name: str) -> str:
            name += suffix
            while name in reserved:
                name += "_"
            return name

        grouped = bool(select.args.get("group") or select.args.get("having")) or any(
            aggregate.find_ancestor(exp.Window, exp.Subquery) is None
            for field in fields
            for aggregate in field.find_all(exp.AggFunc)
        )
        selected = any(select.args.get(key) for key in ("distinct", "limit", "offset", "qualify", "having"))
        if (
            not grouped
            and not selected
            and not extra_columns
            and all(isinstance(item, (exp.Star, exp.Column)) for item in fields)
        ):
            return {"fact_marker": private_name("__ys_fact")}

        source = table or f"({sql})"
        id_name = private_name("__ys_fact_id")
        payload_name = private_name("__ys_visible_facts")
        # Place the generated ID first so DuckDB renames any conflicting
        # physical column hidden behind a star, never the occurrence ID.
        facts = f"SELECT ROW_NUMBER() OVER () AS {id_name}, * FROM {source}"
        visible = select.copy()
        _bind_visible_clauses(visible)
        original = select.args["from_"].this
        # Column lists such as t(y, x) already apply inside the base relation.
        alias = exp.TableAlias(this=exp.to_identifier(original.alias_or_name or "__ys_input"))
        fact_query = sqlglot.parse_one(facts, read=self.dialect, into=exp.Select)
        visible.set("from_", exp.From(this=fact_query.subquery(alias.copy())))
        for key in ("with_", "joins", "where"):
            visible.set(key, None)

        fact_id = exp.column(id_name)
        outputs = [item.copy() for item in fields]
        for item in outputs:
            if item.is_star:
                if isinstance(item, exp.Column) and item.table in extra_columns:
                    continue
                star = item if isinstance(item, exp.Star) else item.this
                hidden = [fact_id.copy(), *(exp.column(name) for name in extra_columns)]
                star.set("except_", [*(star.args.get("except_") or []), *hidden])

        # Plain DISTINCT keeps all occurrences of each projected key. Compute
        # the key after QUALIFY and window evaluation, or a rejected row can
        # still contribute to the surviving row's list of facts.
        distinct = select.args.get("distinct")
        payload: exp.Expression
        if distinct and not distinct.args.get("on"):
            if grouped or select.args.get("qualify") or any(item.find(exp.Window) for item in outputs):
                outer = exp.select().distinct()
                for key in ("order", "limit", "offset"):
                    outer.set(key, visible.args.pop(key, None))
                visible.set("distinct", None)
                hidden = [fact_id.copy()]
                # A grouped measure used solely for sorting needs its
                # aggregate inputs here, before DISTINCT hides them.
                if order := outer.args.get("order"):
                    for index, ordered in enumerate(order.expressions):
                        if ordered.this.find(exp.AggFunc, exp.Window):
                            name = private_name(f"__ys_sort_{index}")
                            outputs.append(exp.alias_(ordered.this, name))
                            hidden.append(exp.column(name))
                            ordered.set("this", exp.column(name))
                # A DISTINCT key can represent several input groups. Carry
                # every group's facts into the key before applying LIMIT.
                group_facts = exp.alias_(exp.ArrayAgg(this=fact_id.copy()), id_name) if grouped else fact_id.copy()
                visible.set("expressions", [*outputs, group_facts])
                visible = outer.from_(visible.subquery(alias.copy()))
                outputs = [exp.Star(except_=hidden)]
            keys = [
                exp.Anonymous(this="ROW", expressions=[exp.Columns(this=item.copy(), unpack=True)])
                if item.is_star
                else item.unalias().copy()
                for item in outputs
            ]
            payload = exp.Window(this=exp.ArrayAgg(this=fact_id), partition_by=keys)
            if grouped:
                payload = exp.Anonymous(this="flatten", expressions=[payload])
        elif grouped:
            payload = exp.ArrayAgg(this=fact_id)
        else:
            payload = exp.Array(expressions=[fact_id])
        outputs.append(exp.alias_(payload, payload_name))
        visible.set("expressions", outputs)
        return {
            "visible_source_sql": visible.sql(dialect=self.dialect),
            "fact_source_sql": facts,
            "fact_id": id_name,
            "visible_facts": payload_name,
        }

    def _metric_from_expression(self, name: str, expression: exp.Expression, all_measure_names: set[str]) -> Metric:
        expression_sql = expression.sql(dialect=self.dialect)
        if self._references_other_measures(name, expression, all_measure_names):
            return Metric(name=name, type="derived", sql=expression_sql)

        filtered_aggregation = self._extract_filtered_aggregation(expression)
        if filtered_aggregation:
            agg, inner_sql, filters = filtered_aggregation
            return Metric(name=name, agg=agg, sql=inner_sql, filters=filters)

        simple_aggregation = self._extract_supported_aggregation(expression)
        if simple_aggregation:
            agg, inner_sql = simple_aggregation
            return Metric(name=name, agg=agg, sql=inner_sql)

        if self._has_aggregate_semantics(expression):
            return Metric(name=name, sql=expression_sql)

        metric = Metric(name=name, sql=expression_sql)
        if metric.agg is None and metric.type is None:
            return Metric(name=name, type="derived", sql=expression_sql)
        return metric

    def _extract_model_source(self, select: exp.Select) -> tuple[str | None, str | None]:
        from_clause = select.args.get("from_")
        joins = select.args.get("joins") or []
        where_clause = select.args.get("where")
        with_clause = select.args.get("with_")

        if (
            isinstance(from_clause, exp.From)
            and isinstance(from_clause.this, exp.Table)
            and not joins
            and where_clause is None
            and with_clause is None
        ):
            table_expr = from_clause.this
            is_simple_table = isinstance(table_expr.this, exp.Identifier) and table_expr.args.get("alias") is None
            if is_simple_table:
                return table_expr.sql(dialect=self.dialect), None

        if from_clause is None:
            return None, None

        base_relation = exp.select("*")
        if with_clause is not None:
            base_relation.set("with_", with_clause.copy())
        base_relation.set("from_", from_clause.copy())
        if joins:
            base_relation.set("joins", [join.copy() for join in joins])
        if where_clause is not None:
            base_relation.set("where", where_clause.copy())

        return None, base_relation.sql(dialect=self.dialect)

    def _references_other_measures(self, name: str, expression: exp.Expression, all_measure_names: set[str]) -> bool:
        measure_lookup = {
            measure_name.lower() for measure_name in all_measure_names if measure_name.lower() != name.lower()
        }
        referenced_columns = {
            column.name.lower()
            for column in expression.find_all(exp.Column)
            if not column.table and not column.find_ancestor(exp.AggFunc, exp.Filter, exp.Subquery)
        }
        return bool(referenced_columns & measure_lookup)

    def _extract_filtered_aggregation(self, expression: exp.Expression) -> tuple[str, str, list[str] | None] | None:
        if not isinstance(expression, exp.Filter):
            return None

        aggregation = self._extract_supported_aggregation(expression.this)
        if aggregation is None:
            return None

        agg, inner_sql = aggregation
        where_expression = expression.args.get("expression")
        if isinstance(where_expression, exp.Where):
            filter_sql = where_expression.this.sql(dialect=self.dialect)
        elif isinstance(where_expression, exp.Expression):
            filter_sql = where_expression.sql(dialect=self.dialect)
        else:
            filter_sql = ""

        filters = [filter_sql] if filter_sql else None
        return agg, inner_sql, filters

    def _extract_supported_aggregation(self, expression: exp.Expression) -> tuple[str, str] | None:
        if isinstance(expression, exp.Count):
            count_expr = expression.this
            if isinstance(count_expr, exp.Distinct):
                if count_expr.expressions:
                    inner_sql = ", ".join(expr.sql(dialect=self.dialect) for expr in count_expr.expressions)
                else:
                    inner_sql = count_expr.sql(dialect=self.dialect)
                return "count_distinct", inner_sql

            if count_expr is None or isinstance(count_expr, exp.Star):
                return "count", "*"
            return "count", count_expr.sql(dialect=self.dialect)

        for expression_type, aggregation_name in self._SIMPLE_AGGREGATIONS.items():
            if isinstance(expression, expression_type):
                inner_expression = expression.this
                if inner_expression is None:
                    return aggregation_name, "*"
                return aggregation_name, inner_expression.sql(dialect=self.dialect)

        if isinstance(expression, exp.Func):
            function_name = (expression.name or "").lower()
            if function_name == "count":
                count_expr = expression.this or (expression.expressions[0] if expression.expressions else None)
                if isinstance(count_expr, exp.Distinct):
                    if count_expr.expressions:
                        inner_sql = ", ".join(expr.sql(dialect=self.dialect) for expr in count_expr.expressions)
                    else:
                        inner_sql = count_expr.sql(dialect=self.dialect)
                    return "count_distinct", inner_sql
                if count_expr is None or isinstance(count_expr, exp.Star):
                    return "count", "*"
                return "count", count_expr.sql(dialect=self.dialect)

            supported_function_aggs = _supported_metric_aggs() - {"count", "count_distinct"}
            if function_name in supported_function_aggs:
                inner_expression = expression.this or (expression.expressions[0] if expression.expressions else None)
                if inner_expression is None:
                    return function_name, "*"
                return function_name, inner_expression.sql(dialect=self.dialect)

        return None

    def _has_aggregate_semantics(self, expression: exp.Expression) -> bool:
        if any(isinstance(node, exp.AggFunc) for node in expression.walk()):
            return True

        for node in expression.walk():
            if isinstance(node, exp.List):
                return True
            if isinstance(node, exp.Anonymous) and (node.name or "").lower() in self._ANONYMOUS_AGGREGATIONS:
                return True
        return False

    def _infer_dimension_type(self, expression: exp.Expression) -> tuple[str, str | None]:
        if isinstance(expression, exp.Boolean):
            return "boolean", None
        if isinstance(expression, exp.Literal):
            if expression.is_number:
                return "numeric", None
            return "categorical", None
        if isinstance(expression, exp.Column):
            column_name = expression.name.lower()
            if "timestamp" in column_name:
                return "time", "second"
            if "date" in column_name:
                return "time", "day"
            if "time" in column_name:
                return "time", "second"
            return "categorical", None
        if isinstance(expression, exp.Func):
            function_name = (expression.name or "").lower()
            granularity_by_func = {
                "date": "day",
                "date_trunc": "day",
                "year": "year",
                "quarter": "quarter",
                "month": "month",
                "week": "week",
                "day": "day",
                "hour": "hour",
                "minute": "minute",
            }
            if function_name in granularity_by_func:
                return "time", granularity_by_func[function_name]
        return "categorical", None
