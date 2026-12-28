"""Template rendering for SQL fields."""

from jinja2 import TemplateError, TemplateSyntaxError, Undefined, pass_context
from jinja2.exceptions import SecurityError as JinjaSecurityError
from jinja2.sandbox import ImmutableSandboxedEnvironment

_BACKSLASH_ESCAPE_DIALECTS = frozenset(
    {
        "mysql",
        "bigquery",
        "spark",
        "databricks",
        "hive",
        "clickhouse",
        "snowflake",
        "athena",
        "doris",
        "starrocks",
        "redshift",
    }
)


class _SafeTemplateEnvironment(ImmutableSandboxedEnvironment):
    """Sandboxed Jinja environment that fails closed on any unsafe attribute access."""

    def unsafe_undefined(self, obj, attribute):
        raise JinjaSecurityError(f"access to attribute {attribute!r} of {type(obj).__name__!r} object is unsafe.")


def _format_sql_string_literal(value: str, dialect: str | None = None) -> str:
    """Format a string as a dialect-safe SQL literal."""
    from sqlglot import exp

    # Redshift defaults to standard_conforming_strings=on; SQLGlot emits \'
    # for Redshift which can break out under standard conforming strings.
    if dialect and dialect.lower() == "redshift":
        return "'" + value.replace("'", "''") + "'"
    return exp.Literal.string(value).sql(dialect=dialect)


def _substitute_markers_in_sql(rendered: str, outputs: dict, dialect: str | None = None) -> str:
    """Substitute captured opaque markers using SQL-tokenizer-aware quoting."""
    import math

    from sqlglot import Dialect, exp, parse_one
    from sqlglot.errors import TokenError
    from sqlglot.tokens import TokenType

    try:
        tokens = Dialect.get_or_raise(dialect).tokenize(rendered)
    except TokenError as exc:
        raise ValueError("Invalid SQL quoting in parameter template") from exc

    dialect_name = (dialect or "").lower()
    replacements = {}
    literal_values = {}
    for marker, entry in outputs.items():
        value, parameter, raw_placeholder = entry
        start = rendered.find(marker)
        token = next((token for token in tokens if token.start <= start <= token.end), None)
        if token is None or marker not in token.text:
            raise ValueError("Parameter output requires a SQL value context")
        if raw_placeholder is not None:
            if token.token_type in {TokenType.STRING, TokenType.BYTE_STRING}:
                key = (token.start, token.end + 1)
                literal_values[key] = literal_values.get(key, token.text).replace(marker, raw_placeholder)
            elif token.token_type == TokenType.VAR and token.text == marker:
                replacements[(token.start, token.end + 1)] = raw_placeholder
            else:
                raise ValueError("Parameter output requires a SQL value context")
            continue
        if isinstance(value, Undefined):
            raise ValueError("Template output must be a scalar SQL value")
        if parameter is not None:
            formatted = parameter.format_value(value, dialect=dialect)
        elif isinstance(value, bool):
            formatted = "TRUE" if value else "FALSE"
        elif isinstance(value, (int, float)):
            if not math.isfinite(value):
                raise ValueError("Invalid numeric template value")
            formatted = str(value)
        elif value is None:
            formatted = "NULL"
        elif isinstance(value, str):
            formatted = _format_sql_string_literal(value, dialect=dialect)
        else:
            raise ValueError("Template output must be a scalar SQL value")
        if token.token_type in {TokenType.STRING, TokenType.BYTE_STRING}:
            # Tokenization is dialect-aware and decodes the entire original
            # literal, including static escaped quotes before an interpolation.
            # Rebuild it as an ordinary literal so subsequent SQLGlot rewrites
            # never pass caller content through lossy ByteString serialization.
            prefix = rendered[token.start : start]
            if token.token_type == TokenType.BYTE_STRING or dialect_name in _BACKSLASH_ESCAPE_DIALECTS:
                if (len(prefix) - len(prefix.rstrip("\\"))) % 2:
                    raise ValueError("Parameter output cannot follow an unpaired SQL escape character")
            if parameter is None and isinstance(value, str):
                text_value = value
            else:
                parsed_value = parse_one(formatted, read=dialect)
                text_value = (
                    parsed_value.this if isinstance(parsed_value, exp.Literal) and parsed_value.is_string else formatted
                )
            key = (token.start, token.end + 1)
            literal_values[key] = literal_values.get(key, token.text).replace(marker, text_value)
        elif token.token_type == TokenType.VAR and token.text == marker:
            replacements[(token.start, token.end + 1)] = formatted
        else:
            raise ValueError("Parameter output requires a SQL value context")
    for key, value in literal_values.items():
        replacements[key] = _format_sql_string_literal(value, dialect=dialect)
    for (start, end), replacement in sorted(replacements.items(), reverse=True):
        rendered = rendered[:start] + replacement + rendered[end:]
    return rendered


