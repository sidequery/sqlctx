"""DuckDB visibility for Yardstick measures over joins and selected views."""

from __future__ import annotations

from typing import TYPE_CHECKING

from sqlglot import exp, tokenize
from sqlglot.tokens import TokenType

from sqlctx.sql.native_rewrite import YardstickBindingError
from sqlctx.sql.parsing import parse_fragment

if TYPE_CHECKING:
    from collections.abc import Callable

    from sqlctx.sql.query_rewriter import QueryRewriter


def normalize_join_scope(select: exp.Select, calls: dict, placeholders: set[str], rewriter: QueryRewriter) -> None:
    """Expose parenthesized join trees and reserve the recomputation alias."""
    source = select.args.get("from_")
    if not source:
        return
    group = source.this
    unwrapped_joins = []
    while isinstance(group, exp.Subquery) and not group.alias:
        inner = group.this
        layer_joins = list(group.args.get("joins") or [])
        if isinstance(inner, exp.Subquery):
            group.set("joins", None)
            unwrapped_joins = [*layer_joins, *unwrapped_joins]
            group = inner
            continue
        if isinstance(inner, exp.Table):
            table_joins = list(inner.args.get("joins") or [])
            combined = [*table_joins, *layer_joins, *unwrapped_joins]
            if combined:
                inner.set("joins", None)
                source.set("this", inner)
                select.set("joins", [*combined, *(select.args.get("joins") or [])])
        break

    # The aggregate subquery always uses _inner, including when the caller
    # groups a single measure source. A caller alias must stay correlated.
    joins = select.args.get("joins") or []
    conflicts = {"_inner", "__ys_visible"}
    if not joins and source.this.alias_or_name.lower() not in conflicts:
        return
    tables = [source.this, *(join.this for join in joins)]
    names = {table.alias_or_name.lower() for table in tables}
    # A correlated reference such as s.year in a visibility probe can
    # otherwise bind as a struct access on a raw column also named s.
    for table in tables:
        if isinstance(table, exp.Table) and table.name in rewriter.graph.models:
            model = rewriter.graph.get_model(table.name)
            conflicts.update(dim.name.lower() for dim in model.dimensions)
            if rewriter._yardstick_view_has_wildcard(model):
                conflicts.update(names)
    replacements: dict[str, str] = {}
    for table in tables:
        name = table.alias_or_name.lower()
        if name and name in conflicts:
            reserved = f"__ys_source_{len(replacements)}"
            while reserved in names | conflicts:
                reserved += "_"
            replacements[name] = reserved
            if table.args.get("alias"):
                table.args["alias"].set("this", exp.to_identifier(reserved))
            else:
                table.set("alias", exp.TableAlias(this=exp.to_identifier(reserved)))
    if not replacements:
        return
    for column in select.find_all(exp.Column):
        if column.find_ancestor(exp.Select) is select and column.table.lower() in replacements:
            column.set("table", exp.to_identifier(replacements[column.table.lower()]))

    def rename(sql: str) -> str:
        tokens = tokenize(sql, read="duckdb")
        for token, following in reversed(list(zip(tokens, tokens[1:]))):
            if following.token_type == TokenType.DOT and token.text.lower() in replacements:
                sql = sql[: token.start] + replacements[token.text.lower()] + sql[token.end + 1 :]
        return sql

    for placeholder in placeholders:
        call = calls[placeholder]
        call.argument_sql = rename(call.argument_sql)
        call.modifiers = [rename(modifier) for modifier in call.modifiers]


