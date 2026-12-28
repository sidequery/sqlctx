"""Security policies for models: access control and row-level filtering.

A ``SecurityPolicy`` attaches to a ``Model`` and declares two independent controls:

- ``access``: a boolean gate. Either a literal ``bool`` or a Jinja boolean
  expression over the ``user`` namespace (e.g. ``"{{ user.role == 'admin' }}"``).
  A falsy result denies the whole query touching that model.
- ``row_filters``: a list of SQL filter templates rendered per-request over the
  same ``user`` namespace (e.g. ``"tenant_id = {{ user.tenant_id }}"``). Each is
  AND-ed into that model's own CTE so rows are scoped before joins/aggregation.

The ONLY template namespace is ``user``. Rendering uses ``StrictUndefined`` so a
row filter referencing an attribute the caller did not supply raises rather than
silently rendering an empty (and therefore unscoped) predicate.
"""

from __future__ import annotations

import math
import re
import uuid
from collections.abc import Mapping
from functools import cache
from typing import Any

from pydantic import BaseModel, Field


class SecurityPolicy(BaseModel):
    """Model-level security policy: access gate plus row-level filters.

    Attributes:
        access: Whether the model may be queried. A literal ``bool`` or a Jinja
            boolean expression over ``user`` (rendered as ``{{ (EXPR) }}`` and
            interpreted truthy/falsy). Defaults to ``True`` (no access restriction).
        row_filters: SQL filter templates rendered per-request over ``user`` and
            AND-ed into the model CTE (row-level security). Defaults to empty.
    """

    access: str | bool = Field(default=True, description="Access gate: bool or Jinja boolean expression over `user`")
    row_filters: list[str] = Field(
        default_factory=list,
        description="Row-level filter templates rendered over `user` and AND-ed into the model CTE",
    )

    def __hash__(self) -> int:
        return hash((self.access, tuple(self.row_filters)))


class _UserNamespace:
    """Key-only read proxy over ``user_attributes`` for Jinja policy templates.

    Does not inherit from ``dict`` or ``Mapping`` so Python mapping methods like
    ``items``, ``get``, ``keys``, and ``values`` never shadow missing attributes
    or evaluate as truthy on ``{}``.
    """

    __slots__ = ("_data",)

    def __init__(self, data: Mapping[str, Any]):
        object.__setattr__(self, "_data", dict(data))

    def __getattr__(self, name: str) -> Any:
        data = object.__getattribute__(self, "_data")
        if name in data:
            return _wrap_user_value(data[name])
        raise AttributeError(name)

    def __getitem__(self, key: str) -> Any:
        data = object.__getattribute__(self, "_data")
        if isinstance(key, str) and key in data:
            return _wrap_user_value(data[key])
        raise KeyError(key)

    def __contains__(self, key: object) -> bool:
        return key in object.__getattribute__(self, "_data")

    def __iter__(self):
        return iter(object.__getattribute__(self, "_data"))

    def __len__(self) -> int:
        return len(object.__getattribute__(self, "_data"))

    def __bool__(self) -> bool:
        return bool(object.__getattribute__(self, "_data"))


def _wrap_user_value(value: Any) -> Any:
    if isinstance(value, Mapping):
        return _UserNamespace(value)
    if isinstance(value, list):
        return [_wrap_user_value(item) for item in value]
    if isinstance(value, tuple):
        return tuple(_wrap_user_value(item) for item in value)
    return value


def _find_case_insensitive_field(items: list[Any], name: str) -> Any | None:
    for item in items:
        if item.name == name:
            return item
    lowered = name.lower()
    for item in items:
        if item.name.lower() == lowered:
            return item
    return None


