"""Relative date range helper for parsing common date expressions."""

import re


def bigquery_trunc_part(granularity: str) -> str:
    """BigQuery date part for a grain; weeks start Monday as in the other dialects."""
    part = granularity.upper()
    # BigQuery's bare WEEK starts on Sunday.
    return "WEEK(MONDAY)" if part == "WEEK" else part


def _date_trunc(granularity: str, column_expr: str, dialect: str) -> str:
    """Generate dialect-specific DATE_TRUNC expression."""
    if dialect == "bigquery":
        return f"DATE_TRUNC({column_expr}, {bigquery_trunc_part(granularity)})"
    else:
        return f"DATE_TRUNC('{granularity}', {column_expr})"


def _interval(count: int, unit: str, dialect: str) -> str:
    """Generate dialect-appropriate SQL INTERVAL literal."""
    if dialect == "bigquery":
        return f"INTERVAL {count} {unit.upper()}"
    suffix = "s" if count != 1 else ""
    return f"INTERVAL '{count} {unit}{suffix}'"


def _day_offset(count: int, sign: str, dialect: str) -> str:
    """Generate dialect-appropriate CURRENT_DATE +/- N days expression."""
    if dialect == "bigquery":
        return f"CURRENT_DATE {sign} INTERVAL {count} DAY"
    return f"CURRENT_DATE {sign} {count}"


