"""Shared SQLGlot parsing helpers and failure policy.

Only ``SqlglotError`` represents malformed SQL that callers may safely treat as
a best-effort parse miss. Configuration errors (for example an unknown dialect)
and implementation bugs deliberately propagate instead of being hidden by SQL
fallback paths.
"""

from __future__ import annotations

from functools import lru_cache

import sqlglot
from sqlglot import exp
from sqlglot.errors import SqlglotError


@lru_cache(maxsize=4096)
def _parse_fragment_cached(sql: str, dialect: str) -> exp.Expression:
    """Parse and cache an immutable-by-convention SQL fragment."""
    return sqlglot.parse_one(sql, dialect=dialect)


def parse_fragment(sql: str, dialect: str) -> exp.Expression:
    """Return a fresh, mutable expression parsed from ``sql``.

    SQLGlot expressions carry parent pointers, so callers must never mutate the
    cached tree directly. Copying the cached expression preserves the existing
    generator behavior without repeating the expensive parse.
    """
    return _parse_fragment_cached(sql, dialect).copy()


def parse_policy_fragment(sql: str, dialect: str) -> exp.Expression:
    """Preserve the DuckDB date_diff contract when a policy runs on PostgreSQL."""
    parsed = parse_fragment(sql, dialect)
    if dialect != "postgres" or not parsed.find(exp.DateDiff):
        return parsed

    # SQLGlot's PostgreSQL reader interprets the arguments as (end, start,
    # unit). Check the actual first argument before the DuckDB reader turns
    # bare identifiers into units, then bind the dates in DuckDB order.
    if any(not diff.this.is_string for diff in parsed.find_all(exp.DateDiff)):
        raise ValueError("PostgreSQL date_diff policies require a literal unit")
    parsed = parse_fragment(sql, "duckdb")
    for diff in reversed(list(parsed.find_all(exp.DateDiff))):
        part = diff.unit.name.lower()
        unit = part.removesuffix("s")
        # A date boundary is observable even if only one microsecond elapsed.
        # Weeks are complete seven-day intervals between the two dates.
        years = "(extract(year from finish) - extract(year from begin_at))"
        days = "(cast(finish as date) - cast(begin_at as date))"
        if unit == "year":
            formula = years
        elif unit in {"month", "quarter"}:
            factor = 12 if unit == "month" else 4
            formula = f"{years} * {factor} + extract({unit} from finish) - extract({unit} from begin_at)"
        elif unit == "day":
            formula = days
        elif unit == "week":
            formula = f"trunc({days} / 7.0)"
        else:
            scales = {
                "hour": "/ 3600",
                "minute": "/ 60",
                "second": "",
                "millisecond": "* 1000",
                "microsecond": "* 1000000",
            }
            if unit not in scales:
                raise ValueError(f"Unsupported PostgreSQL date_diff policy unit: {part}")
            grain = unit + "s" if unit in {"millisecond", "microsecond"} else unit

            def boundary(value: str) -> str:
                # DuckDB truncates hours in local time, resolving a repeated
                # hour to standard time. COALESCE promotes the result back to
                # timestamptz only when the input has a zone. Finer units keep
                # both instants distinct. Adding zero promotes DATE to plain
                # timestamp instead of PostgreSQL's default timestamptz.
                if grain == "hour":
                    return f"coalesce(date_trunc('hour', cast({value} as timestamp)), {value})"
                return f"date_trunc('{grain}', {value} + interval '0 seconds')"

            formula = f"extract(epoch from ({boundary('finish')} - {boundary('begin_at')})) {scales[unit]}"
        replacement = parse_fragment(f"cast({formula} as bigint)", "postgres")
        for column in list(replacement.find_all(exp.Column)):
            column.replace((diff.expression if column.name == "begin_at" else diff.this).copy())
        if diff is parsed:
            parsed = replacement
        else:
            diff.replace(replacement)
    return parsed


def try_parse_fragment(sql: str, dialect: str) -> exp.Expression | None:
    """Best-effort parse for optional analysis.

    ``None`` means the input is syntactically invalid. Unknown dialects and
    unexpected runtime failures are not input errors and therefore propagate.
    """
    try:
        return parse_fragment(sql, dialect)
    except SqlglotError:
        return None