def enforce_field_visibility(
    graph,
    metrics: list[str] | None,
    dimensions: list[str] | None,
    filters: list[str] | None = None,
    order_by: list[str] | None = None,
    segments: list[str] | None = None,
    *,
    dialect: str | None = None,
    parameters: dict[str, Any] | None = None,
    aliases: dict[str, str] | None = None,
) -> None:
    """Reject every reference to a non-public or undeclared semantic field.

    This is shared by structured compilation and SQL-rewrite transports so
    ``public: false`` and undeclared physical columns cannot be bypassed by
    switching protocols, changing identifier case, using role aliases, or using
    a hidden column as a filter/order/subquery oracle.
    """
    from sqlctx.core.semantic_layer import SecurityError

    if getattr(graph, "_adjacency_dirty", False):
        graph.build_adjacency()

    model_lookup: dict[str, tuple[str, Any]] = {}
    table_lookup: dict[str, tuple[str, Any]] = {}
    for name, model in graph.models.items():
        model_lookup[name.lower()] = (name, model)
        table_name = getattr(model, "table", None)
        if isinstance(table_name, str) and table_name:
            bare_table = table_name.rsplit(".", 1)[-1].strip('"`[]').lower()
            table_lookup.setdefault(bare_table, (name, model))
    for role_name, canonical_name in getattr(graph, "_role_models", {}).items():
        if canonical_name in graph.models and role_name.lower() not in model_lookup:
            model_lookup[role_name.lower()] = (role_name, graph.models[canonical_name])

    graph_metric_lookup = {name.lower(): (name, metric) for name, metric in graph.metrics.items()}
    table_calc_names = {name.lower() for name in getattr(graph, "table_calculations", {})}

    def resolve_model(model_name: str, *, allow_physical_table: bool = False) -> tuple[str, Any] | None:
        try:
            return model_name, graph.get_model(model_name)
        except KeyError:
            pass
        lowered = model_name.lower()
        found = model_lookup.get(lowered)
        if found is not None:
            return found
        if lowered.endswith("_cte"):
            stripped = lowered.removesuffix("_cte")
            found = model_lookup.get(stripped)
            if found is not None:
                return found
        if allow_physical_table:
            return table_lookup.get(lowered)
        return None

    def find_declared_field(
        model: Any, field_name: str, *, is_filter: bool = False
    ) -> tuple[Any | None, Any | None, bool]:
        """Return (exact_field, base_time_dim, granularity_matched)."""
        # Match SQLGenerator._rewrite_filter_for_model_source. Only a literal
        # dimension match takes precedence over the grain in a predicate.
        if is_filter and (dimension := model.get_dimension(field_name)) is not None:
            return dimension, None, False
        exact = _find_case_insensitive_field(model.dimensions, field_name) or _find_case_insensitive_field(
            model.metrics, field_name
        )
        base_dim = None
        granularity_matched = False
        if "__" in field_name:
            base_name, granularity = field_name.rsplit("__", 1)
            base_dim = _find_case_insensitive_field(model.dimensions, base_name)
            if base_dim is not None and base_dim.type == "time":
                try:
                    base_dim.with_granularity(granularity)
                    granularity_matched = True
                except ValueError:
                    pass
        return exact, base_dim if granularity_matched else None, granularity_matched

    def check_field_visibility(
        model_name: str, field_name: str, *, require_declared: bool = True, is_filter: bool = False
    ) -> None:
        resolved = resolve_model(model_name)
        if resolved is None:
            return
        canonical_model_name, model = resolved
        exact, base_dim, granularity_matched = find_declared_field(model, field_name, is_filter=is_filter)
        if exact is not None and not getattr(exact, "public", True):
            raise SecurityError(f"Field '{canonical_model_name}.{exact.name}' is not public")
        # Projection parsing treats a trailing __<granularity> as a grain even
        # when an exact field name exists; check the base dimension too so a
        # public created__day cannot expose a private created timestamp.
        if base_dim is not None and not getattr(base_dim, "public", True):
            raise SecurityError(f"Field '{canonical_model_name}.{base_dim.name}' is not public")
        if require_declared and exact is None and not granularity_matched:
            raise SecurityError(f"Field '{canonical_model_name}.{field_name}' is not public (undeclared)")

    def is_declared_public_on_model(model_name: str, field_name: str, *, is_filter: bool) -> bool:
        resolved = resolve_model(model_name)
        if resolved is None:
            return False
        _canonical_name, model = resolved
        exact, base_dim, granularity_matched = find_declared_field(model, field_name, is_filter=is_filter)
        if exact is not None:
            if not getattr(exact, "public", True):
                return False
            if base_dim is not None and not getattr(base_dim, "public", True):
                return False
            return True
        if granularity_matched and base_dim is not None:
            return bool(getattr(base_dim, "public", True))
        return False

    candidate_models: set[str] = set()
    ref_pattern = re.compile(r"\b([A-Za-z_]\w*)\.([A-Za-z_]\w*)\b")

    def add_candidate_model(name: str) -> None:
        resolved = resolve_model(name)
        if resolved is not None:
            candidate_models.add(resolved[0])

    def collect_graph_metric_models(metric_name: str, seen: set[str]) -> None:
        lowered = metric_name.lower()
        if lowered in seen:
            return
        seen.add(lowered)
        entry = graph_metric_lookup.get(lowered)
        if entry is None:
            return
        canonical_name, metric = entry
        owner = getattr(graph, "metric_owners", {}).get(canonical_name)
        if owner:
            add_candidate_model(owner)
        for text in (
            getattr(metric, "sql", None),
            getattr(metric, "numerator", None),
            getattr(metric, "denominator", None),
            getattr(metric, "base_metric", None),
            *(getattr(metric, "filters", None) or ()),
        ):
            if not isinstance(text, str):
                continue
            for m_name, _f_name in ref_pattern.findall(text):
                add_candidate_model(m_name)
            if text.lower() in graph_metric_lookup:
                collect_graph_metric_models(text, seen)
        extract_deps = getattr(graph, "extract_metric_dependencies", None)
        if callable(extract_deps):
            try:
                for dep in extract_deps(metric):
                    if "." in dep:
                        add_candidate_model(dep.split(".", 1)[0])
                    elif dep.lower() in graph_metric_lookup:
                        collect_graph_metric_models(dep, seen)
            except Exception:
                pass

    selected_order_aliases: set[str] = set()

    for ref in dimensions or []:
        if "." not in ref:
            selected_order_aliases.add(ref.lower())
            continue
        model_name, field_name = ref.split(".", 1)
        add_candidate_model(model_name)
        selected_order_aliases.add(field_name.lower())
        selected_order_aliases.add(f"{model_name}__{field_name}".lower())
        check_field_visibility(model_name, field_name, require_declared=True)

    for metric_ref in metrics or []:
        gm_entry = graph_metric_lookup.get(metric_ref.lower())
        if gm_entry is not None:
            gm_name, gm = gm_entry
            if not getattr(gm, "public", True):
                raise SecurityError(f"Field '{gm_name}' is not public")
            selected_order_aliases.add(gm_name.lower())
            collect_graph_metric_models(gm_name, set())
            continue
        if "." not in metric_ref:
            selected_order_aliases.add(metric_ref.lower())
            for m_name, model in graph.models.items():
                found_metric = _find_case_insensitive_field(model.metrics, metric_ref)
                if found_metric is not None:
                    add_candidate_model(m_name)
                    if not getattr(found_metric, "public", True):
                        raise SecurityError(f"Field '{m_name}.{found_metric.name}' is not public")
            continue
        model_name, field_name = metric_ref.split(".", 1)
        add_candidate_model(model_name)
        selected_order_aliases.add(field_name.lower())
        selected_order_aliases.add(f"{model_name}__{field_name}".lower())
        check_field_visibility(model_name, field_name, require_declared=True)

    for segment_ref in segments or []:
        if "." not in segment_ref:
            continue
        model_name, segment_name = segment_ref.split(".", 1)
        add_candidate_model(model_name)
        resolved = resolve_model(model_name)
        if resolved is None:
            continue
        canonical_model_name, model = resolved
        segment = _find_case_insensitive_field(getattr(model, "segments", []), segment_name)
        if segment is not None and not getattr(segment, "public", True):
            raise SecurityError(f"Segment '{canonical_model_name}.{segment.name}' is not public")

    if not filters and not order_by:
        return

    from sqlglot import exp, parse_one
    from sqlglot.errors import SqlglotError

    from sqlctx.core.parameter import ParameterSet
    from sqlctx.core.template import is_sql_template
    from sqlctx.sql.fragment import replace_outside_sql_protected
    from sqlctx.sql.order_by import split_order_field

    param_set = ParameterSet(graph.parameters, parameters, dialect=dialect) if graph.parameters else None

    def parse_expression(raw: str, *, is_order: bool) -> exp.Expression:
        text = raw
        if param_set is not None and is_sql_template(text):
            try:
                text = param_set.interpolate(text, allow_templates=False)
            except Exception as exc:
                raise SecurityError(f"Could not interpolate expression for visibility enforcement: {raw!r}") from exc
        # Support internal {model}.field predicates safely during AST parse.
        has_model_placeholder = "{model}" in text
        if has_model_placeholder:
            text = replace_outside_sql_protected(text, "{model}", "__sqlctx_model_placeholder", dialect=dialect)
        wrapper = f"SELECT 1 ORDER BY {text}" if is_order else f"SELECT 1 WHERE {text}"
        try:
            statement = parse_one(wrapper, read=dialect)
        except SqlglotError as exc:
            raise SecurityError(f"Could not parse expression for visibility enforcement: {raw!r}") from exc
        if not isinstance(statement, exp.Select):
            raise SecurityError(f"Invalid expression for visibility enforcement: {raw!r}")
        clause = statement.args.get("order" if is_order else "where")
        if clause is None:
            raise SecurityError(f"Invalid expression for visibility enforcement: {raw!r}")
        return clause

    parsed_items: list[tuple[exp.Expression, bool]] = []
    for raw in filters or []:
        parsed_items.append((parse_expression(raw, is_order=False), False))
    # Use the generator's exact field and suffix rules, including names with
    # spaces. Only an alias of a checked projection is a valid output name.
    projections = [*(metrics or []), *(dimensions or [])]
    order_names = [*projections, *(name for ref, name in (aliases or {}).items() if ref in projections)]
    for raw in order_by or []:
        if split_order_field(raw, order_names)[0] in order_names:
            continue
        parsed_items.append((parse_expression(raw, is_order=True), True))

    for clause, _is_order in parsed_items:
        for column in clause.find_all(exp.Column):
            if column.table and column.table != "__sqlctx_model_placeholder":
                add_candidate_model(column.table)

    if not candidate_models:
        candidate_models.update(graph.models)

    def local_subquery_tables(column: exp.Column, wrapper_select: exp.Select | None) -> set[str]:
        select = column.find_ancestor(exp.Select)
        if select is None or select is wrapper_select:
            return set()
        tables: set[str] = set()
        for table in select.find_all(exp.Table):
            if table.find_ancestor(exp.Select) is select:
                if table.name:
                    tables.add(table.name.lower())
                if table.alias:
                    tables.add(table.alias.lower())
        return tables

    for clause, is_order in parsed_items:
        wrapper_select = clause.parent if isinstance(clause.parent, exp.Select) else None
        for column in clause.find_all(exp.Column):
            field_name = column.name
            if not field_name:
                continue
            table_name = column.table
            if table_name == "__sqlctx_model_placeholder":
                table_name = ""
            if table_name:
                resolved = resolve_model(table_name, allow_physical_table=True)
                if resolved is not None:
                    check_field_visibility(resolved[0], field_name, is_filter=not is_order)
                    continue
                local_tables = local_subquery_tables(column, wrapper_select)
                if table_name.lower() in local_tables:
                    continue
                raise SecurityError(f"Field '{table_name}.{field_name}' is not public (unknown model)")

            # Unqualified column reference: fail closed if any candidate model
            # marks it non-public, or if no candidate model / public graph metric
            # declares it at all.
            local_tables = local_subquery_tables(column, wrapper_select)
            if local_tables and not any(t in model_lookup or t in table_lookup for t in local_tables):
                continue

            gm_entry = graph_metric_lookup.get(field_name.lower())
            if gm_entry is not None:
                gm_name, gm = gm_entry
                if not getattr(gm, "public", True):
                    raise SecurityError(f"Field '{gm_name}' is not public")

            # Always check non-public fields across candidate models first so a
            # private model dimension cannot hide behind a public graph metric.
            for model_name in sorted(candidate_models):
                check_field_visibility(model_name, field_name, require_declared=False, is_filter=not is_order)

            if gm_entry is not None:
                continue
            if is_order and (field_name.lower() in selected_order_aliases or field_name.lower() in table_calc_names):
                continue
            if any(
                is_declared_public_on_model(model_name, field_name, is_filter=not is_order)
                for model_name in candidate_models
            ):
                continue
            raise SecurityError(f"Field '{field_name}' is not public (undeclared)")