class RelativeDateRange:
    """Helper for parsing and converting relative date expressions to SQL.

    Supports expressions like:
    - "last 7 days", "last 30 days"
    - "this week", "last week", "next week"
    - "this month", "last month", "next month", "next 3 months"
    - "this quarter", "last quarter", "next quarter", "next 2 quarters"
    - "this year", "last year", "next year", "next 2 years"
    - "today", "yesterday", "tomorrow"
    """

    # Patterns that don't need DATE_TRUNC: (regex, callable(groups, dialect) -> sql)
    SIMPLE_PATTERNS = {
        r"^today$": lambda _g, _d: "CURRENT_DATE",
        r"^yesterday$": lambda _g, d: _day_offset(1, "-", d),
        r"^tomorrow$": lambda _g, d: _day_offset(1, "+", d),
        r"^last (\d+) day(?:s)?$": lambda g, d: _day_offset(int(g[0]), "-", d),
        r"^last (\d+) week(?:s)?$": lambda g, d: _day_offset(int(g[0]) * 7, "-", d),
        r"^next (\d+) day(?:s)?$": lambda g, d: _day_offset(int(g[0]), "+", d),
        r"^next (\d+) week(?:s)?$": lambda g, d: _day_offset(int(g[0]) * 7, "+", d),
    }

    # Patterns that need DATE_TRUNC - return (granularity, func(groups, dialect) -> template)
    # Template uses {trunc} as placeholder for the DATE_TRUNC expression
    TRUNC_PATTERNS = {
        r"^last (\d+) month(?:s)?$": ("month", lambda g, d: f"{{trunc}} - {_interval(int(g[0]), 'month', d)}"),
        r"^last (\d+) quarter(?:s)?$": ("quarter", lambda g, d: f"{{trunc}} - {_interval(int(g[0]) * 3, 'month', d)}"),
        r"^last (\d+) year(?:s)?$": ("year", lambda g, d: f"{{trunc}} - {_interval(int(g[0]), 'year', d)}"),
        r"^next (\d+) month(?:s)?$": ("month", lambda g, d: f"{{trunc}} + {_interval(int(g[0]), 'month', d)}"),
        r"^next (\d+) quarter(?:s)?$": ("quarter", lambda g, d: f"{{trunc}} + {_interval(int(g[0]) * 3, 'month', d)}"),
        r"^next (\d+) year(?:s)?$": ("year", lambda g, d: f"{{trunc}} + {_interval(int(g[0]), 'year', d)}"),
        r"^this week$": ("week", lambda _g, _d: "{trunc}"),
        r"^last week$": ("week", lambda _g, d: f"{{trunc}} - {_interval(1, 'week', d)}"),
        r"^next week$": ("week", lambda _g, d: f"{{trunc}} + {_interval(1, 'week', d)}"),
        r"^this month$": ("month", lambda _g, _d: "{trunc}"),
        r"^last month$": ("month", lambda _g, d: f"{{trunc}} - {_interval(1, 'month', d)}"),
        r"^next month$": ("month", lambda _g, d: f"{{trunc}} + {_interval(1, 'month', d)}"),
        r"^this quarter$": ("quarter", lambda _g, _d: "{trunc}"),
        r"^last quarter$": ("quarter", lambda _g, d: f"{{trunc}} - {_interval(3, 'month', d)}"),
        r"^next quarter$": ("quarter", lambda _g, d: f"{{trunc}} + {_interval(3, 'month', d)}"),
        r"^this year$": ("year", lambda _g, _d: "{trunc}"),
        r"^last year$": ("year", lambda _g, d: f"{{trunc}} - {_interval(1, 'year', d)}"),
        r"^next year$": ("year", lambda _g, d: f"{{trunc}} + {_interval(1, 'year', d)}"),
    }

    @classmethod
    def parse(cls, expr: str, dialect: str = "duckdb") -> str | None:
        """Parse a relative date expression to SQL.

        Args:
            expr: Relative date expression (e.g., "last 7 days")
            dialect: SQL dialect for DATE_TRUNC and INTERVAL syntax (default: duckdb)

        Returns:
            SQL date expression or None if not recognized
        """
        expr = expr.lower().strip()

        # Check simple patterns first
        for pattern, sql_func in cls.SIMPLE_PATTERNS.items():
            match = re.match(pattern, expr)
            if match:
                return sql_func(match.groups(), dialect)

        # Check patterns that need DATE_TRUNC
        for pattern, (granularity, template_func) in cls.TRUNC_PATTERNS.items():
            match = re.match(pattern, expr)
            if match:
                trunc = _date_trunc(granularity, "CURRENT_DATE", dialect)
                template = template_func(match.groups(), dialect)
                return template.replace("{trunc}", trunc)

        return None

    @classmethod
    def to_range(cls, expr: str, column: str = "date_col", dialect: str = "duckdb") -> str | None:
        """Convert relative date expression to a SQL range filter.

        Args:
            expr: Relative date expression
            column: Column name to filter on
            dialect: SQL dialect for DATE_TRUNC and INTERVAL syntax (default: duckdb)

        Returns:
            SQL WHERE clause expression or None if not recognized
        """
        expr = expr.lower().strip()

        # "last N days/weeks" (numeric only) - open-ended lower bound (>= now - N)
        if re.match(r"^last\s+\d+\s+(?:day|week)s?$", expr):
            sql_expr = cls.parse(expr, dialect)
            if sql_expr:
                return f"{column} >= {sql_expr}"

        # "next N days/weeks" (numeric only) - forward window from today (now .. now + N).
        # Numeric-only so a bare "next week"/"next day" falls through to the bounded branch.
        if re.match(r"^next\s+\d+\s+(?:day|week)s?$", expr):
            sql_expr = cls.parse(expr, dialect)
            if sql_expr:
                return f"{column} >= CURRENT_DATE AND {column} <= {sql_expr}"

        # "this/last/next [N] week/month/quarter/year" - bounded range spanning N periods.
        period_match = re.match(r"^(this|last|next)\s+(?:(\d+)\s+)?(week|month|quarter|year)s?$", expr)
        if period_match:
            direction = period_match.group(1)
            explicit_count = period_match.group(2)
            unit = period_match.group(3)
            if direction == "next" and explicit_count is not None:
                start_sql = cls.parse(f"next {unit}", dialect)
            else:
                start_sql = cls.parse(expr, dialect)
            if start_sql:
                count = int(explicit_count) if explicit_count else 1
                if unit == "week":
                    width_sql = _interval(count, "week", dialect)
                elif unit == "year":
                    width_sql = _interval(count, "year", dialect)
                else:
                    months = count if unit == "month" else count * 3
                    width_sql = _interval(months, "month", dialect)
                return f"{column} >= {start_sql} AND {column} < {start_sql} + {width_sql}"

        # Single-day expressions use half-open [start, start + 1 day) so both
        # DATE and TIMESTAMP columns include all times on that calendar day.
        if expr == "today":
            return f"{column} >= CURRENT_DATE AND {column} < {_day_offset(1, '+', dialect)}"
        if expr == "yesterday":
            return f"{column} >= {_day_offset(1, '-', dialect)} AND {column} < CURRENT_DATE"
        if expr == "tomorrow":
            return f"{column} >= {_day_offset(1, '+', dialect)} AND {column} < {_day_offset(2, '+', dialect)}"

        return None

    @classmethod
    def is_relative_date(cls, expr: str) -> bool:
        """Check if expression is a recognized relative date.

        Args:
            expr: Expression to check

        Returns:
            True if recognized as relative date expression
        """
        return cls.parse(expr) is not None
