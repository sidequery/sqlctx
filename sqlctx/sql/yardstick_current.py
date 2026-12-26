"""Derive a single CURRENT value from the active dimension constraints."""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Callable

    from sqlglot import exp


def current_value_sql(
    *,
    dialect: str,
    dimension: exp.Expression,
    matches: Callable[[exp.Expression], bool],
    predicates: list[tuple[exp.Expression, dict[str, str]]],
    restore: Callable[[exp.Expression, dict[str, str]], exp.Expression],
    grouping: str | None,
    assignment: exp.Expression | None,
    collation: str | None = None,
) -> str:
    """Enumerate a finite domain, then check each candidate against every restriction.

    The values come from the clauses themselves, even for an empty fact table.
    A range can reject a candidate without proving a singleton on its own.
    """
    from sqlglot import exp

    key = exp.column("v", table="__ys_choice")

    def substitute(node: exp.Expression) -> exp.Expression:
        if matches(node):
            return key.copy()
        if isinstance(node, exp.Subquery) and isinstance(node.this, exp.Select):
            select = node.this
            if len(select.expressions) == 1 and not any(v for k, v in select.args.items() if k != "expressions"):
                return select.expressions[0].unalias().copy()
        return node

    def candidates(node: exp.Expression) -> list[exp.Expression]:
        node = node.unnest()
        if isinstance(node, exp.Or):
            if node.this in (exp.false(), exp.Null()):
                return candidates(node.expression)
            if node.expression in (exp.false(), exp.Null()):
                return candidates(node.this)
            left = candidates(node.this)
            right = candidates(node.expression)
            # Both arms must be bounded to prove a finite union.
            return left + right if left and right else []
        if isinstance(node, exp.And):
            return candidates(node.this) or candidates(node.expression)
        if isinstance(node, (exp.EQ, exp.NullSafeEQ)):
            for target, value in ((node.this, node.expression), (node.expression, node.this)):
                if target == key and key not in value.find_all(exp.Column):
                    return [value]
        if (
            isinstance(node, exp.In)
            and node.this == key
            and all(key not in v.find_all(exp.Column) for v in node.expressions)
        ):
            return node.expressions
        if (
            isinstance(node, exp.Between)
            and node.this == key
            and node.args["low"] == node.args["high"]
            and key not in node.args["low"].find_all(exp.Column)
        ):
            return [node.args["low"]]
        return []

    values: list[str] = []
    null_safe = True
    if grouping is not None:
        values = [grouping]
    elif isinstance(assignment, exp.In):
        values = [value.sql(dialect=dialect) for value in assignment.expressions]
        null_safe = False
    elif assignment is not None:
        values = [assignment.expression.sql(dialect=dialect)]

    restrictions = []
    between_lows = []
    between_highs = []
    for predicate, bindings in predicates:
        # Replace only the matched dimension. Other column references and
        # volatile calls cannot be replayed to probe a candidate.
        probe = predicate.transform(substitute)
        if any(
            (isinstance(node, exp.Column) and node != key and node.name not in bindings)
            or isinstance(node, (exp.Query, exp.Window))
            or (isinstance(node, exp.Func) and not isinstance(node, (exp.And, exp.Or, exp.Cast)))
            for node in probe.walk()
        ):
            continue
        if not values:
            values = [restore(v, bindings).sql(dialect=dialect) for v in candidates(probe)]
            if not values and isinstance(probe, exp.Between) and probe.this == key:
                low, high = (probe.args[name] for name in ("low", "high"))
                if key not in low.find_all(exp.Column) and key not in high.find_all(exp.Column):
                    # Collect all non-negated BETWEEN bounds so both a narrower
                    # range and kissing ranges (e.g. [2020, 2024] & [2024, 2025])
                    # prove CURRENT once all BETWEEN predicates are applied.
                    # For BETWEEN SYMMETRIC, the effective bounds are LEAST/GREATEST.
                    low_expr = restore(low, bindings)
                    high_expr = restore(high, bindings)
                    if probe.args.get("symmetric"):
                        eff_low = exp.Least(this=low_expr.copy(), expressions=[high_expr.copy()])
                        eff_high = exp.Greatest(this=low_expr.copy(), expressions=[high_expr.copy()])
                        between_lows.append(eff_low.sql(dialect=dialect))
                        between_highs.append(eff_high.sql(dialect=dialect))
                    else:
                        between_lows.append(low_expr.sql(dialect=dialect))
                        between_highs.append(high_expr.sql(dialect=dialect))
            if values and isinstance(probe, (exp.EQ, exp.NullSafeEQ, exp.In)):
                # The typed comparison below already enforces this predicate.
                # Do not duplicate a previous CURRENT capture in the generated SQL.
                null_safe = isinstance(probe, exp.NullSafeEQ)
                continue
        restrictions.append(restore(probe, bindings).sql(dialect=dialect))

    if not values and between_lows:
        values = between_lows
        restrictions.append("(" + " OR ".join(f"__ys_choice.v = ({high})" for high in between_highs) + ")")
        null_safe = False
    type_reference = dimension.sql(dialect=dialect)
    if not values:
        return f"cast_to_type(NULL, {type_reference})" if dialect == "duckdb" else "NULL"
    if grouping is not None and not restrictions:
        return grouping
    if dialect != "duckdb":
        if not restrictions:
            return values[0] if len(set(values)) == 1 else "NULL"
        union_rows = " UNION ALL ".join(f"SELECT {value} AS v" for value in values)
        cond_list = (["__ys_choice.v IS NOT NULL"] if not null_safe else []) + restrictions
        where = " AND ".join(f"({condition})" for condition in cond_list)
        pick_fn = "any" if dialect == "clickhouse" else "MIN"
        return (
            f"(SELECT CASE WHEN COUNT(*) = 1 THEN {pick_fn}(__ys_matches.v) END FROM "
            f"(SELECT DISTINCT __ys_choice.v FROM ({union_rows}) AS __ys_choice WHERE {where}) AS __ys_matches)"
        )

    # Compare in the database's common type. Casting a decimal to INTEGER
    # rounds it, so only keep values that still compare equal after the cast.
    rows = ", ".join(f"({value})" for value in values)
    typed = f"TRY(cast_to_type(__ys_input.raw, {type_reference}))"
    if collation:
        # cast_to_type carries the physical type but drops SQL collations.
        typed += f" COLLATE {collation}"
    comparison = "IS NOT DISTINCT FROM" if null_safe else "="
    conditions = [
        f"__ys_choice.v {comparison} __ys_choice.raw",
        # A numeric comparison on a text key may match both '1' and '01'.
        "typeof(__ys_choice.v) <> 'VARCHAR' OR typeof(__ys_choice.raw) = 'VARCHAR' OR __ys_choice.raw IS NULL",
        # A representable FLOAT/DOUBLE can still be the rounded value
        # of an adjacent integer. Equality then fails to fix a unique key.
        "CASE WHEN typeof(__ys_choice.v) IN ('INTEGER','UINTEGER','BIGINT','UBIGINT','HUGEINT','UHUGEINT') "
        "AND typeof(__ys_choice.raw) IN ('FLOAT','DOUBLE') AND __ys_choice.raw IS NOT NULL THEN "
        "TRY(CAST(__ys_choice.v AS HUGEINT) - 1) IS DISTINCT FROM __ys_choice.raw "
        "AND TRY(CAST(__ys_choice.v AS HUGEINT) + 1) IS DISTINCT FROM __ys_choice.raw "
        "ELSE TRUE END",
        *restrictions,
    ]
    where = " AND ".join(f"({condition})" for condition in conditions)
    return (
        "(SELECT CASE WHEN COUNT(*) = 1 THEN ANY_VALUE(__ys_matches.v) END FROM "
        "(SELECT DISTINCT __ys_choice.v FROM "
        f"(SELECT __ys_input.raw, {typed} AS v "
        f"FROM (VALUES {rows}) AS __ys_input(raw)) AS __ys_choice WHERE {where}) AS __ys_matches)"
    )