def _sql_literal(value, dialect: str | None = None) -> str:
    """Convert a value produced by a ``{{ }}`` output to a safe SQL literal string.

    Strings are quoted with dialect-safe escaping; bools become TRUE/FALSE;
    finite ints/floats render bare; None becomes NULL. Unsupported types and
    non-finite floats raise so a caller cannot smuggle attacker-controlled SQL.
    """
    from jinja2 import Undefined

    if isinstance(value, Undefined):
        # A missing attribute under StrictUndefined: force it to raise its UndefinedError
        # (deny) rather than falling through to the unsupported-type branch below.
        str(value)
    if isinstance(value, bool):
        return "TRUE" if value else "FALSE"
    if isinstance(value, (int, float)):
        if isinstance(value, float) and not math.isfinite(value):
            raise TypeError(f"non-finite numeric value for a row filter: {value!r}")
        return str(value)
    if value is None:
        return "NULL"
    if isinstance(value, str):
        from sqlctx.core.template import _format_sql_string_literal

        return _format_sql_string_literal(value, dialect=dialect)
    raise TypeError(f"unsupported user-attribute type for a row filter: {type(value).__name__}")


@cache
def policy_environments():
    """Initialize the Python policy renderers once, independently of the native engine."""
    from jinja2 import StrictUndefined

    from sqlctx.core.template import _SafeTemplateEnvironment

    # Missing attributes must raise, never render an empty predicate. Quote
    # only row-filter outputs so access gates and conditionals see raw values.
    access = _SafeTemplateEnvironment(autoescape=False, undefined=StrictUndefined)
    access.globals.clear()
    row_filter = _SafeTemplateEnvironment(autoescape=False, undefined=StrictUndefined, finalize=_sql_literal)
    row_filter.globals.clear()
    return access, row_filter


