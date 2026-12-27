"""Parameter definitions for dynamic query input.

DEPRECATED: Parameters are deprecated in favor of using Jinja templates directly.
Use Jinja variables and filters for dynamic SQL generation instead.

Parameters will be removed in a future version.
"""

import math
import re
import uuid
import warnings
from typing import Any, Literal

from pydantic import BaseModel, Field

_UNQUOTED_IDENTIFIER_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*(\.[A-Za-z_][A-Za-z0-9_]*)*$")
_YESNO_TRUE = frozenset({"true", "1", "yes", "on", "y", "t"})
_YESNO_FALSE = frozenset({"false", "0", "no", "off", "n", "f"})
_SIMPLE_PARAM_RE = re.compile(r"\{\{\s*([A-Za-z_][A-Za-z0-9_]*)\s*\}\}")


def _in_allowed_values(value: Any, allowed_values: list[Any]) -> bool:
    """Membership check that distinguishes bool from int/float."""
    for allowed in allowed_values:
        if isinstance(value, bool) != isinstance(allowed, bool):
            continue
        if value == allowed:
            return True
    return False


class Parameter(BaseModel):
    """Parameter definition for user input.

    DEPRECATED: Use Jinja templates instead of Parameters.

    Parameters can be referenced in filters, SQL expressions, and metric definitions
    to create dynamic, user-configurable queries.
    """

    name: str = Field(..., description="Unique parameter name")
    type: Literal["string", "number", "date", "unquoted", "yesno"] = Field(..., description="Parameter data type")
    description: str | None = Field(None, description="Human-readable description")
    label: str | None = Field(None, description="Display label for UI")

    # Default value
    default_value: Any = Field(None, description="Default value if not provided")

    # For string/number types with limited options
    allowed_values: list[Any] | None = Field(None, description="List of allowed values (for dropdown/select)")

    # For date parameters
    default_to_today: bool = Field(False, description="Default to current date (for date parameters)")

    def __init__(self, **data):
        warnings.warn(
            "Parameters are deprecated. Use Jinja templates directly for dynamic SQL generation.",
            DeprecationWarning,
            stacklevel=2,
        )
        super().__init__(**data)

    def __hash__(self) -> int:
        return hash(self.name)

    def _default(self) -> Any:
        if self.default_to_today and self.type == "date":
            from datetime import date

            return date.today().isoformat()
        return self.default_value

    def format_value(self, value: Any, dialect: str | None = None) -> str:
        """Format parameter value for SQL interpolation.

        Args:
            value: Raw parameter value
            dialect: Optional SQL dialect for string literal escaping

        Returns:
            Formatted value safe for SQL

        Raises:
            ValueError: If value is invalid for parameter type or outside allowed_values
        """
        value = self._validated_value(value)
        if value is None:
            return "NULL"
        if self.type in {"string", "date"}:
            from sqlctx.runtime import native_authoring

            if native_authoring():
                from sqlctx.rust_bridge import get_rust_module

                return get_rust_module().catalog_literal(str(value), dialect or "duckdb")

            from sqlctx.core.template import _format_sql_string_literal

            # Dialects differ on backslash escaping; let their literal generator
            # preserve the value. Date coercion remains the database's job.
            return _format_sql_string_literal(str(value), dialect=dialect)
        if self.type == "yesno":
            return "TRUE" if value else "FALSE"
        return str(value)

    def _validated_value(self, value: Any) -> Any:
        """Return the same validated scalar to the Python and native SQL lexers."""
        if value is None:
            value = self._default()

        if value is None:
            if self.allowed_values is not None and not _in_allowed_values(None, self.allowed_values):
                raise ValueError(f"Parameter '{self.name}' value None is not in allowed_values")
            if self.type == "unquoted":
                raise ValueError(f"Unquoted parameter '{self.name}' cannot be None")
            return None

        if self.type in {"string", "date"}:
            if self.allowed_values is not None and not _in_allowed_values(value, self.allowed_values):
                raise ValueError(f"Parameter '{self.name}' value {value!r} is not in allowed_values")
            return str(value)
        elif self.type == "number":
            # Reject booleans (bool is a subclass of int in Python) and non-finite floats.
            if isinstance(value, bool):
                raise ValueError(f"Numeric parameter must not be bool, got {value!r}")
            if isinstance(value, (int, float)):
                if not math.isfinite(value):
                    raise ValueError(f"Invalid numeric value: {value}")
                numeric_value: int | float = value
            elif isinstance(value, str):
                try:
                    parsed = float(value)
                except (ValueError, TypeError) as e:
                    raise ValueError(f"Invalid numeric parameter value: {value}") from e
                if not math.isfinite(parsed):
                    raise ValueError(f"Invalid numeric value: {value}")
                numeric_value = parsed
            else:
                raise ValueError(f"Numeric parameter must be int, float, or numeric string, got {type(value).__name__}")
            if self.allowed_values is not None and not (
                _in_allowed_values(value, self.allowed_values) or _in_allowed_values(numeric_value, self.allowed_values)
            ):
                raise ValueError(f"Parameter '{self.name}' value {value!r} is not in allowed_values")
            return numeric_value
        elif self.type == "unquoted":
            # Unquoted (for table names, column names, etc.)
            # This is inherently dangerous - validate against strict identifier regex.
            if not isinstance(value, str) or not _UNQUOTED_IDENTIFIER_RE.fullmatch(value):
                raise ValueError(
                    f"Unquoted parameter must be alphanumeric identifier with underscores/dots only: {value!r}"
                )
            if self.allowed_values is not None and not _in_allowed_values(value, self.allowed_values):
                raise ValueError(f"Parameter '{self.name}' value {value!r} is not in allowed_values")
            return value
        elif self.type == "yesno":
            if isinstance(value, bool):
                bool_value = value
            elif isinstance(value, str):
                lowered = value.strip().lower()
                if lowered in _YESNO_TRUE:
                    bool_value = True
                elif lowered in _YESNO_FALSE:
                    bool_value = False
                else:
                    raise ValueError(f"Invalid yesno parameter value: {value!r}")
            elif isinstance(value, int) and value in (0, 1):
                bool_value = bool(value)
            else:
                raise ValueError(f"Invalid yesno parameter value: {value!r}")
            if self.allowed_values is not None and not (
                _in_allowed_values(value, self.allowed_values) or _in_allowed_values(bool_value, self.allowed_values)
            ):
                raise ValueError(f"Parameter '{self.name}' value {value!r} is not in allowed_values")
            return bool_value
        else:
            if self.allowed_values is not None and not _in_allowed_values(value, self.allowed_values):
                raise ValueError(f"Parameter '{self.name}' value {value!r} is not in allowed_values")
            return str(value)