class YardstickVisibility:
    """Project the visible fact set at a caller's grain, before aggregation."""

    def __init__(
        self,
        rewriter: QueryRewriter,
        select: exp.Select,
        sources: dict[str, str],
        source_columns: Callable[[str], list[str] | None],
    ):
        self.rewriter = rewriter
        self.select = select
        self.sources = sources
        self.joins = select.args.get("joins") or []
        self.join_keys: set[tuple[str, str]] = set()
        self.merged_keys: set[str] = set()
        self.equivalent_keys: dict[tuple[str, str, str], exp.Column] = {}
        self.owners: dict[str, set[str]] = {}
        self.unknown_sources: set[str] = set()
        relations = [select.args["from_"].this, *(join.this for join in self.joins)]
        for index, relation in enumerate(relations):
            alias = relation.alias_or_name.lower()
            columns = relation.alias_column_names
            if not columns and isinstance(relation, exp.Subquery):
                columns = relation.this.named_selects
            names = {name.lower() for name in columns}
            if not columns and relation.alias_or_name in sources:
                names = {name.lower() for name in source_columns(sources[relation.alias_or_name]) or []}
            if not names or "*" in names:
                self.unknown_sources.add(alias)
            if index and self.joins[index - 1].method == "NATURAL":
                # Never let private fact IDs or hidden inputs become join keys.
                shared = names.intersection(self.owners)
                if self.unknown_sources or not shared:
                    raise YardstickBindingError("Cannot determine NATURAL join keys. Use explicit USING or ON.")
                join = self.joins[index - 1]
                join.set("method", None)
                join.set("using", [exp.to_identifier(name, quoted=True) for name in sorted(shared)])
            for name in names:
                self.owners.setdefault(name, set()).add(alias)
        for join in self.joins:
            self.merged_keys.update(key.name.lower() for key in join.args.get("using") or [])
            if on := join.args.get("on"):
                self.join_keys.update(
                    (self._owner(col), col.name.lower()) for col in rewriter._columns_without_nested_scopes(on)
                )
                # Only a direct equality in a conjunction proves that a
                # differently named grouping key represents this dimension.
                for term in rewriter._yardstick_conjuncts(on):
                    if not isinstance(term, (exp.EQ, exp.NullSafeEQ)):
                        continue
                    for left, right in ((term.this, term.expression), (term.expression, term.this)):
                        if (
                            isinstance(left, exp.Column)
                            and isinstance(right, exp.Column)
                            and self._owner(left)
                            and self._owner(right)
                        ):
                            self.equivalent_keys[self._owner(left), left.name.lower(), self._owner(right)] = right

    def _owner(self, column: exp.Column) -> str:
        if column.table:
            return column.table.lower()
        candidates = self.owners.get(column.name.lower(), self.unknown_sources)
        return next(iter(candidates)) if len(candidates) == 1 else ""

    def projected(self, alias: str) -> bool:
        model = self.rewriter.graph.get_model(self.sources[alias])
        return bool((model.metadata or {}).get("yardstick", {}).get("visible_source_sql"))

    def materialize_facts(self, query: exp.Select) -> None:
        """Use one numbering of the input rows for every scan of each projected view."""
        sources: dict[exp.Expression, list[exp.Subquery]] = {}
        for name in dict.fromkeys(self.sources.values()):
            metadata = (self.rewriter.graph.get_model(name).metadata or {}).get("yardstick", {})
            if sql := metadata.get("fact_source_sql"):
                sources[parse_fragment(sql, "duckdb")] = []
        if not sources:
            return
        for source in query.find_all(exp.Subquery):
            if isinstance(source.parent, (exp.From, exp.Join)) and source.this in sources:
                sources[source.this].append(source)

        # ROW_NUMBER() OVER () is only stable within a single scan. Even a
        # deterministic source can produce rows in a different parallel order.
        reserved = {item.name.lower() for item in query.find_all(exp.Identifier)}
        for index, (facts, uses) in enumerate(sources.items()):
            if len(uses) < 2:
                continue
            name = f"__ys_facts_{index}"
            while name in reserved:
                name += "_"
            for source in uses:
                source.replace(exp.Table(this=exp.to_identifier(name), alias=source.args.get("alias")))
            query.with_(name, as_=facts, materialized=True, copy=False)

    def dimensions(self, alias: str, groups: list[exp.Expression]) -> list[dict[str, str]]:
        """A key from the other relation partitions the measure only if it joins the sources."""
        model = self.rewriter.graph.get_model(self.sources[alias])
        dimensions = []
        for group in groups:
            for expr, optional in self.rewriter._expand_group_expression_for_yardstick_context(group):
                columns = self.rewriter._columns_without_nested_scopes(expr)
                if not columns:
                    continue

                def relevant(column: exp.Column) -> bool:
                    name = column.name.lower()
                    owner = self._owner(column)
                    if name in self.merged_keys or (owner, name) in self.join_keys:
                        return True
                    if owner:
                        return owner == alias.lower()
                    return bool(model.get_dimension(column.name) or self.rewriter._yardstick_view_has_wildcard(model))

                if not all(map(relevant, columns)):
                    continue
                sql = expr.sql(dialect="duckdb")

                # An unqualified reference inside the aggregate subquery
                # would bind to _inner. Reconstruct a USING key from the
                # preserved side(s), including null-extended FULL JOIN rows.
                def outer_column(node: exp.Expression) -> exp.Expression:
                    if not isinstance(node, exp.Column) or node.table:
                        return node
                    if node.name.lower() not in self.merged_keys:
                        return exp.column(node.name, table=self._owner(node) or alias, quoted=True)
                    left = self.select.args["from_"].this.alias_or_name
                    key = exp.column(node.name, table=left, quoted=True)
                    for join in self.joins:
                        if node.name.lower() not in {item.name.lower() for item in join.args.get("using") or []}:
                            continue
                        right = exp.column(node.name, table=join.this.alias_or_name, quoted=True)
                        if join.side == "RIGHT":
                            key = right
                        elif join.side == "FULL":
                            key = exp.Coalesce(this=key, expressions=[right])
                    return key

                outer_expr = expr.transform(outer_column)
                outer = outer_expr.sql(dialect="duckdb")
                grouping_sql = outer if optional else ""
                if not isinstance(outer_expr, exp.Column):
                    outer = f"ANY_VALUE({outer})"

                def local_key(node: exp.Expression) -> exp.Expression:
                    if isinstance(node, exp.Column) and self._owner(node) != alias.lower():
                        key = self.equivalent_keys.get((self._owner(node), node.name.lower(), alias.lower()))
                        if key is not None:
                            return key.copy()
                    return node

                local_expr = expr.transform(local_key)
                inner = self.rewriter._rewrite_tables(
                    local_expr,
                    {column.table: "_inner" for column in local_expr.find_all(exp.Column)},
                    default_table="_inner",
                )
                dimensions.append(
                    {
                        "signature": self.rewriter._expr_signature_without_tables(local_expr),
                        "inner_sql": inner.sql(dialect="duckdb"),
                        "outer_sql": outer,
                        "grouping_sql": grouping_sql,
                        "probe_sql": sql,
                    }
                )
        return dimensions

    def _join(self, join: exp.Join, alias: str, excluded: set[str]) -> exp.Join:
        if join.method == "POSITIONAL":
            raise YardstickBindingError("Cannot replay a POSITIONAL join to determine visible facts")
        if join.method == "ASOF" and join.this.alias_or_name.lower() == alias.lower():
            raise YardstickBindingError("Cannot replay a measure on the right of an ASOF join")
        result = join.copy()
        # SET and ALL <key> release that key's equality but keep unrelated
        # join keys, so replacing year does not release a region constraint.
        if excluded:
            if using := result.args.get("using"):
                kept = [column for column in using if column.name.lower() not in excluded]
                result.set("using", kept or None)
                if not kept:
                    result.set("on", exp.true())
            elif on := result.args.get("on"):
                kept = [
                    term
                    for term in self.rewriter._yardstick_conjuncts(on)
                    if not any(
                        (not column.table or column.table.lower() == alias.lower())
                        and self.rewriter._expr_signature_without_tables(column) in excluded
                        for column in self.rewriter._columns_without_nested_scopes(term)
                    )
                ]
                result.set("on", exp.and_(*kept) if kept else exp.true())
        return result

    def membership(
        self,
        alias: str,
        dimensions: list[dict[str, str]],
        *,
        predicate: exp.Expression | None,
        excluded: set[str],
        replay_join: bool,
    ) -> str:
        """Use a semijoin so duplicate matches cannot multiply a defining row."""
        quoted = exp.to_identifier(alias, quoted=True).sql(dialect="duckdb")
        if replay_join:
            probe = exp.Select(
                from_=self.select.args["from_"].copy(), joins=[self._join(join, alias, excluded) for join in self.joins]
            )
        else:
            source = next(
                item
                for item in (self.select.args["from_"].this, *(join.this for join in self.joins))
                if item.alias_or_name.lower() == alias.lower()
            )
            probe = exp.select().from_(source.copy())
        if predicate is not None:
            probe.set("where", exp.Where(this=predicate.copy()))
        if replay_join and self.joins:
            for function in probe.find_all(exp.Func):
                name = function.name if isinstance(function, exp.Anonymous) else function.sql_name()
                if name.lower() in {"nextval", "currval", "setval", "rand", "random", "uuid", "gen_random_uuid"}:
                    raise YardstickBindingError("Cannot replay volatile or unproven join predicate")
        probe = self.rewriter._rewrite_source_model_relations(probe)
        model = self.rewriter.graph.get_model(self.sources[alias])
        metadata = (model.metadata or {}).get("yardstick", {})
        if self.projected(alias):
            if not replay_join:
                # Leave the caller's alias free for captured CURRENT values.
                probe.args["from_"].this.set("alias", exp.TableAlias(this=exp.to_identifier("_inner")))
                quoted = "_inner"
            # IDs distinguish equal-valued facts selected by DISTINCT ON or a
            # window. Overlapping groups can carry the same ID more than once.
            key = f"_inner.{metadata.get('fact_id', '__ys_fact_id')}"
            payload = f"UNNEST({quoted}.{metadata.get('visible_facts', '__ys_visible_facts')})"
        else:
            # Construct a non-NULL row *before* the join so an unmatched
            # null-extended side never selects a real all-NULL fact.
            # DuckDB unwraps a one-field ROW on the left of IN.
            key = "ROW(TRUE, *COLUMNS(_inner.*))"
            marker = metadata.get("fact_marker", "__ys_fact")
            reserved = {item.name.lower() for item in self.select.find_all(exp.Identifier)}
            while marker.lower() in reserved:
                marker += "_"
            payload = f"{quoted}.{marker}"
            for item in (probe.args["from_"], *(probe.args.get("joins") or [])):
                if item.this.alias_or_name.lower() == alias.lower():
                    row = parse_fragment(f"ROW(TRUE, *COLUMNS({quoted}.*))", "duckdb")
                    # DuckDB suffixes duplicate field names. Put our marker
                    # first even when * hides a physical column of this name.
                    source = exp.select(row.as_(marker), "*").from_(item.this.copy())
                    item.set("this", source.subquery(exp.to_identifier(alias, quoted=True)))
                    break
        projections = [parse_fragment(payload, "duckdb").as_("__ys_member")]
        filters = []
        for index, dimension in enumerate(dimensions):
            label = f"__ys_key_{index}"
            group_key = dimension["probe_sql"] if replay_join else dimension["inner_sql"]
            projections.append(parse_fragment(group_key, "duckdb").as_(label))
            equality = f"{label} IS NOT DISTINCT FROM ({dimension['outer_sql']})"
            if grouping := dimension["grouping_sql"]:
                equality = f"(GROUPING({grouping}) = 1 OR {equality})"
            filters.append(equality)
        probe.set("expressions", projections)
        members = f"SELECT __ys_member FROM ({probe.sql(dialect='duckdb')}) AS __ys_visible"
        if filters:
            members += " WHERE " + " AND ".join(filters)
        return f"{key} IN ({members})"