def render_row_filter(filter_template: str, user_attributes: dict, *, dialect: str | None = None) -> str:
    """Render a row-filter template against user attributes as a safe SQL fragment.

    The only namespace exposed is ``user`` (wrapped in a key-only namespace proxy
    so mapping methods such as ``items``/``get`` cannot shadow missing keys).
    Every ``{{ ... }}`` output is captured as an opaque marker and substituted
    after SQL tokenization so embedded placeholders (``LIKE '{{ user.prefix }}%'``),
    multiline placeholders, and dialect-specific escape characters can never
    break out of their SQL quoting context.

    Args:
        filter_template: SQL filter template, e.g. ``"tenant_id = {{ user.tenant_id }}"``.
        user_attributes: Mapping bound to the ``user`` namespace.
        dialect: SQL dialect that will parse the rendered predicate.

    Returns:
        The rendered SQL fragment.

    Raises:
        SecurityError: If the template references an undefined ``user`` attribute,
            violates sandbox rules, has invalid SQL quoting, or an attribute has
            an unsupported type.
    """
    from jinja2 import StrictUndefined, TemplateError, UndefinedError, nodes, pass_context
    from jinja2.visitor import NodeTransformer
    from sqlglot import Dialect
    from sqlglot.errors import TokenError
    from sqlglot.tokens import TokenType

    # Imported lazily to avoid a circular import (semantic_layer imports this module).
    from sqlctx.core.semantic_layer import SecurityError
    from sqlctx.core.template import (
        _BACKSLASH_ESCAPE_DIALECTS,
        _format_sql_string_literal,
        _SafeTemplateEnvironment,
    )

    marker_prefix = "sqlctx_policy_" + uuid.uuid4().hex + "_"
    emit_filter = "_sqlctx_policy_emit_" + uuid.uuid4().hex
    outputs: dict[str, Any] = {}

    # Capture only emitted values, never compile-time constants in dead branches.
    @pass_context
    def capture(_context, value):
        # Validate eagerly (including StrictUndefined / non-finite / unsupported types).
        _sql_literal(value, dialect=dialect)
        marker = marker_prefix + str(len(outputs)) + "_end"
        outputs[marker] = value
        return marker

    class FormatOutputs(NodeTransformer):
        def visit_Output(self, node, *args, **kwargs):  # noqa: N802 - Jinja visitor API
            node.nodes = [
                child if isinstance(child, nodes.TemplateData) else nodes.Filter(child, emit_filter, [], [], None, None)
                for child in node.nodes
            ]
            return node

    env = _SafeTemplateEnvironment(autoescape=False, undefined=StrictUndefined)
    env.globals.clear()
    env.filters[emit_filter] = capture
    user_proxy = _UserNamespace(user_attributes if user_attributes is not None else {})

    try:
        tree = FormatOutputs().visit(env.parse(filter_template))
        template = env.template_class.from_code(env, env.compile(tree), env.globals, None)
        rendered = template.render(user=user_proxy)
    except UndefinedError as exc:
        raise SecurityError(
            f"Row filter {filter_template!r} references an undefined user attribute: {exc}. "
            "Provide the attribute in user_attributes or remove it from the filter."
        ) from exc
    except TypeError as exc:
        raise SecurityError(f"Row filter {filter_template!r} has an unsupported attribute value: {exc}") from exc
    except TemplateError as exc:
        raise SecurityError(f"Row filter {filter_template!r} failed to render: {exc}") from exc

    if not outputs:
        return rendered

    try:
        tokens = Dialect.get_or_raise(dialect).tokenize(rendered)
    except TokenError as exc:
        raise SecurityError(f"Row filter {filter_template!r} has invalid SQL quoting") from exc

    dialect_name = (dialect or "").lower()
    replacements: dict[tuple[int, int], str] = {}
    literal_values: dict[tuple[int, int], str] = {}
    for marker, value in outputs.items():
        start = rendered.find(marker)
        token = next((tok for tok in tokens if tok.start <= start <= tok.end), None)
        if token is None or marker not in token.text:
            raise SecurityError(f"Row filter {filter_template!r} output requires a SQL value context")
        if token.token_type in {TokenType.STRING, TokenType.BYTE_STRING}:
            if token.token_type == TokenType.STRING and token.text.strip() == marker:
                # Quotes surrounding only one placeholder are author padding.
                # Retain the SQL type for NULL, booleans and numeric attributes.
                replacements[(token.start, token.end + 1)] = _sql_literal(value, dialect=dialect)
                continue
            prefix = rendered[token.start : start]
            if token.token_type == TokenType.BYTE_STRING or dialect_name in _BACKSLASH_ESCAPE_DIALECTS:
                if (len(prefix) - len(prefix.rstrip("\\"))) % 2:
                    raise SecurityError(
                        f"Row filter {filter_template!r} output cannot follow an unpaired SQL escape character"
                    )
            text_value = value if isinstance(value, str) else _sql_literal(value, dialect=dialect)
            key = (token.start, token.end + 1)
            literal_values[key] = literal_values.get(key, token.text).replace(marker, text_value)
        elif token.token_type == TokenType.VAR and token.text == marker:
            replacements[(token.start, token.end + 1)] = _sql_literal(value, dialect=dialect)
        else:
            raise SecurityError(f"Row filter {filter_template!r} output requires a SQL value context")

    for key, literal_text in literal_values.items():
        replacements[key] = _format_sql_string_literal(literal_text, dialect=dialect)
    for (start, end), replacement in sorted(replacements.items(), reverse=True):
        rendered = rendered[:start] + replacement + rendered[end:]
    return rendered