def render_parameter_template(sql: str, context: dict, parameters: dict, dialect: str | None = None) -> str:
    """Keep Jinja control values raw while formatting every emitted SQL value.

    Opaque output markers let us determine the actual SQL quoting context after
    conditionals and loops run, without letting parameter content affect it.
    The generic trusted SQL renderer below intentionally retains its raw API.
    """
    import json
    import uuid

    from sqlctx.runtime import native_authoring

    if native_authoring():
        from sqlctx.rust_bridge import get_rust_module

        definitions = [param.model_dump(mode="json") for param in parameters.values()]
        return get_rust_module().render_catalog_template(
            sql, json.dumps(definitions), json.dumps(context, allow_nan=False), dialect or "duckdb"
        )

    from jinja2 import nodes
    from jinja2.visitor import NodeTransformer

    marker_prefix = "sqlctx_value_" + uuid.uuid4().hex + "_"
    emit_filter = "_sqlctx_emit_" + uuid.uuid4().hex
    outputs = {}

    # This filter mutates outputs. Constant folding would capture markers for
    # untaken branches or reuse one marker across multiple loop iterations.
    @pass_context
    def capture(_context, value, name):
        marker = marker_prefix + str(len(outputs)) + "_end"
        if isinstance(value, Undefined) and name is not None and name not in parameters and name not in context:
            outputs[marker] = (value, None, f"{{{{ {name} }}}}")
        else:
            outputs[marker] = (value, parameters.get(name), None)
        return marker

    class FormatOutputs(NodeTransformer):
        def visit_Output(self, node, *args, **kwargs):  # noqa: N802 - Jinja visitor API
            node.nodes = [
                child
                if isinstance(child, nodes.TemplateData)
                else nodes.Filter(
                    child,
                    emit_filter,
                    [nodes.Const(child.name if isinstance(child, nodes.Name) else None)],
                    [],
                    None,
                    None,
                )
                for child in node.nodes
            ]
            return node

    env = _SafeTemplateEnvironment(autoescape=False)
    env.globals.clear()
    env.filters[emit_filter] = capture
    try:
        tree = FormatOutputs().visit(env.parse(sql))
        template = env.template_class.from_code(env, env.compile(tree), env.globals, None)
        rendered = template.render(**context)
    except TemplateSyntaxError as exc:
        raise ValueError(f"Template syntax error: {exc}") from exc
    except JinjaSecurityError as exc:
        from sqlctx.core.semantic_layer import SecurityError

        raise SecurityError(f"Unsafe template expression: {exc}") from exc
    except TemplateError as exc:
        raise ValueError(f"Template error: {exc}") from exc

    return _substitute_markers_in_sql(rendered, outputs, dialect=dialect)


class SQLTemplateRenderer:
    """Renderer for Jinja2 templates in SQL fields.

    Integrates with the parameter system to provide templating in SQL expressions.
    """

    def __init__(self):
        """Initialize template environment with SQL-friendly settings."""
        self.env = _SafeTemplateEnvironment(
            # Use different delimiters to avoid conflicts with SQL
            variable_start_string="{{",
            variable_end_string="}}",
            block_start_string="{%",
            block_end_string="%}",
            comment_start_string="{#",
            comment_end_string="#}",
            # Don't auto-escape since we're generating SQL
            autoescape=False,
        )
        self.env.globals.clear()

    def render(self, template_str: str, context: dict) -> str:
        """Render a Jinja template with given context.

        Args:
            template_str: Template string with Jinja syntax
            context: Dictionary of variables to make available in template

        Returns:
            Rendered SQL string

        Raises:
            ValueError: If template has syntax errors
            SecurityError: If template violates sandbox restrictions

        Examples:
            >>> renderer = SQLTemplateRenderer()
            >>> renderer.render("SELECT * FROM {{ table }}", {"table": "orders"})
            'SELECT * FROM orders'
            >>> renderer.render("{% if active %}status = 'active'{% endif %}", {"active": True})
            "status = 'active'"
        """
        try:
            template = self.env.from_string(template_str)
            return template.render(**context)
        except TemplateSyntaxError as e:
            raise ValueError(f"Template syntax error: {e}") from e
        except JinjaSecurityError as e:
            from sqlctx.core.semantic_layer import SecurityError

            raise SecurityError(f"Unsafe template expression: {e}") from e
        except TemplateError as e:
            raise ValueError(f"Template error: {e}") from e

    def is_template(self, sql: str) -> bool:
        """Check if a SQL string contains Jinja template syntax.

        Args:
            sql: SQL string to check

        Returns:
            True if string contains Jinja syntax
        """
        return any(marker in sql for marker in ["{{", "{%", "{#"])

    def render_if_template(self, sql: str, context: dict) -> str:
        """Render SQL only if it contains template syntax.

        Args:
            sql: SQL string that may contain templates
            context: Template context

        Returns:
            Rendered SQL if template found, otherwise original SQL
        """
        if self.is_template(sql):
            return self.render(sql, context)
        return sql


# Global renderer instance
_renderer = SQLTemplateRenderer()


def render_sql_template(sql: str, context: dict) -> str:
    """Render a SQL template with context.

    Args:
        sql: SQL string potentially containing Jinja templates
        context: Dictionary of variables for template

    Returns:
        Rendered SQL string
    """
    return _renderer.render_if_template(sql, context)


def is_sql_template(sql: str) -> bool:
    """Check if SQL contains Jinja template syntax.

    Args:
        sql: SQL string to check

    Returns:
        True if contains Jinja syntax
    """
    return _renderer.is_template(sql)