class _ResolvedFilter(str):
    """A consumption-contract predicate whose parameters have already been bound."""


class ParameterSet:
    """Collection of parameter values for a query execution."""

    def __init__(
        self, parameters: dict[str, Parameter], values: dict[str, Any] | None = None, dialect: str | None = None
    ):
        """Initialize parameter set.

        Args:
            parameters: Available parameters
            values: User-provided values
        """
        self.parameters = parameters
        self.values = values or {}
        self.dialect = dialect

    def get(self, name: str) -> Any:
        """Get parameter value.

        Args:
            name: Parameter name

        Returns:
            Parameter value (user-provided or default)

        Raises:
            KeyError: If parameter doesn't exist
        """
        if name not in self.parameters:
            raise KeyError(f"Parameter {name} not found")

        param = self.parameters[name]

        # Check if user provided value
        if name in self.values:
            return self.values[name]

        return param._default()

    def format(self, name: str) -> str:
        """Get formatted parameter value for SQL.

        Args:
            name: Parameter name

        Returns:
            Formatted SQL value
        """
        param = self.parameters[name]
        value = self.get(name)
        return param.format_value(value, dialect=self.dialect)

    def interpolate(self, sql: str, *, allow_templates: bool = True) -> str:
        """Interpolate parameters into SQL string.

        Supports both simple {{ parameter_name }} and full Jinja templates.
        All template interpolation is routed through SQL-tokenizer-aware
        rendering so placeholders inside SQL string literals cannot invert
        quotes. When ``self.parameters`` is empty, returns ``sql`` untouched
        without invoking Jinja.

        Args:
            sql: SQL with parameter placeholders or templates
            allow_templates: When False, never invoke Jinja control/expression
                evaluation; only substitute declared ``{{ param_name }}``
                placeholders via SQL-tokenizer-aware marker replacement.

        Returns:
            SQL with parameters interpolated
        """
        from sqlctx.core.template import _substitute_markers_in_sql, is_sql_template, render_parameter_template

        if isinstance(sql, _ResolvedFilter) or not self.parameters or not is_sql_template(sql):
            return sql

        # Simple placeholders share validation and preserve unknown names even
        # when native authoring is selected. Only authored expressions need Jinja.
        if not allow_templates or not is_sql_template(_SIMPLE_PARAM_RE.sub("", sql)):
            marker_prefix = "sqlctx_value_" + uuid.uuid4().hex + "_"
            outputs: dict[str, tuple[Any, Parameter, None]] = {}

            def replace_known(match: re.Match[str]) -> str:
                param_name = match.group(1)
                if param_name not in self.parameters:
                    return match.group(0)
                marker = marker_prefix + str(len(outputs)) + "_end"
                outputs[marker] = (self.get(param_name), self.parameters[param_name], None)
                return marker

            rendered = _SIMPLE_PARAM_RE.sub(replace_known, sql)
            if not outputs:
                return sql
            from sqlctx.runtime import native_authoring

            if native_authoring():
                # Use the native SQL lexer without exposing the original template
                # text to MiniJinja. Only our generated names become expressions.
                escaped = marker_prefix + "brace"
                rendered = rendered.replace("{", escaped)
                definitions = {}
                context = {}
                for marker, (value, param, _) in outputs.items():
                    value = param._validated_value(value)
                    if value is None:
                        expression = "(none)"
                    else:
                        expression = marker
                        # The original allowlist was checked before coercion.
                        # Only pass the normalized type and value to the lexer.
                        definitions[marker] = Parameter.model_construct(name=marker, type=param.type)
                        context[marker] = value
                    rendered = rendered.replace(marker, "{{ " + expression + " }}")
                return render_parameter_template(rendered, context, definitions, dialect=self.dialect).replace(
                    escaped, "{"
                )
            return _substitute_markers_in_sql(rendered, outputs, dialect=self.dialect)

        context = {name: self.get(name) for name in self.parameters}
        return render_parameter_template(sql, context, self.parameters, dialect=self.dialect)