def evaluate_access(access: str | bool, user_attributes: dict | None) -> bool:
    """Evaluate a model access gate to a boolean.

    Args:
        access: Literal ``bool`` (used directly) or a Jinja boolean expression
            over ``user``, compiled and evaluated to a truthy/falsy value.
        user_attributes: Mapping bound to the ``user`` namespace. ``None`` is
            treated as an empty mapping for evaluation purposes (deny-by-default
            for missing attributes is enforced by the caller, not here).

    Returns:
        The boolean result of the gate.

    Raises:
        SecurityError: If the expression references an undefined ``user`` attribute
            or is otherwise malformed.
    """
    if isinstance(access, bool):
        return access

    from jinja2 import TemplateError, Undefined, UndefinedError

    from sqlctx.core.semantic_layer import SecurityError

    # Accept both a bare Jinja expression ("user.role == 'admin'") and a fully wrapped
    # variable ("{{ user.role == 'admin' }}"). compile_expression wants the bare form, so
    # strip a single enclosing {{ ... }} when present.
    expr_source = access.strip()
    if expr_source.startswith("{{") and expr_source.endswith("}}"):
        expr_source = expr_source[2:-2].strip()

    try:
        # compile_expression evaluates a single Jinja expression and returns its
        # native Python value, so `user.role == 'admin'` yields a real bool.
        environment, _ = policy_environments()
        expr = environment.compile_expression(expr_source, undefined_to_none=False)
        user_proxy = _UserNamespace(user_attributes if user_attributes is not None else {})
        result = expr(user=user_proxy)
        if isinstance(result, Undefined):
            # StrictUndefined.__bool__() returns False instead of raising; force UndefinedError.
            str(result)
        return bool(result)
    except UndefinedError as exc:
        raise SecurityError(
            f"Access expression {access!r} references an undefined user attribute: {exc}. "
            "Provide the attribute in user_attributes."
        ) from exc
    except TemplateError as exc:
        raise SecurityError(f"Access expression {access!r} failed to evaluate: {exc}") from exc
