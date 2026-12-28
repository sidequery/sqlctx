"""Time intelligence for semantic metrics."""

from typing import Literal

from pydantic import BaseModel, Field, field_validator

TimeComparisonType = Literal[
    "yoy",  # Year over year
    "mom",  # Month over month
    "wow",  # Week over week
    "dod",  # Day over day
    "qoq",  # Quarter over quarter
    "prior_period",  # vs previous period (dynamic)
]

TimeOffsetUnit = Literal["day", "week", "month", "quarter", "year"]


class TimeComparison(BaseModel):
    """Time comparison configuration for metrics.

    Examples:
    - YoY growth: TimeComparison(type="yoy", metric="revenue")
    - MoM change: TimeComparison(type="mom", metric="orders")
    - Custom offset: TimeComparison(type="prior_period", offset=7, offset_unit="day")
    """

    type: TimeComparisonType = Field(description="Type of time comparison")
    metric: str = Field(description="Base metric to compare")

    # For custom offsets
    offset: int | None = Field(None, description="Custom offset amount")
    offset_unit: TimeOffsetUnit | None = Field(None, description="Custom offset unit")

    # Calculation type
    calculation: Literal["difference", "percent_change", "ratio"] = Field(
        "percent_change", description="How to calculate the comparison"
    )

    @field_validator("offset")
    @classmethod
    def validate_offset_not_zero(cls, v: int | None) -> int | None:
        """Validate that offset is not zero.

        Zero offset would mean comparing a period to itself, which doesn't
        make practical sense for time comparisons. Users should explicitly
        get an error rather than having their input silently changed.
        """
        if v == 0:
            raise ValueError(
                "offset cannot be 0. Time comparisons require a non-zero offset "
                "to compare against a different time period. Use offset >= 1 for "
                "past comparisons or offset <= -1 for future comparisons."
            )
        return v

    @property
    def offset_interval(self) -> tuple[int, str]:
        """Get the offset interval for this comparison.

        Returns:
            (amount, unit) tuple for SQL INTERVAL
        """
        # Default offsets for standard comparisons
        offsets = {
            "dod": (1, "day"),
            "wow": (1, "week"),
            "mom": (1, "month"),
            "qoq": (1, "quarter"),
            "yoy": (1, "year"),
            "prior_period": (1, "day"),  # Default, should be overridden
        }
        default_amount, default_unit = offsets[self.type]
        amount = self.offset if self.offset is not None else default_amount
        unit = self.offset_unit if self.offset_unit is not None else default_unit
        return (amount, unit)

    def get_sql_offset(self) -> str:
        """Get SQL INTERVAL expression for this comparison."""
        amount, unit = self.offset_interval
        if unit == "quarter":
            amount, unit = amount * 3, "month"
        return f"INTERVAL '{amount} {unit}'"


class TrailingPeriod(BaseModel):
    """Trailing/rolling period configuration.

    Examples:
    - Last 7 days: TrailingPeriod(amount=7, unit="day")
    - Last 3 months: TrailingPeriod(amount=3, unit="month")
    """

    amount: int = Field(description="Number of periods")
    unit: TimeOffsetUnit = Field(description="Period unit")

    def get_sql_interval(self) -> str:
        """Get SQL INTERVAL expression."""
        amount, unit = self.amount, self.unit
        if unit == "quarter":
            amount, unit = amount * 3, "month"
        return f"INTERVAL '{amount} {unit}'"


def _safe_float_divide(numerator: str, denominator: str, dialect: str = "duckdb") -> str:
    """Emit float-safe division that avoids integer truncation on PostgreSQL / T-SQL."""
    if dialect == "bigquery":
        return f"SAFE_DIVIDE(CAST({numerator} AS FLOAT64), NULLIF({denominator}, 0))"
    float_type = "FLOAT" if dialect in ("tsql", "mssql") else "DOUBLE PRECISION"
    return f"(CAST({numerator} AS {float_type}) / NULLIF({denominator}, 0))"


def generate_time_comparison_sql(
    comparison: TimeComparison,
    current_metric_sql: str,
    time_dimension: str,
    *,
    dialect: str = "duckdb",
) -> str:
    """Generate SQL for time comparison metric.

    Args:
        comparison: Time comparison configuration
        current_metric_sql: SQL for current period metric
        time_dimension: Time dimension column name
        dialect: Target SQL dialect (default: duckdb)

    Returns:
        SQL expression for the comparison calculation
    """
    amount, _unit = comparison.offset_interval
    if amount < 0:
        lead_count = abs(amount)
        fn_args = f"{current_metric_sql}, {lead_count}" if lead_count != 1 else current_metric_sql
        offset_metric_sql = f"""
            LEAD({fn_args}) OVER (
                ORDER BY {time_dimension}
            )
        """.strip()
    else:
        fn_args = f"{current_metric_sql}, {amount}" if amount != 1 else current_metric_sql
        offset_metric_sql = f"""
            LAG({fn_args}) OVER (
                ORDER BY {time_dimension}
            )
        """.strip()

    # Calculate based on type
    if comparison.calculation == "difference":
        return f"({current_metric_sql} - {offset_metric_sql})"
    elif comparison.calculation == "percent_change":
        ratio = _safe_float_divide(f"({current_metric_sql} - {offset_metric_sql})", offset_metric_sql, dialect)
        return f"({ratio} * 100)"
    elif comparison.calculation == "ratio":
        return _safe_float_divide(current_metric_sql, offset_metric_sql, dialect)

    raise ValueError(f"Unknown calculation type: {comparison.calculation}")
