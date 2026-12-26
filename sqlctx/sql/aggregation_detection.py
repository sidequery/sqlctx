"""Shared SQL aggregate-expression detection helpers."""

from __future__ import annotations

import re
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from sqlglot import exp

# SQLGlot treats some engine-specific aggregate functions as Anonymous.
# Keep this focused on known aggregate forms we need to support.
_ANONYMOUS_AGGREGATE_FUNCTIONS = {
    "entropy",
    "geometric_mean",
    "kurtosis",
    "mode",
    "product",
    "skewness",
    "weighted_avg",
}

_AGGREGATE_REGEX = re.compile(
    r"\b("
    r"sum|count|avg|min|max|median|stddev|stddev_pop|variance|variance_pop|var_pop|mode|"
    r"quantile|percentile|product|entropy|kurtosis|skewness|geometric_mean|weighted_avg|list"
    r")\s*\(",
    re.IGNORECASE,
)


def expression_has_aggregate(expression: exp.Expression, *, include_windows: bool = False) -> bool:
    """Return True when expression contains an aggregate function in the current scope."""
    from sqlglot import exp

    def _prune(node: exp.Expression) -> bool:
        if isinstance(node, exp.Subquery):
            return True
        if not include_windows and isinstance(node, exp.Window):
            return True
        if node is not expression and isinstance(node, exp.Query):
            return True
        return False

    for node in expression.walk(prune=_prune):
        if _prune(node):
            continue
        if isinstance(node, exp.AggFunc):
            return True
        if isinstance(node, exp.List):
            return True
        if isinstance(node, exp.Anonymous) and (node.name or "").lower() in _ANONYMOUS_AGGREGATE_FUNCTIONS:
            return True

    return False


def sql_has_aggregate(sql_expr: str, dialect: str = "duckdb") -> bool:
    """Return True when SQL expression contains an aggregate function."""
    from sqlctx.runtime import native_authoring

    if native_authoring():
        from sqlctx_rs import sql_has_aggregate as native_has_aggregate

        result = native_has_aggregate(sql_expr, dialect)
        return result if result is not None else bool(_AGGREGATE_REGEX.search(sql_expr))

    import sqlglot
    from sqlglot.errors import SqlglotError

    try:
        parsed = sqlglot.parse_one(sql_expr, read=dialect)
        return expression_has_aggregate(parsed, include_windows=True)
    except SqlglotError:
        return bool(_AGGREGATE_REGEX.search(sql_expr))
